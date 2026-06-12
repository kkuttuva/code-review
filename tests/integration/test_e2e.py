"""End-to-end pipeline test (design doc §3, §5) — requires Postgres.

Drives the whole Drop-1 flow against real Postgres (docker-compose) with the
mock GitHub and mock LLM gateway running in-process over ASGI (Drop 1 runs those
as local processes; Drop 2 containerizes them):

    submit MR -> reviewer (subagents via mock gateway -> judge) -> commentor
              -> review posted to mock GitHub + sticky summary

Plus the supersession race: v2 lands while v1 is still queued; only v2 is
reviewed and posted, v1 is discarded.

Run via: make db-up && make migrate && pytest tests/integration/test_e2e.py -q
"""
import httpx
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

from fastapi.testclient import TestClient

from crp.blob import LocalBlobStore
from crp.db import tx
from crp.gateway_client import HttpGatewayClient
from crp.github import GitHubClient
from crp.github.auth import FakeSigner
from crp.models import MRSubmission
from crp.services.gateway.app import app as gateway_app
from crp.services.mockgithub.app import app as mockgithub_app
from crp.services.reviewer.worker import run_once as review_once
from crp.services.commentor.worker import run_once as comment_once
from crp.services.subscription.app import register_mr
from crp.skills import seed

MR, REPO, NUMBER = "octo/repo#7", "octo/repo", 7


class AsgiGateway:
    """Drives the real gateway app (mock provider) over ASGI. A fresh client per
    call avoids reusing an httpx client across the reviewer's per-call loops."""
    def __init__(self, app):
        self.app = app

    async def review(self, **kw):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                     base_url="http://gw") as c:
            return await HttpGatewayClient(client=c).review(**kw)

    async def judge(self, **kw):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                     base_url="http://gw") as c:
            return await HttpGatewayClient(client=c).judge(**kw)


@pytest.fixture
def github():
    tc = TestClient(mockgithub_app)
    tc.post("/__reset")
    http = httpx.Client(transport=tc._transport, base_url="http://mockgh")
    gh = GitHubClient(app_id="1", installation_id="1", signer=FakeSigner(),
                      _http=http)
    yield gh
    gh.close()


@pytest.fixture
def env(tmp_path, github):
    seed()                                          # global security + general
    return {"gateway": AsgiGateway(gateway_app), "github": github,
            "blobs": LocalBlobStore(root=tmp_path)}


def _sub(sha):
    return MRSubmission(mr_id=MR, repo_id=REPO, mr_url=f"https://gh/{MR}",
                        author="dev", commit_hash=sha)


def _fast_forward():
    """Skip the debounce delay so the review message is immediately claimable."""
    with tx() as cur:
        cur.execute("UPDATE outbox SET available_at = now() WHERE topic='review'")


def _status(sha):
    with tx() as cur:
        cur.execute("SELECT status FROM mr_reviews WHERE mr_id=%s AND commit_hash=%s",
                    (MR, sha))
        row = cur.fetchone()
    return row["status"] if row else None


def _review(env):
    return review_once("rev-1", gateway=env["gateway"], github=env["github"],
                       blobs=env["blobs"])


def _comment(env):
    return comment_once("com-1", github=env["github"], blobs=env["blobs"])


def test_submit_to_posted_review(env):
    assert register_mr(_sub("sha1"))["registered"] is True
    _fast_forward()

    _review(env)
    _comment(env)

    assert _status("sha1") == "completed"
    reviews = env["github"].list_reviews(REPO, NUMBER)
    assert len(reviews) == 1                                  # one atomic review
    assert reviews[0]["commit_id"] == "sha1"
    assert reviews[0]["body"].startswith("<!-- crs:mr=")      # idempotency marker
    with tx() as cur:
        cur.execute("SELECT count(*) c FROM findings WHERE mr_id=%s "
                    "AND is_consolidated", (MR,))
        assert cur.fetchone()["c"] >= 1                       # consolidated finding
        cur.execute("SELECT 1 FROM mr_summaries WHERE mr_id=%s", (MR,))
        assert cur.fetchone() is not None                     # sticky summary


def test_supersession_race_only_v2_reviewed_and_posted(env):
    register_mr(_sub("sha1"))
    register_mr(_sub("sha2"))            # synchronize: supersedes v1, enqueues v2
    assert _status("sha1") == "superseded"
    _fast_forward()

    # Reviewer drains both review messages: v1's claim no-ops (superseded), v2 runs.
    _review(env)                                              # claims v1 -> abandon
    _review(env)                                              # claims v2 -> review
    _comment(env)

    assert _status("sha1") == "superseded"
    assert _status("sha2") == "completed"
    reviews = env["github"].list_reviews(REPO, NUMBER)
    assert len(reviews) == 1 and reviews[0]["commit_id"] == "sha2"  # only v2 posted
    with tx() as cur:
        cur.execute("SELECT count(*) c FROM findings WHERE mr_id=%s "
                    "AND commit_hash='sha1'", (MR,))
        assert cur.fetchone()["c"] == 0                       # v1 produced nothing
