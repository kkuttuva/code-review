"""MR Subscription Service (design doc §3.1).

Does ONLY: verify signature, normalize, transactionally register (upsert +
supersede older versions + enqueue with debounce delay), return 202.
Diff fetching is the reviewer's job. GitHub expects a reply within ~10s.
"""
import hashlib
import hmac
import logging

from fastapi import FastAPI, Header, HTTPException, Request, Response
from pydantic import BaseModel

from crp import feedback, obs
from crp.config import settings
from crp.db import tx
from crp.feedback import record_feedback
from crp.models import MRSubmission
from crp.queue import enqueue
from crp.states import ReviewStatus as S

log = logging.getLogger("crp.subscription")
obs.setup_logging()
app = FastAPI(title="CRP MR Subscription")


def verify_signature(body: bytes, signature: str | None) -> bool:
    if not signature or not signature.startswith("sha256="):
        return False
    expected = hmac.new(settings.github_webhook_secret.encode(), body,
                        hashlib.sha256).hexdigest()
    return hmac.compare_digest(signature.removeprefix("sha256="), expected)


def register_mr(sub: MRSubmission) -> dict:
    """One transaction: upsert (idempotent on (mr_id, commit)), supersede
    older in-flight versions, enqueue with debounce. Duplicate webhook
    deliveries are no-ops by construction."""
    with obs.trace(sub.mr_id, sub.commit_hash), tx() as cur:
        # Supersede every non-terminal review of an OLDER version of this MR.
        cur.execute(
            """UPDATE mr_reviews
               SET status = %s, lease_owner = NULL, lease_expires = NULL,
                   updated_at = now()
               WHERE mr_id = %s AND commit_hash <> %s
                 AND status NOT IN ('completed','superseded','cancelled','failed')""",
            (S.SUPERSEDED.value, sub.mr_id, sub.commit_hash),
        )
        superseded = cur.rowcount
        cur.execute(
            """INSERT INTO mr_reviews
                 (mr_id, commit_hash, repo_id, mr_url, author, status,
                  deadline_at)
               VALUES (%s, %s, %s, %s, %s, %s,
                       now() + make_interval(secs => %s))
               ON CONFLICT (mr_id, commit_hash) DO NOTHING""",
            (sub.mr_id, sub.commit_hash, sub.repo_id, sub.mr_url, sub.author,
             S.QUEUED.value, settings.review_deadline_seconds
             + settings.debounce_seconds),
        )
        inserted = cur.rowcount == 1
        if inserted:
            enqueue(cur, topic="review", partition_key=sub.mr_id,
                    event_type="review_requested",
                    payload={"mr_id": sub.mr_id, "commit_hash": sub.commit_hash,
                             "repo_id": sub.repo_id},
                    delay_seconds=settings.debounce_seconds)
        if inserted:
            obs.incr("mrs_registered")
        obs.incr("mrs_superseded", superseded)
        log.info("registered mr=%s sha=%s new=%s superseded=%d",
                 sub.mr_id, sub.commit_hash[:8], inserted, superseded)
        return {"registered": inserted, "superseded_versions": superseded}


def cancel_mr(mr_id: str) -> int:
    with tx() as cur:
        cur.execute(
            """UPDATE mr_reviews SET status = %s, updated_at = now()
               WHERE mr_id = %s
                 AND status NOT IN ('completed','superseded','cancelled','failed')""",
            (S.CANCELLED.value, mr_id),
        )
        return cur.rowcount


@app.post("/webhook/github", status_code=202)
async def github_webhook(request: Request,
                          x_hub_signature_256: str | None = Header(None),
                          x_github_event: str | None = Header(None)):
    body = await request.body()
    if not verify_signature(body, x_hub_signature_256):
        raise HTTPException(401, "bad signature")
    if x_github_event in ("pull_request_review_thread",
                          "pull_request_review_comment"):
        fb = feedback.from_webhook(x_github_event, await request.json())
        if fb is None:
            return {"ignored": x_github_event}
        return {"feedback_recorded": record_feedback(**fb)}
    if x_github_event != "pull_request":
        return {"ignored": x_github_event}
    evt = await request.json()
    action = evt.get("action")
    pr = evt.get("pull_request", {})
    mr_id = f'{evt["repository"]["full_name"]}#{pr["number"]}'
    if action in ("opened", "synchronize", "reopened", "ready_for_review"):
        return register_mr(MRSubmission(
            mr_id=mr_id,
            repo_id=evt["repository"]["full_name"],
            mr_url=pr["html_url"],
            author=pr["user"]["login"],
            commit_hash=pr["head"]["sha"],
        ))
    if action == "closed":
        return {"cancelled_versions": cancel_mr(mr_id)}
    return {"ignored": action}


@app.post("/v1/mrs", status_code=202)
def submit_mr(sub: MRSubmission):
    """Direct API per requirements: URL, create time, author (+ repo/sha)."""
    return register_mr(sub)


class FeedbackIn(BaseModel):
    event: str                                    # see crp.feedback.FEEDBACK_EVENTS
    actor: str | None = None
    fingerprint: str | None = None
    mr_id: str | None = None
    comment_id: str | None = None                 # bot comment to resolve from


@app.post("/v1/feedback", status_code=202)
def submit_feedback(fb: FeedbackIn):
    """Direct feedback ingestion (reactions, classified replies) — the path
    GitHub can't deliver as a webhook. Writes finding_feedback (§6)."""
    try:
        recorded = record_feedback(event=fb.event, actor=fb.actor,
                                   fingerprint=fb.fingerprint, mr_id=fb.mr_id,
                                   comment_id=fb.comment_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"recorded": recorded}


@app.get("/metrics")
def metrics():
    return Response(obs.render_prometheus(), media_type="text/plain")


@app.get("/healthz")
def healthz():
    return Response(status_code=204)
