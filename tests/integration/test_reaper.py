"""Reaper integration tests — require Postgres.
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
from crp.queue import claim
from crp.services.reaper.main import reap_once


def _seed(mr_id, sha, status, *, attempts=0, lease_offset=None, updated_age=0):
    """lease_offset: seconds from now for lease_expires (negative=expired,
    positive=live, None=unleased). updated_age: seconds to backdate updated_at."""
    with tx() as cur:
        cur.execute(
            """INSERT INTO mr_reviews
                 (mr_id, commit_hash, repo_id, mr_url, author, status, attempts)
               VALUES (%s,%s,'org/repo',%s,'dev',%s,%s)""",
            (mr_id, sha, f"https://gh/{mr_id}", status, attempts))
        if lease_offset is not None:
            cur.execute("UPDATE mr_reviews SET lease_owner='w-dead', "
                        "lease_expires=now()+make_interval(secs=>%s) "
                        "WHERE mr_id=%s AND commit_hash=%s",
                        (lease_offset, mr_id, sha))
        if updated_age:
            cur.execute("UPDATE mr_reviews SET updated_at=now()-make_interval"
                        "(secs=>%s) WHERE mr_id=%s AND commit_hash=%s",
                        (updated_age, mr_id, sha))


def _row(mr_id, sha):
    with tx() as cur:
        cur.execute("SELECT status, attempts FROM mr_reviews "
                    "WHERE mr_id=%s AND commit_hash=%s", (mr_id, sha))
        return cur.fetchone()


def _dlq_reasons(mr_id):
    with tx() as cur:
        cur.execute("SELECT reason FROM dlq WHERE mr_id=%s", (mr_id,))
        return [r["reason"] for r in cur.fetchall()]


def test_expired_lease_requeues_and_reemits_doorbell():
    _seed("org/repo#1", "s1", "reviewing", attempts=0, lease_offset=-60)
    assert reap_once()["requeued"] == 1
    row = _row("org/repo#1", "s1")
    assert row["status"] == "queued" and row["attempts"] == 1
    msg = claim("review", "w-test")
    assert msg and msg["payload"]["mr_id"] == "org/repo#1"   # re-emitted event


def test_max_attempts_routes_to_dlq():
    _seed("org/repo#2", "s2", "reviewing",
          attempts=settings.max_attempts - 1, lease_offset=-60)
    assert reap_once()["dlq"] == 1
    assert _row("org/repo#2", "s2")["status"] == "failed"
    assert _dlq_reasons("org/repo#2") == ["max_attempts"]
    assert claim("review", "w") is None                     # no requeue doorbell


def test_hard_reap_stuck_nonterminal_row():
    # live lease (skips pass 1) but wedged past the hard cap -> failed in pass 2.
    _seed("org/repo#3", "s3", "posting", lease_offset=9999,
          updated_age=settings.hard_reap_seconds + 60)
    assert reap_once()["hard_reaped"] == 1
    assert _row("org/repo#3", "s3")["status"] == "failed"
    assert _dlq_reasons("org/repo#3") == ["hard_reap"]


def test_live_recent_row_is_untouched():
    _seed("org/repo#4", "s4", "reviewing", lease_offset=9999, updated_age=0)
    assert reap_once() == {"requeued": 0, "dlq": 0, "hard_reaped": 0}
    assert _row("org/repo#4", "s4")["status"] == "reviewing"


def test_persisting_handoff_never_lease_requeued_but_hard_reaped_when_stale():
    _seed("org/repo#5", "s5", "persisting", lease_offset=None, updated_age=0)
    _seed("org/repo#6", "s6", "persisting", lease_offset=None,
          updated_age=settings.hard_reap_seconds + 60)
    counts = reap_once()
    assert counts["requeued"] == 0                  # NULL lease => never requeued
    assert counts["hard_reaped"] == 1               # only the stale one
    assert _row("org/repo#5", "s5")["status"] == "persisting"
    assert _row("org/repo#6", "s6")["status"] == "failed"
