"""Review state machine (design doc §5).

Invariant 2: every transition is a conditional UPDATE guarded by expected
status (and lease owner for active states). Zero rows updated == lost the
race == abandon silently. build_transition() returns (sql, params) so the
guard logic is unit-testable without a database.
"""
from enum import StrEnum


class ReviewStatus(StrEnum):
    RECEIVED = "received"
    QUEUED = "queued"
    CLAIMED = "claimed"
    REVIEWING = "reviewing"
    CONSOLIDATING = "consolidating"
    PERSISTING = "persisting"
    POSTING = "posting"
    COMPLETED = "completed"
    SUPERSEDED = "superseded"
    CANCELLED = "cancelled"
    FAILED = "failed"


ACTIVE = {ReviewStatus.CLAIMED, ReviewStatus.REVIEWING, ReviewStatus.CONSOLIDATING,
          ReviewStatus.PERSISTING, ReviewStatus.POSTING}
TERMINAL = {ReviewStatus.COMPLETED, ReviewStatus.SUPERSEDED,
            ReviewStatus.CANCELLED, ReviewStatus.FAILED}

_FORWARD = {
    ReviewStatus.RECEIVED: {ReviewStatus.QUEUED},
    ReviewStatus.QUEUED: {ReviewStatus.CLAIMED},
    ReviewStatus.CLAIMED: {ReviewStatus.REVIEWING},
    ReviewStatus.REVIEWING: {ReviewStatus.CONSOLIDATING},
    ReviewStatus.CONSOLIDATING: {ReviewStatus.PERSISTING},
    ReviewStatus.PERSISTING: {ReviewStatus.POSTING},
    ReviewStatus.POSTING: {ReviewStatus.COMPLETED},
}


def allowed(cur: ReviewStatus, nxt: ReviewStatus) -> bool:
    if nxt in (ReviewStatus.SUPERSEDED, ReviewStatus.CANCELLED, ReviewStatus.FAILED):
        return cur not in TERMINAL          # interrupts allowed from any non-terminal
    if nxt == ReviewStatus.QUEUED and cur in ACTIVE:
        return True                          # reaper requeue
    return nxt in _FORWARD.get(cur, set())


def build_transition(mr_id: str, commit: str, expect: ReviewStatus,
                     to: ReviewStatus, lease_owner: str | None = None,
                     lease_seconds: int | None = None,
                     clear_lease: bool = False, claim_unleased: bool = False):
    """Conditional-update SQL for a single transition.

    clear_lease=True forces lease_owner/expires to NULL even for a non-terminal
    target — used for the reviewer->commentor hand-off (consolidating ->
    persisting): the reviewer is done and won't heartbeat, so the row must carry
    no lease (the comment queue is the doorbell; the reaper's hard-reap is the
    only safety net) until the commentor re-leases it on persisting -> posting.

    claim_unleased=True claims that handed-off (unleased) active row: the WHERE
    guards `lease_owner IS NULL` instead of `lease_owner = me`, while a fresh
    lease is still set. Used for persisting -> posting by the commentor."""
    if not allowed(expect, to):
        raise ValueError(f"illegal transition {expect} -> {to}")
    clears = to in TERMINAL or to == ReviewStatus.QUEUED or clear_lease
    sets = ["status = %s", "updated_at = now()"]
    params: list = [to.value]
    if lease_seconds is not None and not clears:
        sets.append("lease_owner = %s")
        sets.append("lease_expires = now() + make_interval(secs => %s)")
        params += [lease_owner, lease_seconds]
    if clears:
        sets.append("lease_owner = NULL")
        sets.append("lease_expires = NULL")
    where = ["mr_id = %s", "commit_hash = %s", "status = %s"]
    params += [mr_id, commit, expect.value]
    if claim_unleased and expect in ACTIVE:
        where.append("lease_owner IS NULL")
    elif expect in ACTIVE and lease_owner is not None:
        where.append("lease_owner = %s")
        params.append(lease_owner)
    sql = f"UPDATE mr_reviews SET {', '.join(sets)} WHERE {' AND '.join(where)}"
    return sql, params


def build_lease_renewal(mr_id: str, commit: str, worker: str,
                        lease_seconds: int):
    """Heartbeat (invariant 3): extend the lease iff we still own it and the
    review is still active. Same guard philosophy as build_transition — zero
    rows means the lease was lost (reaper requeued us / superseded), so the
    caller should stop. Pure SQL builder; unit-testable without a database."""
    actives = sorted(s.value for s in ACTIVE)
    placeholders = ", ".join(["%s"] * len(actives))
    sql = ("UPDATE mr_reviews "
           "SET lease_expires = now() + make_interval(secs => %s), "
           "updated_at = now() "
           "WHERE mr_id = %s AND commit_hash = %s AND lease_owner = %s "
           f"AND status IN ({placeholders})")
    params = [lease_seconds, mr_id, commit, worker, *actives]
    return sql, params
