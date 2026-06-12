"""MR Commentor worker (design doc §3.7, §6).

Consumes `review_completed` (FIFO per MR), reconciles the current version's
consolidated findings against the previous version, posts ONE GitHub review with
anchor-validated, capped line comments, maintains the sticky per-MR summary
edited in place, and drives `persisting -> posting -> completed`.

The pre-post check IS the guarded `persisting -> posting` transition: if a PR
merged/closed mid-review (status flipped to cancelled/superseded), it touches
zero rows and we never comment on a closed PR. Posting is idempotent via the
marker scan. Governance: the only repo writes are the review + summary comment.
"""
import logging
import os
import time

from crp import obs
from crp.blob import get_blobstore
from crp.config import settings
from crp.db import tx
from crp.diffparse import parse_diff
from crp.github.client import GitHubClient, ReviewComment
from crp.queue import ack, claim, nack
from crp.services.commentor.reconcile import plan_line_comments, reconcile
from crp.services.commentor.summary import build_summary
from crp.states import ReviewStatus as S, build_transition

log = logging.getLogger("crp.commentor")

TOPIC = "comment"

_FINDING_COLS = ("fingerprint, category, severity, description, suggested_fix, "
                 "file_path, line_start, line_end, diff_side")


class _Superseded(Exception):
    """Guarded transition affected zero rows: PR closed/superseded, or the
    message was already handled. Ack and move on (never post to a closed PR)."""


def _pr_number(mr_id: str) -> int:
    return int(mr_id.rsplit("#", 1)[1])


def _default_github() -> GitHubClient:
    return GitHubClient(app_id=settings.github_app_id,
                        installation_id=settings.github_app_installation_id)


# ---- DB helpers ---------------------------------------------------------
def _load_consolidated(mr_id: str, sha: str) -> list[dict]:
    with tx() as cur:
        cur.execute(f"SELECT {_FINDING_COLS} FROM findings WHERE mr_id=%s "
                    "AND commit_hash=%s AND is_consolidated ORDER BY id",
                    (mr_id, sha))
        return cur.fetchall()


def _load_previous(mr_id: str, sha: str) -> list[dict]:
    """Previous version's consolidated findings (latest other commit_hash)."""
    with tx() as cur:
        cur.execute("SELECT commit_hash FROM findings WHERE mr_id=%s "
                    "AND commit_hash<>%s AND is_consolidated "
                    "ORDER BY created_at DESC LIMIT 1", (mr_id, sha))
        row = cur.fetchone()
        if row is None:
            return []
        cur.execute(f"SELECT {_FINDING_COLS} FROM findings WHERE mr_id=%s "
                    "AND commit_hash=%s AND is_consolidated",
                    (mr_id, row["commit_hash"]))
        return cur.fetchall()


def _coverage(mr_id: str, sha: str) -> dict:
    with tx() as cur:
        cur.execute("SELECT coverage FROM mr_reviews WHERE mr_id=%s "
                    "AND commit_hash=%s", (mr_id, sha))
        row = cur.fetchone()
    return (row["coverage"] if row and row["coverage"] else {}) or {}


