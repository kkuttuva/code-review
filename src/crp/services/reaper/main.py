"""Reaper (design doc §5 invariant 3).

The defense against stuck rows — from crashes AND bugs. Two passes per tick:

1. **Lease-expiry requeue.** An active row whose lease expired (its worker died
   mid-call) is reset to `queued` with `attempts+1` and a fresh `review` doorbell
   — unless `attempts` would reach `max_attempts`, in which case it goes to
   `failed` + DLQ. Handed-off `persisting` rows carry NO lease (lease_expires
   NULL), so they are never lease-requeued — the comment queue drives them.
2. **Hard reap.** Any non-terminal row whose `updated_at` is older than
   `hard_reap_seconds` (~10 min) is failed to the DLQ regardless of lease — the
   backstop for zombie rows a bug left wedged (including a `persisting` row the
   commentor never picked up).

DLQ rows are logged at WARNING (the alert). Replay procedure: fix the cause,
reset `attempts`, re-enqueue a `review` doorbell (documented fully in T14).
Both passes use FOR UPDATE SKIP LOCKED so the reaper never fights a live worker.
"""
import json
import logging
import time

from crp import obs
from crp.config import settings
from crp.db import tx
from crp.queue import enqueue, queue_age_seconds
from crp.states import ACTIVE, TERMINAL

log = logging.getLogger("crp.reaper")

_ACTIVE = sorted(s.value for s in ACTIVE)
_TERMINAL = sorted(s.value for s in TERMINAL)
_BATCH = 100


def _placeholders(values) -> str:
    return ", ".join(["%s"] * len(values))


def _to_dlq(cur, row: dict, reason: str) -> None:
    cur.execute(
        "UPDATE mr_reviews SET status='failed', error=%s, lease_owner=NULL, "
        "lease_expires=NULL, updated_at=now() WHERE mr_id=%s AND commit_hash=%s",
        (reason, row["mr_id"], row["commit_hash"]))
    cur.execute(
        "INSERT INTO dlq (mr_id, commit_hash, reason, payload) VALUES (%s,%s,%s,%s)",
        (row["mr_id"], row["commit_hash"], reason,
         json.dumps({"from_status": row["status"], "attempts": row["attempts"]})))
    log.warning("DLQ mr=%s sha=%s reason=%s from=%s attempts=%s",      # alert
                row["mr_id"], row["commit_hash"][:8], reason, row["status"],
                row["attempts"])


def _requeue(cur, row: dict, new_attempts: int) -> None:
    cur.execute(
        "UPDATE mr_reviews SET status='queued', attempts=%s, lease_owner=NULL, "
        "lease_expires=NULL, updated_at=now() WHERE mr_id=%s AND commit_hash=%s",
        (new_attempts, row["mr_id"], row["commit_hash"]))
    enqueue(cur, "review", row["mr_id"], "review_requested",
            {"mr_id": row["mr_id"], "commit_hash": row["commit_hash"],
             "repo_id": row["repo_id"]})
    log.info("requeued mr=%s sha=%s attempt=%d", row["mr_id"],
             row["commit_hash"][:8], new_attempts)


def reap_once() -> dict:
    """One reaper tick. Returns counts {requeued, dlq, hard_reaped}."""
    requeued = dlq = hard = 0

    # Pass 1: expired-lease active rows.
    with tx() as cur:
        cur.execute(
            f"SELECT mr_id, commit_hash, repo_id, status, attempts "
            f"FROM mr_reviews "
            f"WHERE status IN ({_placeholders(_ACTIVE)}) "
            f"  AND lease_expires IS NOT NULL AND lease_expires < now() "
            f"ORDER BY lease_expires LIMIT {_BATCH} FOR UPDATE SKIP LOCKED",
            _ACTIVE)
        for row in cur.fetchall():
            with obs.trace(row["mr_id"], row["commit_hash"]):
                new_attempts = row["attempts"] + 1
                if new_attempts >= settings.max_attempts:
                    _to_dlq(cur, row, "max_attempts")
                    dlq += 1
                else:
                    _requeue(cur, row, new_attempts)
                    requeued += 1

    # Pass 2: hard reap — non-terminal rows stuck past the hard cap, any lease.
    with tx() as cur:
        cur.execute(
            f"SELECT mr_id, commit_hash, repo_id, status, attempts "
            f"FROM mr_reviews "
            f"WHERE status NOT IN ({_placeholders(_TERMINAL)}) "
            f"  AND updated_at < now() - make_interval(secs => %s) "
            f"ORDER BY updated_at LIMIT {_BATCH} FOR UPDATE SKIP LOCKED",
            [*_TERMINAL, settings.hard_reap_seconds])
        for row in cur.fetchall():
            with obs.trace(row["mr_id"], row["commit_hash"]):
                _to_dlq(cur, row, "hard_reap")
                hard += 1

    obs.incr("reaper_requeued", requeued)
    obs.incr("reaper_dlq", dlq)
    obs.incr("reaper_hard_reaped", hard)
    return {"requeued": requeued, "dlq": dlq, "hard_reaped": hard}


def _log_queue_age() -> None:
    """SLO probe (design doc §8): age of the oldest undelivered message."""
    for topic in ("review", "comment"):
        log.info("queue_age topic=%s seconds=%.1f", topic,
                 queue_age_seconds(topic))


def main() -> None:
    obs.setup_logging()
    log.info("reaper up (lease=%ss hard=%ss max_attempts=%d)",
             settings.lease_seconds, settings.hard_reap_seconds,
             settings.max_attempts)
    while True:
        try:
            counts = reap_once()
            if any(counts.values()):
                log.info("reaped %s", counts)
            _log_queue_age()
        except Exception:
            log.exception("reap_once crashed")
        time.sleep(10.0)


if __name__ == "__main__":
    main()
