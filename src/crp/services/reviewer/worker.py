"""Code Reviewer worker (design doc §3.4).

Claims an MR off the 'review' queue and drives it through review: fetch diff
(read-only), cache it as a blob, build shared context once, fan out one subagent
per skill as parallel asyncio tasks under a deadline budget, with a heartbeat
renewing the lease and a supersession re-check at every checkpoint (invariant 4).
Ends by persisting the RAW findings and flipping reviewing -> consolidating in
ONE guarded transaction — if that guard touches zero rows the MR was superseded
mid-review, so nothing is persisted and the message is acked. The judge/
consolidator and the `review_completed` event are T9; this is the runner.

Governance: repo access is read-only here (the only write is the eventual PR
review, posted by the commentor in T10); diff content is never logged (§7).
"""
import asyncio
import contextlib
import datetime as dt
import json
import logging
import os
import time

from crp import obs
from crp.blob import get_blobstore
from crp.config import settings
from crp.db import tx
from crp.dedup import mechanical_dedup
from crp.fingerprint import fingerprint
from crp.gateway_client import HttpGatewayClient
from crp.github.client import GitHubClient
from crp.queue import ack, claim, enqueue, nack
from crp.services.reviewer.context import build_context, filter_to_hunks
from crp.services.reviewer.skills import db_skills_provider
from crp.services.reviewer.subagent import run_subagent
from crp.states import ReviewStatus as S, build_lease_renewal, build_transition

log = logging.getLogger("crp.reviewer")

TOPIC = "review"


class _Superseded(Exception):
    """A guarded transition affected zero rows: lost the race / superseded.
    The worker abandons its work and acks the message (design §3.4 step 1)."""


# ---- helpers ------------------------------------------------------------
def _pr_number(mr_id: str) -> int:
    return int(mr_id.rsplit("#", 1)[1])


def _remaining_seconds(deadline_at) -> float:
    if deadline_at is None:
        return float(settings.review_deadline_seconds)
    return (deadline_at - dt.datetime.now(dt.timezone.utc)).total_seconds()


def _default_github() -> GitHubClient:
    return GitHubClient(app_id=settings.github_app_id,
                        installation_id=settings.github_app_installation_id)


def _must_transition(mr_id: str, sha: str, frm: S, to: S, worker: str) -> None:
    with tx() as cur:
        sql, prm = build_transition(mr_id, sha, frm, to, lease_owner=worker,
                                    lease_seconds=settings.lease_seconds)
        cur.execute(sql, prm)
        if cur.rowcount == 0:
            raise _Superseded()


def _renew(worker: str, mr_id: str, sha: str) -> None:
    with tx() as cur:
        sql, prm = build_lease_renewal(mr_id, sha, worker, settings.lease_seconds)
        cur.execute(sql, prm)


# ---- async fan-out with heartbeat --------------------------------------
async def _heartbeat(worker: str, mr_id: str, sha: str,
                     stop: asyncio.Event) -> None:
    interval = max(5.0, settings.lease_seconds / 3)
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
            return
        except asyncio.TimeoutError:
            await asyncio.to_thread(_renew, worker, mr_id, sha)


async def _review(worker: str, mr_id: str, sha: str, gateway, skills, ctx,
                  deadline_at) -> list:
    remaining = _remaining_seconds(deadline_at)
    if remaining <= 0 or not skills:
        return []
    stop = asyncio.Event()
    hb = asyncio.create_task(_heartbeat(worker, mr_id, sha, stop))
    try:
        per_agent = min(float(settings.subagent_timeout_seconds), remaining)
        # Each subagent is self-bounded (run_subagent catches its own timeout),
        # so gather never raises; the deadline caps total time via per_agent.
        return list(await asyncio.gather(
            *[run_subagent(gateway, s, ctx, timeout=per_agent) for s in skills]))
    finally:
        stop.set()
        hb.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await hb


