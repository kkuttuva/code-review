"""Feedback capture (design doc §6).

Inbound signals on the bot's comments — thread resolutions, reactions, replies —
are written to `finding_feedback`, keyed by the finding's fingerprint, as the
labelled data for tuning per-skill precision/recall. A comment is mapped back to
its finding via `findings.github_comment_id` (recorded by the commentor, T10);
signals on comments that aren't ours are ignored.

GitHub does not deliver reactions as webhooks, so reactions arrive via the direct
API (`POST /v1/feedback`); thread-resolved and comment-reply webhooks are mapped
by `from_webhook`. Both paths funnel into `record_feedback`.
"""
import logging

from crp.db import tx

log = logging.getLogger("crp.feedback")

FEEDBACK_EVENTS = {"resolved", "reaction_up", "reaction_down",
                   "reply_fp", "reply_other"}


def record_feedback(*, event: str, actor: str | None = None,
                    fingerprint: str | None = None, mr_id: str | None = None,
                    comment_id: str | None = None) -> bool:
    """Insert one finding_feedback row. Identify the finding by fingerprint, or
    resolve it from a bot comment_id. Returns False (no-op) when the comment/
    fingerprint isn't one of ours. Raises ValueError on an unknown event."""
    if event not in FEEDBACK_EVENTS:
        raise ValueError(f"unknown feedback event: {event}")
    with tx() as cur:
        if fingerprint is None:
            if comment_id is None:
                raise ValueError("need fingerprint or comment_id")
            cur.execute("SELECT fingerprint, mr_id FROM findings "
                        "WHERE github_comment_id=%s LIMIT 1", (comment_id,))
            row = cur.fetchone()
            if row is None:
                return False                       # not on one of our comments
            fingerprint, mr_id = row["fingerprint"], row["mr_id"]
        elif mr_id is None:
            cur.execute("SELECT mr_id FROM findings WHERE fingerprint=%s LIMIT 1",
                        (fingerprint,))
            row = cur.fetchone()
            mr_id = row["mr_id"] if row else None
        if mr_id is None:
            return False
        cur.execute("INSERT INTO finding_feedback (fingerprint, mr_id, event, "
                    "actor) VALUES (%s,%s,%s,%s)",
                    (fingerprint, mr_id, event, actor))
    log.info("feedback fp=%s event=%s actor=%s", fingerprint, event, actor)
    return True


def _sender(payload: dict) -> str | None:
    return (payload.get("sender") or {}).get("login")


def from_webhook(event_type: str, payload: dict) -> dict | None:
    """Map a GitHub webhook into record_feedback kwargs, or None to ignore.

    - pull_request_review_thread / resolved -> 'resolved' (thread's first comment)
    - pull_request_review_comment / created reply -> 'reply_other' (in_reply_to)
    """
    if (event_type == "pull_request_review_thread"
            and payload.get("action") == "resolved"):
        comments = (payload.get("thread") or {}).get("comments") or []
        if not comments:
            return None
        return {"event": "resolved", "actor": _sender(payload),
                "comment_id": str(comments[0].get("id"))}
    if (event_type == "pull_request_review_comment"
            and payload.get("action") == "created"):
        comment = payload.get("comment") or {}
        reply_to = comment.get("in_reply_to_id")
        if reply_to is None:
            return None                            # top-level comment, not a reply
        return {"event": "reply_other",
                "actor": (comment.get("user") or {}).get("login"),
                "comment_id": str(reply_to)}
    return None
