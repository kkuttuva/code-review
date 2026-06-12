"""Commentor worker integration test — requires Postgres.
Run via: make db-up && make migrate && pytest tests/integration -q
"""
import pytest

pytestmark = pytest.mark.integration

try:
    import psycopg
    from crp.config import settings
    psycopg.connect(settings.database_url, connect_timeout=2).close()
    DB = True
except Exception:
    DB = False

if not DB:
    pytest.skip("no database available", allow_module_level=True)

from crp.db import tx
from crp.queue import claim, enqueue
from crp.services.commentor.worker import run_once

DIFF = """diff --git a/a.py b/a.py
--- a/a.py
+++ b/a.py
@@ -1,2 +1,3 @@
 x = 1
+y = 2
 z = 3
"""                                                    # a.py right_lines = {1,2,3}

_COVERAGE = '{"security": true, "general": true}'


class FakeGitHub:
    def __init__(self, existing_marked=None):
        self.posted = []
        self.issue_comments = {}
        self._existing = existing_marked
        self._cid = 0

    def find_review_by_marker(self, repo_id, number, mr_id, sha):
        return self._existing

    def post_review(self, repo_id, number, *, commit_id, body, comments,
                    mr_id, sha, attempt):
        rid = len(self.posted) + 1
        self.posted.append({"id": rid, "comments": comments, "body": body})
        return {"id": rid}

    def create_issue_comment(self, repo_id, number, body):
        self._cid += 1
        cid = str(self._cid)
        self.issue_comments[cid] = body
        return {"id": cid}

    def update_issue_comment(self, repo_id, comment_id, body):
        self.issue_comments[comment_id] = body
        return {"id": comment_id}


class FakeBlobs:
    def __init__(self, diff):
        self.diff = diff

    def get(self, ref):
        return self.diff.encode()


def _seed_review(mr_id, sha, repo, status="persisting"):
    with tx() as cur:
        cur.execute(
            """INSERT INTO mr_reviews
                 (mr_id, commit_hash, repo_id, mr_url, author, status,
                  diff_blob_ref, coverage)
               VALUES (%s,%s,%s,%s,'dev',%s,'mem://d',%s::jsonb)""",
            (mr_id, sha, repo, f"https://gh/{mr_id}", status, _COVERAGE))


def _seed(mr_id, sha, repo, status="persisting"):
    _seed_review(mr_id, sha, repo, status)
    with tx() as cur:
        enqueue(cur, "comment", mr_id, "review_completed",
                {"mr_id": mr_id, "commit_hash": sha, "repo_id": repo})


def _finding(mr_id, sha, fp, sev, line, cat="security"):
    with tx() as cur:
        cur.execute(
            """INSERT INTO findings
                 (mr_id, commit_hash, fingerprint, category, severity,
                  description, suggested_fix, file_path, line_start, line_end,
                  diff_side, source_agent, confidence, is_consolidated)
               VALUES (%s,%s,%s,%s,%s,'d',NULL,'a.py',%s,%s,'RIGHT','judge',
                       0.9,TRUE)""",
            (mr_id, sha, fp, cat, sev, line, line))


def _status(mr_id, sha):
    with tx() as cur:
        cur.execute("SELECT status FROM mr_reviews WHERE mr_id=%s AND commit_hash=%s",
                    (mr_id, sha))
        return cur.fetchone()["status"]


def _findings(mr_id, sha):
    with tx() as cur:
        cur.execute("SELECT fingerprint, lifecycle, post_status, github_comment_id "
                    "FROM findings WHERE mr_id=%s AND commit_hash=%s "
                    "AND is_consolidated", (mr_id, sha))
        return {r["fingerprint"]: r for r in cur.fetchall()}


def test_posts_capped_review_and_sticky_summary():
    mr, sha, repo = "org/repo#3", "sha3", "org/repo"
    _seed(mr, sha, repo)
    _finding(mr, sha, "f-crit", "critical", 2)         # anchored -> line comment
    _finding(mr, sha, "f-min", "minor", 3, cat="style")  # minor -> summary only
    gh = FakeGitHub()

    assert run_once("c-1", github=gh, blobs=FakeBlobs(DIFF)) is True
    assert _status(mr, sha) == "completed"
    assert len(gh.posted) == 1
    assert [c.line for c in gh.posted[0]["comments"]] == [2]   # only the critical
    with tx() as cur:
        cur.execute("SELECT 1 FROM mr_summaries WHERE mr_id=%s", (mr,))
        assert cur.fetchone() is not None                       # sticky created
    rows = _findings(mr, sha)
    assert rows["f-crit"]["post_status"] == "posted"
    assert rows["f-crit"]["github_comment_id"] is not None
    assert rows["f-min"]["post_status"] == "summary_only"
    assert claim("comment", "c-2") is None                      # acked


def test_cancelled_mid_review_never_posts():
    mr, sha, repo = "org/repo#4", "sha4", "org/repo"
    _seed(mr, sha, repo, status="superseded")              # PR superseded/closed
    _finding(mr, sha, "f", "critical", 2)
    gh = FakeGitHub()

    assert run_once("c-1", github=gh, blobs=FakeBlobs(DIFF)) is True
    assert _status(mr, sha) == "superseded"                # unchanged
    assert gh.posted == []                                 # no post to closed PR
    with tx() as cur:
        cur.execute("SELECT 1 FROM mr_summaries WHERE mr_id=%s", (mr,))
        assert cur.fetchone() is None
    assert claim("comment", "c-2") is None                 # acked


def test_marker_scan_skips_duplicate_post():
    mr, sha, repo = "org/repo#5", "sha5", "org/repo"
    _seed(mr, sha, repo)
    _finding(mr, sha, "f-crit", "critical", 2)
    gh = FakeGitHub(existing_marked={"id": 777})           # already landed

    assert run_once("c-1", github=gh, blobs=FakeBlobs(DIFF)) is True
    assert _status(mr, sha) == "completed"
    assert gh.posted == []                                 # recovered, not reposted
    assert _findings(mr, sha)["f-crit"]["github_comment_id"] == "777"


def test_reconciliation_across_versions():
    mr, repo = "org/repo#6", "org/repo"
    v1, v2 = "v1sha", "v2sha"
    _seed_review(mr, v1, repo, status="superseded")        # previous version
    _finding(mr, v1, "A", "major", 2)                      # gone in v2, in hunk
    _finding(mr, v1, "B", "major", 1)                      # also in v2
    _seed(mr, v2, repo)                                    # current version + msg
    _finding(mr, v2, "B", "major", 1)
    _finding(mr, v2, "C", "critical", 2)
    gh = FakeGitHub()

    assert run_once("c-1", github=gh, blobs=FakeBlobs(DIFF)) is True
    rows = _findings(mr, v2)
    assert rows["B"]["lifecycle"] == "carried_forward"
    assert rows["C"]["lifecycle"] == "posted"
    body = gh.posted[0]["body"]
    assert "**New:** 1" in body and "**Carried forward:** 1" in body
    assert "**Resolved since last push:** 1" in body       # A's hunk changed
