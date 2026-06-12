"""Feedback capture integration tests — require Postgres.
Run via: make db-up && make migrate && pytest tests/integration -q
"""
import hashlib
import hmac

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

import json

from fastapi.testclient import TestClient

from crp.db import tx
from crp.services.subscription.app import app

client = TestClient(app)


def _seed_finding(mr_id, fp, comment_id):
    with tx() as cur:
        cur.execute(
            """INSERT INTO findings
                 (mr_id, commit_hash, fingerprint, category, severity,
                  description, file_path, source_agent, is_consolidated,
                  github_comment_id)
               VALUES (%s,'sha',%s,'security','major','d','a.py','judge',
                       TRUE,%s)""",
            (mr_id, fp, comment_id))


def _feedback(fp=None):
    with tx() as cur:
        if fp is None:
            cur.execute("SELECT fingerprint, mr_id, event, actor FROM finding_feedback")
        else:
            cur.execute("SELECT fingerprint, mr_id, event, actor "
                        "FROM finding_feedback WHERE fingerprint=%s", (fp,))
        return cur.fetchall()


def _sign(body: bytes) -> str:
    return "sha256=" + hmac.new(settings.github_webhook_secret.encode(), body,
                                hashlib.sha256).hexdigest()


def test_direct_api_records_reaction_by_fingerprint():
    _seed_finding("org/repo#1", "fp-1", "c1")
    r = client.post("/v1/feedback", json={"event": "reaction_down",
                                          "actor": "dev", "fingerprint": "fp-1"})
    assert r.status_code == 202 and r.json() == {"recorded": True}
    rows = _feedback(fp="fp-1")
    assert len(rows) == 1 and rows[0]["event"] == "reaction_down"
    assert rows[0]["mr_id"] == "org/repo#1"        # mr_id resolved from finding


def test_direct_api_resolves_fingerprint_from_comment_id():
    _seed_finding("org/repo#2", "fp-2", "c2")
    r = client.post("/v1/feedback", json={"event": "reaction_up",
                                          "actor": "dev", "comment_id": "c2"})
    assert r.json() == {"recorded": True}
    assert _feedback(fp="fp-2")[0]["event"] == "reaction_up"


def test_unknown_comment_is_noop():
    r = client.post("/v1/feedback", json={"event": "resolved",
                                          "comment_id": "nope"})
    assert r.json() == {"recorded": False}
    assert _feedback() == []


def test_invalid_event_is_400():
    r = client.post("/v1/feedback", json={"event": "explode",
                                          "fingerprint": "x", "mr_id": "m"})
    assert r.status_code == 400


def test_webhook_thread_resolved_records_feedback():
    _seed_finding("org/repo#3", "fp-3", "777")
    payload = {"action": "resolved", "sender": {"login": "dev"},
               "thread": {"comments": [{"id": 777}]}}
    body = json.dumps(payload).encode()
    r = client.post("/webhook/github", content=body,
                    headers={"X-Hub-Signature-256": _sign(body),
                             "X-GitHub-Event": "pull_request_review_thread",
                             "Content-Type": "application/json"})
    assert r.status_code == 202 and r.json() == {"feedback_recorded": True}
    rows = _feedback(fp="fp-3")
    assert len(rows) == 1 and rows[0]["event"] == "resolved"


def test_webhook_bad_signature_rejected():
    r = client.post("/webhook/github", content=b"{}",
                    headers={"X-Hub-Signature-256": "sha256=bad",
                             "X-GitHub-Event": "pull_request_review_thread"})
    assert r.status_code == 401
