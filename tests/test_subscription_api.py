"""Testing crp.services.subscription.app — three layers.

LAYER 1 (pure unit, no app):       verify_signature — see test_webhook_sig.py
LAYER 2 (API contract, NO database): TestClient + monkeypatched register_mr /
                                     cancel_mr. Tests routing, auth, payload
                                     normalization, status codes. Fast, runs
                                     anywhere — this is what CI runs on every
                                     push.
LAYER 3 (API through to Postgres):   TestClient + real DB. Tests that one HTTP
                                     call produces exactly the right rows in
                                     mr_reviews and outbox. Marked
                                     'integration'; skipped without a DB.

Run: PYTHONPATH=src pytest tests/test_subscription_api.py -q
"""
import hashlib
import hmac
import json
import uuid

import pytest
from fastapi.testclient import TestClient

from crp.config import settings
from crp.services.subscription import app as sub_module
from crp.services.subscription.app import app

client = TestClient(app)


# ---------- helpers ---------------------------------------------------------

def sign(body: bytes) -> str:
    """Compute the header GitHub would send. Reuse this in manual curl tests."""
    digest = hmac.new(settings.github_webhook_secret.encode(), body,
                      hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def pr_event(action="opened", repo="org/repo", number=42, sha="abc123",
             author="krishna") -> bytes:
    """Minimal but structurally-faithful GitHub pull_request payload."""
    return json.dumps({
        "action": action,
        "repository": {"full_name": repo},
        "pull_request": {
            "number": number,
            "html_url": f"https://github.com/{repo}/pull/{number}",
            "user": {"login": author},
            "head": {"sha": sha},
        },
    }).encode()


def post_webhook(body: bytes, signature: str | None = None,
                 event: str = "pull_request"):
    headers = {"X-GitHub-Event": event,
               "Content-Type": "application/json"}
    if signature is not None:
        headers["X-Hub-Signature-256"] = signature
    return client.post("/webhook/github", content=body, headers=headers)


# ---------- LAYER 2: API contract, register/cancel mocked out ---------------

@pytest.fixture
def captured(monkeypatch):
    """Replace the DB-touching functions; capture what the route passes in."""
    calls = {}

    def fake_register(submission):
        calls["register"] = submission
        return {"registered": True, "superseded_versions": 0}

    def fake_cancel(mr_id):
        calls["cancel"] = mr_id
        return 1

    monkeypatch.setattr(sub_module, "register_mr", fake_register)
    monkeypatch.setattr(sub_module, "cancel_mr", fake_cancel)
    return calls


def test_valid_webhook_returns_202_and_normalizes(captured):
    body = pr_event(action="opened", repo="acme/api", number=7, sha="deadbeef")
    r = post_webhook(body, sign(body))
    assert r.status_code == 202
    sub = captured["register"]
    assert sub.mr_id == "acme/api#7"           # repo#number convention
    assert sub.commit_hash == "deadbeef"
    assert sub.repo_id == "acme/api"
    assert sub.author == "krishna"


def test_synchronize_event_registers_new_version(captured):
    body = pr_event(action="synchronize", sha="v2sha")
    assert post_webhook(body, sign(body)).status_code == 202
    assert captured["register"].commit_hash == "v2sha"


def test_closed_event_cancels_not_registers(captured):
    body = pr_event(action="closed")
    r = post_webhook(body, sign(body))
    assert r.status_code == 202
    assert r.json() == {"cancelled_versions": 1}
    assert captured["cancel"] == "org/repo#42"
    assert "register" not in captured


def test_bad_signature_is_401_and_touches_nothing(captured):
    body = pr_event()
    assert post_webhook(body, "sha256=" + "0" * 64).status_code == 401
    assert post_webhook(body, None).status_code == 401
    assert captured == {}                       # security: no side effects


def test_tampered_body_fails_signature(captured):
    body = pr_event()
    good_sig = sign(body)
    tampered = body.replace(b"krishna", b"attacker")
    assert post_webhook(tampered, good_sig).status_code == 401


def test_irrelevant_github_event_is_acked_but_ignored(captured):
    body = b'{"zen":"Design for failure."}'
    r = post_webhook(body, sign(body), event="ping")
    assert r.status_code == 202
    assert r.json() == {"ignored": "ping"}
    assert captured == {}


def test_unhandled_pr_action_is_ignored(captured):
    body = pr_event(action="labeled")
    r = post_webhook(body, sign(body))
    assert r.json() == {"ignored": "labeled"}
    assert captured == {}


def test_direct_api_validates_payload(captured):
    r = client.post("/v1/mrs", json={"mr_id": "x"})          # missing fields
    assert r.status_code == 422
    ok = {"mr_id": "org/repo#9", "repo_id": "org/repo",
          "mr_url": "https://github.com/org/repo/pull/9",
          "author": "dev", "commit_hash": "f00d"}
    assert client.post("/v1/mrs", json=ok).status_code == 202
    assert captured["register"].mr_id == "org/repo#9"


def test_healthz():
    assert client.get("/healthz").status_code == 204


# ---------- LAYER 3: same HTTP surface, real database ------------------------

try:
    import psycopg
    psycopg.connect(settings.database_url, connect_timeout=2).close()
    _DB = True
except Exception:
    _DB = False


@pytest.mark.integration
@pytest.mark.skipif(not _DB, reason="no database available")
def test_webhook_to_database_roundtrip():
    from crp.db import tx
    repo, num = "org/repo", uuid.uuid4().int % 10**6
    mr_id = f"{repo}#{num}"

    body = pr_event(action="opened", number=num, sha="v1")
    assert post_webhook(body, sign(body)).json()["registered"] is True

    body2 = pr_event(action="synchronize", number=num, sha="v2")
    assert post_webhook(body2, sign(body2)).json()["superseded_versions"] == 1

    with tx() as cur:
        cur.execute("""SELECT commit_hash, status FROM mr_reviews
                       WHERE mr_id=%s ORDER BY commit_hash""", (mr_id,))
        rows = {r["commit_hash"]: r["status"] for r in cur.fetchall()}
        assert rows == {"v1": "superseded", "v2": "queued"}
        cur.execute("""SELECT count(*) AS c FROM outbox
                       WHERE partition_key=%s AND topic='review'
                         AND available_at > now()""", (mr_id,))
        assert cur.fetchone()["c"] == 2          # both debounced, neither due yet