# ---- per-message processing --------------------------------------------
def _process(worker: str, msg: dict, gateway, skills_provider, github,
             blobs) -> None:
    p = msg["payload"]
    mr_id, sha = p["mr_id"], p["commit_hash"]
    gateway = gateway or HttpGatewayClient()
    github = github or _default_github()
    blobs = blobs or get_blobstore()

    # 1-3. claim: queued -> claimed with lease
    with tx() as cur:
        cur.execute("SELECT repo_id, deadline_at FROM mr_reviews "
                    "WHERE mr_id=%s AND commit_hash=%s", (mr_id, sha))
        row = cur.fetchone()
        if row is None:
            raise _Superseded()
        repo_id, deadline_at = row["repo_id"], row["deadline_at"]
        sql, prm = build_transition(mr_id, sha, S.QUEUED, S.CLAIMED,
                                    lease_owner=worker,
                                    lease_seconds=settings.lease_seconds)
        cur.execute(sql, prm)
        if cur.rowcount == 0:
            raise _Superseded()

    # 4. fetch diff (read-only) -> blob -> diff_blob_ref
    diff = github.fetch_diff(repo_id, _pr_number(mr_id))
    ref = blobs.put(repo_id, mr_id, sha, diff)
    with tx() as cur:
        cur.execute("UPDATE mr_reviews SET diff_blob_ref=%s, updated_at=now() "
                    "WHERE mr_id=%s AND commit_hash=%s", (ref, mr_id, sha))

    # 5. claimed -> reviewing (checkpoint)
    _must_transition(mr_id, sha, S.CLAIMED, S.REVIEWING, worker)

    # 6. build context once; 7-8. fan out under deadline w/ heartbeat
    ctx = build_context(diff, repo_id, mr_id, sha)
    skills = skills_provider(repo_id)
    results = asyncio.run(
        _review(worker, mr_id, sha, gateway, skills, ctx, deadline_at))

    # 9-11. supersession checkpoint + persist RAW findings, atomically
    _persist(worker, mr_id, sha, repo_id, results, ctx)

    # 12. fan in: mechanical dedup -> judge -> consolidated persist + event (T9)
    coverage = {r.source_agent: r.completed for r in results}
    _consolidate(worker, mr_id, sha, repo_id, results, coverage, ctx, gateway)
    obs.incr("reviews_reviewed")
    log.info("reviewed mr=%s sha=%s skills=%d", mr_id, sha[:8], len(skills))


def _persist(worker: str, mr_id: str, sha: str, repo_id: str, results,
             ctx) -> None:
    with tx() as cur:
        # The flip to consolidating IS the supersession checkpoint: if it
        # touches zero rows we never insert findings (the tx rolls back).
        sql, prm = build_transition(mr_id, sha, S.REVIEWING, S.CONSOLIDATING,
                                    lease_owner=worker,
                                    lease_seconds=settings.lease_seconds)
        cur.execute(sql, prm)
        if cur.rowcount == 0:
            raise _Superseded()
        for res in results:
            for f in filter_to_hunks(res.findings, ctx):
                fp = fingerprint(repo_id, f.file_path, f.category,
                                 f.issue_class, f.snippet)
                cur.execute(
                    """INSERT INTO findings
                         (mr_id, commit_hash, fingerprint, category, severity,
                          description, suggested_fix, file_path, line_start,
                          line_end, diff_side, source_agent, confidence,
                          is_consolidated)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,FALSE)""",
                    (mr_id, sha, fp, f.category, f.severity, f.description,
                     f.suggested_fix, f.file_path, f.line_start, f.line_end,
                     f.diff_side, res.source_agent, f.confidence))
        cur.execute(
            "UPDATE mr_reviews SET tokens_in=tokens_in+%s, "
            "tokens_out=tokens_out+%s WHERE mr_id=%s AND commit_hash=%s",
            (sum(r.tokens_in for r in results),
             sum(r.tokens_out for r in results), mr_id, sha))


