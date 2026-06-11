"""Outbox-as-queue for Drop 1 (design doc §3.3).

The DB row is the source of truth; messages are doorbells. enqueue() is called
inside the caller's transaction so business state + event are atomic (outbox
pattern — no separate relay needed while the outbox IS the queue; a relay
appears in Drop 3 when SQS replaces this module behind the same interface).

Semantics:
  - topic 'review':  standard delivery, SKIP LOCKED, delay supported (debounce)
  - topic 'comment': FIFO per partition_key (mr_id) — a message is only
    deliverable if no earlier message for the same key is pending or in
    flight. Reviews of successive commits post serially (design doc §3.3).
"""
import json
from datetime import datetime
from typing import Any

from crp.db import tx

FIFO_TOPICS = {"comment"}


def enqueue(cur, topic: str, partition_key: str, event_type: str,
            payload: dict[str, Any], delay_seconds: int = 0) -> None:
    """Call with the cursor of the surrounding business transaction."""
    cur.execute(
        """INSERT INTO outbox (topic, partition_key, event_type, payload,
                               available_at)
           VALUES (%s, %s, %s, %s, now() + make_interval(secs => %s))""",
        (topic, partition_key, event_type, json.dumps(payload), delay_seconds),
    )


def claim(topic: str, worker: str, visibility_seconds: int = 120) -> dict | None:
    """Claim one deliverable message. Returns dict with id/event_type/payload
    or None. At-least-once: claims expire; consumers must be idempotent."""
    fifo = topic in FIFO_TOPICS
    fifo_guard = """
        AND NOT EXISTS (
          SELECT 1 FROM outbox prior
          WHERE prior.topic = o.topic
            AND prior.partition_key = o.partition_key
            AND prior.id < o.id
            AND prior.done_at IS NULL)""" if fifo else ""
    with tx() as cur:
        cur.execute(
            f"""SELECT o.id FROM outbox o
                WHERE o.topic = %s AND o.done_at IS NULL
                  AND o.available_at <= now()
                  AND (o.claimed_until IS NULL OR o.claimed_until < now())
                  {fifo_guard}
                ORDER BY o.id
                LIMIT 1
                FOR UPDATE OF o SKIP LOCKED""",
            (topic,),
        )
        row = cur.fetchone()
        if not row:
            return None
        cur.execute(
            """UPDATE outbox
               SET claimed_by = %s,
                   claimed_until = now() + make_interval(secs => %s)
               WHERE id = %s
               RETURNING id, event_type, payload, partition_key""",
            (worker, visibility_seconds, row["id"]),
        )
        msg = cur.fetchone()
    msg["payload"] = msg["payload"] if isinstance(msg["payload"], dict) \
        else json.loads(msg["payload"])
    return msg


def ack(msg_id: int) -> None:
    with tx() as cur:
        cur.execute("UPDATE outbox SET done_at = now() WHERE id = %s", (msg_id,))


def nack(msg_id: int, retry_delay_seconds: int = 5) -> None:
    """Release a claim and make the message deliverable again after a delay."""
    with tx() as cur:
        cur.execute(
            """UPDATE outbox SET claimed_by = NULL, claimed_until = NULL,
                   available_at = now() + make_interval(secs => %s)
               WHERE id = %s AND done_at IS NULL""",
            (retry_delay_seconds, msg_id),
        )


def queue_age_seconds(topic: str) -> float:
    """SLO signal (design doc §8): age of oldest undelivered message."""
    with tx() as cur:
        cur.execute(
            """SELECT EXTRACT(EPOCH FROM (now() - min(available_at)))
               FROM outbox WHERE topic = %s AND done_at IS NULL
                 AND available_at <= now()""",
            (topic,),
        )
        row = cur.fetchone()
    val = list(row.values())[0] if row else None
    return float(val) if val is not None else 0.0


def utcnow() -> datetime:
    return datetime.utcnow()
