"""Reviewer worker integration test — requires Postgres.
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
from crp.models import Finding, ReviewResult
from crp.queue import claim, enqueue
from crp.services.reviewer.skills import Skill
from crp.services.reviewer.worker import run_once

DIFF = """diff --git a/src/app.py b/src/app.py
--- a/src/app.py
+++ b/src/app.py
@@ -1,3 +1,4 @@
 import os
+import sys
 def main():
     pass
"""


class FakeGitHub:
    def fetch_diff(self, repo_id, number):
        return DIFF


class FakeBlobs:
    def put(self, repo_id, mr_id, commit_hash, data):
        return f"mem://{repo_id}/{commit_hash}"


def _finding(**kw):
    base = dict(category="security", severity="major", description="d",
                file_path="src/app.py", line_start=2, line_end=2,
                issue_class="x", snippet="import sys")
    return Finding(**{**base, **kw})


class FakeGateway:
    """Each subagent reports one in-hunk finding at line 2; the judge merges the
    deduped set into a single consolidated finding."""
    async def review(self, *, skill_id, skill_content, context,
                     model_hint="subagent", timeout):
        return ReviewResult(source_agent=skill_id, completed=True,
                            findings=[_finding()])

    async def judge(self, *, findings, coverage, repo_id, model_hint="judge",
                    mr_id="-", commit_hash="-", timeout):
        return ReviewResult(source_agent="judge", completed=all(coverage.values()),
                            findings=[_finding(severity="critical",
                                               issue_class="merged")])


def _two_skills(repo_id):
    return [Skill("security", 1, "s"), Skill("general", 1, "g")]


def _seed(mr_id, sha, repo_id):
    with tx() as cur:
        cur.execute(
            """INSERT INTO mr_reviews
                 (mr_id, commit_hash, repo_id, mr_url, author, status, deadline_at)
               VALUES (%s,%s,%s,%s,'dev','queued',
                       now() + make_interval(secs => 110))""",
            (mr_id, sha, repo_id, f"https://gh/{mr_id}"))
        enqueue(cur, "review", mr_id, "review_requested",
                {"mr_id": mr_id, "commit_hash": sha, "repo_id": repo_id})


def _status(mr_id, sha):
    with tx() as cur:
        cur.execute("SELECT status FROM mr_reviews WHERE mr_id=%s AND commit_hash=%s",
                    (mr_id, sha))
        return cur.fetchone()["status"]


def _counts(mr_id):
    with tx() as cur:
        cur.execute("SELECT count(*) FILTER (WHERE is_consolidated) AS consolidated, "
                    "count(*) FILTER (WHERE NOT is_consolidated) AS raw "
                    "FROM findings WHERE mr_id=%s", (mr_id,))
        r = cur.fetchone()
    return r["raw"], r["consolidated"]


def test_run_once_through_judge_persists_consolidated_and_emits_event():
    mr_id, sha, repo = "org/repo#42", "abc123", "org/repo"
    _seed(mr_id, sha, repo)

    did = run_once("rev-1", gateway=FakeGateway(), skills_provider=_two_skills,
                   github=FakeGitHub(), blobs=FakeBlobs())

    assert did is True
    assert _status(mr_id, sha) == "persisting"         # handed off to commentor
    raw, consolidated = _counts(mr_id)
    assert raw == 2 and consolidated == 1              # raw retained; judge merged
    with tx() as cur:
        cur.execute("SELECT lease_owner, coverage, diff_blob_ref FROM mr_reviews "
                    "WHERE mr_id=%s AND commit_hash=%s", (mr_id, sha))
        row = cur.fetchone()
    assert row["lease_owner"] is None                  # lease cleared on hand-off
    assert row["coverage"] == {"security": True, "general": True}
    assert row["diff_blob_ref"].startswith("mem://")

    msg = claim("comment", "c-1")                      # review_completed doorbell
    assert msg and msg["payload"]["mr_id"] == mr_id
    assert claim("review", "rev-2") is None            # review message acked


def test_supersession_during_review_discards_everything():
    mr_id, sha, repo = "org/repo#7", "v1", "org/repo"
    _seed(mr_id, sha, repo)

    def superseding_provider(repo_id):
        # v2 lands while we hold v1: flip the row before the persist checkpoint.
        with tx() as cur:
            cur.execute("UPDATE mr_reviews SET status='superseded', "
                        "lease_owner=NULL WHERE mr_id=%s AND commit_hash=%s",
                        (mr_id, sha))
        return [Skill("security", 1, "s")]

    did = run_once("rev-1", gateway=FakeGateway(),
                   skills_provider=superseding_provider,
                   github=FakeGitHub(), blobs=FakeBlobs())

    assert did is True
    assert _status(mr_id, sha) == "superseded"
    assert _counts(mr_id) == (0, 0)                    # nothing persisted
    assert claim("comment", "c-1") is None             # no event emitted
    assert claim("review", "rev-2") is None            # acked despite supersession