# ---- consolidation (judge) stage ---------------------------------------
def _consolidate(worker: str, mr_id: str, sha: str, repo_id: str, results,
                 coverage: dict, ctx, gateway) -> None:
    """Mechanical dedup -> judge -> persist consolidated set + emit the
    review_completed event, in one supersession-checked transaction (§3.4 step
    5-6). Raw rows stay in the DB; only the consolidated set is posted."""
    raw = [f for r in results for f in filter_to_hunks(r.findings, ctx)]
    deduped = mechanical_dedup(raw)

    # Checkpoint before the judge (invariant 4): still ours and consolidating?
    with tx() as cur:
        cur.execute("SELECT status, lease_owner FROM mr_reviews "
                    "WHERE mr_id=%s AND commit_hash=%s", (mr_id, sha))
        row = cur.fetchone()
    if (row is None or row["status"] != S.CONSOLIDATING.value
            or row["lease_owner"] != worker):
        raise _Superseded()

    consolidated = asyncio.run(
        _judge(gateway, deduped, coverage, repo_id, mr_id, sha))
    _persist_consolidated(worker, mr_id, sha, repo_id, consolidated, coverage)


async def _judge(gateway, deduped, coverage, repo_id, mr_id, commit_hash):
    """One judge call; on failure fall back to the mechanical-dedup set so a
    flaky judge never drops a whole review (coverage degrades, doesn't crash)."""
    if not deduped:
        return []
    payload = [f.model_dump() for f in deduped]
    timeout = float(settings.subagent_timeout_seconds)
    try:
        res = await asyncio.wait_for(
            gateway.judge(findings=payload, coverage=coverage, repo_id=repo_id,
                          mr_id=mr_id, commit_hash=commit_hash, timeout=timeout),
            timeout=timeout)
        return res.findings
    except Exception as e:
        log.warning("judge failed mr=%s (%s); using mechanical dedup",
                    mr_id, type(e).__name__)
        return deduped


def _persist_consolidated(worker: str, mr_id: str, sha: str, repo_id: str,
                          findings, coverage: dict) -> None:
    with tx() as cur:
        # consolidating -> persisting IS the supersession gate (§5 invariant 4);
        # clear_lease hands the row off to the commentor with no live lease.
        sql, prm = build_transition(mr_id, sha, S.CONSOLIDATING, S.PERSISTING,
                                    lease_owner=worker, clear_lease=True)
        cur.execute(sql, prm)
        if cur.rowcount == 0:
            raise _Superseded()
        for f in findings:
            fp = fingerprint(repo_id, f.file_path, f.category, f.issue_class,
                             f.snippet)
            cur.execute(
                """INSERT INTO findings
                     (mr_id, commit_hash, fingerprint, category, severity,
                      description, suggested_fix, file_path, line_start,
                      line_end, diff_side, source_agent, confidence,
                      is_consolidated)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'judge',%s,TRUE)""",
                (mr_id, sha, fp, f.category, f.severity, f.description,
                 f.suggested_fix, f.file_path, f.line_start, f.line_end,
                 f.diff_side, f.confidence))
        cur.execute("UPDATE mr_reviews SET coverage=%s, updated_at=now() "
                    "WHERE mr_id=%s AND commit_hash=%s",
                    (json.dumps(coverage), mr_id, sha))
        # FIFO-per-MR doorbell for the commentor (T10).
        enqueue(cur, "comment", mr_id, "review_completed",
                {"mr_id": mr_id, "commit_hash": sha, "repo_id": repo_id})


# ---- entry points -------------------------------------------------------
def run_once(worker: str, *, gateway=None, skills_provider=db_skills_provider,
             github=None, blobs=None) -> bool:
    """Claim and process one MR. Returns True if a message was claimed.
    Dependencies are injectable so the loop is testable without network/LLM."""
    msg = claim(TOPIC, worker)
    if msg is None:
        return False
    p = msg["payload"]
    with obs.trace(p.get("mr_id"), p.get("commit_hash")):
        try:
            _process(worker, msg, gateway, skills_provider, github, blobs)
            ack(msg["id"])
        except _Superseded:
            ack(msg["id"])                       # nothing to do; drop cleanly
        except Exception:
            log.exception("review failed; nacking for retry")
            nack(msg["id"])
    return True


def main() -> None:
    obs.setup_logging()
    worker = f"reviewer-{os.getpid()}"
    log.info("reviewer worker up id=%s", worker)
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
