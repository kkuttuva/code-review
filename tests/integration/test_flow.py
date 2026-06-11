"""Integration tests — require a running Postgres (CRP_DATABASE_URL).
Run via: make db-up && make migrate && pytest tests/integration -q
Skipped automatically when the DB is unreachable.
"""
import os
import uuid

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
from crp.models import MRSubmission
from crp.queue import ack, claim, enqueue
from crp.services.subscription.app import cancel_mr, register_mr
from crp.states import ReviewStatus as S, build_transition


def _sub(mr=None, sha="aaa111"):
    mr = mr or f"org/repo#{uuid.uuid4().hex[:6]}"
    return MRSubmission(mr_id=mr, repo_id="org/repo",
                        mr_url=f"https://gh/{mr}", author="dev",
                        commit_hash=sha)


def _status(mr_id, sha):
    with tx() as cur:
        cur.execute("SELECT status FROM mr_reviews WHERE mr_id=%s AND commit_hash=%s",
                    (mr_id, sha))
        row = cur.fetchone()
    return row["status"] if row else None


def test_register_is_idempotent():
    s = _sub()
    assert register_mr(s)["registered"] is True
    assert register_mr(s)["registered"] is False     # duplicate webhook delivery
    with tx() as cur:
        cur.execute("SELECT count(*) AS c FROM outbox WHERE partition_key=%s",
                    (s.mr_id,))
        assert cur.fetchone()["c"] == 1              # exactly one doorbell


def test_new_commit_supersedes_older_versions():
    v1 = _sub(sha="v1")
    register_mr(v1)
    v2 = _sub(mr=v1.mr_id, sha="v2")
    out = register_mr(v2)
    assert out["superseded_versions"] == 1
    assert _status(v1.mr_id, "v1") == "superseded"
    assert _status(v1.mr_id, "v2") == "queued"


def test_supersession_blocks_stale_worker_transition():
    """The race from design doc §5: worker holds v1 mid-review, v2 lands.
    The worker's next conditional transition must affect zero rows."""
    v1 = _sub(sha="r1")
    register_mr(v1)
    with tx() as cur:  # worker claims v1 (queued -> claimed)
        sql, p = build_transition(v1.mr_id, "r1", S.QUEUED, S.CLAIMED,
                                  lease_owner="w-1", lease_seconds=180)
        cur.execute(sql, p)
        assert cur.rowcount == 1
    register_mr(_sub(mr=v1.mr_id, sha="r2"))         # v2 arrives mid-flight
    with tx() as cur:  # stale worker tries claimed -> reviewing
        sql, p = build_transition(v1.mr_id, "r1", S.CLAIMED, S.REVIEWING,
                                  lease_owner="w-1", lease_seconds=180)
        cur.execute(sql, p)
        assert cur.rowcount == 0                     # abandon silently


def test_queue_debounce_delay_and_claim_ack():
    s = _sub()
    register_mr(s)                                   # enqueued with debounce
    assert claim("review", "w-1") is None            # not yet available
    with tx() as cur:                                # fast-forward the delay
        cur.execute("UPDATE outbox SET available_at = now() WHERE partition_key=%s",
                    (s.mr_id,))
    msg = claim("review", "w-1")
    assert msg and msg["payload"]["mr_id"] == s.mr_id
    assert claim("review", "w-2") is None            # visibility timeout holds
    ack(msg["id"])


def test_comment_topic_is_fifo_per_mr():
    mr = f"org/repo#{uuid.uuid4().hex[:6]}"
    with tx() as cur:
        enqueue(cur, "comment", mr, "review_completed", {"sha": "v1"})
        enqueue(cur, "comment", mr, "review_completed", {"sha": "v2"})
        enqueue(cur, "comment", "other-mr", "review_completed", {"sha": "x"})
    m1 = claim("comment", "c-1")
    assert m1["payload"]["sha"] in ("v1", "x")       # v2 must NOT be deliverable
    m2 = claim("comment", "c-2")
    assert (m2 is None) or m2["payload"]["sha"] != "v2"
    # after v1 completes, v2 becomes deliverable
    for m in (m1, m2):
        if m:
            ack(m["id"])
    m3 = claim("comment", "c-3")
    if m3:
        assert m3["payload"]["sha"] in ("v2", "x")


def test_cancel_on_close():
    s = _sub()
    register_mr(s)
    assert cancel_mr(s.mr_id) == 1
    assert _status(s.mr_id, s.commit_hash) == "cancelled"