# ---- per-message processing --------------------------------------------
def _process(worker: str, msg: dict, github, blobs) -> None:
    p = msg["payload"]
    mr_id, sha, repo_id = p["mr_id"], p["commit_hash"], p["repo_id"]
    github = github or _default_github()
    blobs = blobs or get_blobstore()
    number = _pr_number(mr_id)

    # 1. pre-post check + claim the handed-off row: persisting -> posting.
    with tx() as cur:
        sql, prm = build_transition(mr_id, sha, S.PERSISTING, S.POSTING,
                                    lease_owner=worker,
                                    lease_seconds=settings.lease_seconds,
                                    claim_unleased=True)
        cur.execute(sql, prm)
        if cur.rowcount == 0:
            raise _Superseded()
        cur.execute("SELECT attempts, diff_blob_ref FROM mr_reviews "
                    "WHERE mr_id=%s AND commit_hash=%s", (mr_id, sha))
        row = cur.fetchone()
    attempt, diff_ref = row["attempts"], row["diff_blob_ref"]

    # 2-4. reconcile current vs previous version against the current diff.
    current = _load_consolidated(mr_id, sha)
    raw = blobs.get(diff_ref) if diff_ref else b""
    files = parse_diff(raw.decode() if isinstance(raw, (bytes, bytearray)) else raw)
    rec = reconcile(current, _load_previous(mr_id, sha), files)
    new = [f for f in current if rec.lifecycle.get(f["fingerprint"]) == "posted"]
    to_post, demoted = plan_line_comments(new, files, settings.line_comment_cap)

    summary = build_summary(repo_id, sha, current, rec.counts,
                            _coverage(mr_id, sha))

    # 5-6. idempotent post (marker scan recovers an already-landed review).
    existing = github.find_review_by_marker(repo_id, number, mr_id, sha)
    if existing is not None:
        review_id = existing.get("id")
        log.info("review already posted mr=%s sha=%s id=%s", mr_id, sha[:8],
                 review_id)
    else:
        comments = [ReviewComment(path=f["file_path"], line=f["line_start"],
                                  body=_comment_body(f),
                                  side=f.get("diff_side", "RIGHT"))
                    for f in to_post]
        review = github.post_review(repo_id, number, commit_id=sha, body=summary,
                                    comments=comments, mr_id=mr_id, sha=sha,
                                    attempt=attempt)
        review_id = review.get("id")

    # 7. sticky summary, edited in place.
    _upsert_summary(repo_id, mr_id, number, summary, github)

    # 8. record per-finding outcome + posting -> completed (one tx).
    _finalize(worker, mr_id, sha, current, rec, to_post, demoted, review_id)
    obs.incr("reviews_posted")
    obs.incr("line_comments_posted", len(to_post))
    obs.incr("findings_resolved", rec.counts["resolved"])
    log.info("commented mr=%s sha=%s new=%d carried=%d resolved=%d posted=%d",
             mr_id, sha[:8], rec.counts["new"], rec.counts["carried_forward"],
             rec.counts["resolved"], len(to_post))


def _comment_body(f: dict) -> str:
    fix = f.get("suggested_fix")
    body = f"**{f['severity']}** ({f['category']}): {f['description']}"
    return body + (f"\n\n_Suggested fix:_ {fix}" if fix else "")


def _upsert_summary(repo_id: str, mr_id: str, number: int, body: str,
                    github) -> None:
    with tx() as cur:
        cur.execute("SELECT comment_id FROM mr_summaries WHERE mr_id=%s", (mr_id,))
        row = cur.fetchone()
    if row is not None:
        github.update_issue_comment(repo_id, row["comment_id"], body)
        return
    cid = str(github.create_issue_comment(repo_id, number, body)["id"])
    with tx() as cur:
        cur.execute("INSERT INTO mr_summaries (mr_id, comment_id) VALUES (%s,%s) "
                    "ON CONFLICT (mr_id) DO UPDATE SET comment_id=EXCLUDED.comment_id, "
                    "updated_at=now()", (mr_id, cid))


def _finalize(worker: str, mr_id: str, sha: str, current: list[dict], rec,
              to_post: list[dict], demoted: list[dict], review_id) -> None:
    posted_fps = {f["fingerprint"] for f in to_post}
    with tx() as cur:
        for f in current:
            fp = f["fingerprint"]
            lifecycle = rec.lifecycle[fp]
            if lifecycle == "carried_forward":
                post_status, gid = "carried", None
            elif fp in posted_fps:
                post_status, gid = "posted", str(review_id)
            else:                                       # new but demoted
                post_status, gid = "summary_only", None
            cur.execute(
                "UPDATE findings SET lifecycle=%s, post_status=%s, "
                "github_comment_id=%s WHERE mr_id=%s AND commit_hash=%s "
                "AND fingerprint=%s AND is_consolidated",
                (lifecycle, post_status, gid, mr_id, sha, fp))
        sql, prm = build_transition(mr_id, sha, S.POSTING, S.COMPLETED,
                                    lease_owner=worker)
        cur.execute(sql, prm)
        if cur.rowcount == 0:
            raise _Superseded()


# ---- entry points -------------------------------------------------------
def run_once(worker: str, *, github=None, blobs=None) -> bool:
    msg = claim(TOPIC, worker)
    if msg is None:
        return False
    p = msg["payload"]
    with obs.trace(p.get("mr_id"), p.get("commit_hash")):
        try:
            _process(worker, msg, github, blobs)
            ack(msg["id"])
        except _Superseded:
            ack(msg["id"])
        except Exception:
            log.exception("commenting failed; nacking")
            nack(msg["id"])
    return True


def main() -> None:
    obs.setup_logging()
    worker = f"commentor-{os.getpid()}"
    log.info("commentor worker up id=%s", worker)
    while True:
        try:
            did = run_once(worker)
        except Exception:
            log.exception("run_once crashed")
            did = False
        if not did:
            time.sleep(2.0)


if __name__ == "__main__":
    main()
