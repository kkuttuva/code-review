"""GitHub client unit tests — no Postgres, no network (httpx MockTransport +
in-process mock-server roundtrip via fastapi TestClient). No `integration` mark.
"""
import httpx
import pytest
from fastapi.testclient import TestClient

from crp.github import GitHubClient, ReviewComment
from crp.github.auth import FakeSigner
from crp.services.mockgithub.app import app as mock_app


# ---------------------------------------------------------------------------
# Token caching / refresh, driven by a scripted httpx transport (no server).
# ---------------------------------------------------------------------------
def _client_with_transport(handler) -> GitHubClient:
    transport = httpx.MockTransport(handler)
    http = httpx.Client(transport=transport, base_url="http://gh.test")
    return GitHubClient(app_id="42", installation_id="99",
                        signer=FakeSigner(), _http=http)


def test_token_minted_and_cached():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        # App JWT must be presented as a Bearer token.
        assert request.headers["Authorization"].startswith("Bearer ")
        return httpx.Response(201, json={"token": "ghs_x",
                                         "expires_at": "2999-01-01T00:00:00Z"})

    gh = _client_with_transport(handler)
    assert gh.installation_token() == "ghs_x"
    assert gh.installation_token() == "ghs_x"
    assert calls["n"] == 1  # second call served from cache


def test_token_refreshes_near_expiry():
    tokens = iter(["tok_a", "tok_b"])

    def handler(request: httpx.Request) -> httpx.Response:
        # expires_at is ignored here; we drive expiry via the `now` arg.
        return httpx.Response(201, json={"token": next(tokens),
                                         "expires_at": "2999-01-01T00:00:00Z"})

    gh = _client_with_transport(handler)
    # First mint at t=0 with a token good for far future -> cached.
    assert gh.installation_token(now=0.0) == "tok_a"
    # Same instant -> cache hit.
    assert gh.installation_token(now=0.0) == "tok_a"
    # Force expiry by overriding the cached expires_at, then refresh.
    gh._token.expires_at = 100.0
    assert gh.installation_token(now=99.0) == "tok_b"  # within refresh skew


def test_app_jwt_uses_signer():
    jwt = FakeSigner().app_jwt("12345")
    # Three dot-separated parts; unsigned dev token has an empty signature.
    head, payload, sig = jwt.split(".")
    assert head and payload and sig == ""


# ---------------------------------------------------------------------------
# In-process roundtrip against the dev mock server (no real network).
# ---------------------------------------------------------------------------
@pytest.fixture
def mock_gh() -> GitHubClient:
    test_client = TestClient(mock_app)
    test_client.post("/__reset")
    # Route the GitHubClient's httpx calls into the in-process app.
    http = httpx.Client(transport=test_client._transport,
                        base_url="http://mockgithub")
    gh = GitHubClient(app_id="1", installation_id="55",
                      signer=FakeSigner(), _http=http)
    yield gh
    gh.close()


def test_fetch_diff_returns_unified_diff(mock_gh):
    diff = mock_gh.fetch_diff("octo/repo", 7)
    assert diff.startswith("diff --git")
    assert "@@" in diff


def test_post_review_embeds_marker_and_lists(mock_gh):
    out = mock_gh.post_review(
        "octo/repo", 7, commit_id="deadbeef",
        body="## Summary\nlooks ok",
        comments=[ReviewComment(path="app/main.py", line=4, body="nit")],
        mr_id="octo/repo#7", sha="deadbeef", attempt=1,
    )
    assert out["id"] >= 1
    reviews = mock_gh.list_reviews("octo/repo", 7)
    assert len(reviews) == 1
    assert reviews[0]["body"].startswith("<!-- crs:mr=octo/repo#7")
    assert reviews[0]["comments_count"] == 1


def test_marker_scan_recovers_landed_review(mock_gh):
    # Simulate: post landed, but the client "lost" the response (ambiguous
    # failure). On retry we recover the review id by marker scan.
    posted = mock_gh.post_review("octo/repo", 7, commit_id="c0",
                                 body="body", mr_id="octo/repo#7", sha="c0",
                                 attempt=1)
    recovered = mock_gh.find_review_by_marker("octo/repo", 7,
                                              "octo/repo#7", "c0")
    assert recovered is not None and recovered["id"] == posted["id"]
    # Different sha is not recovered.
    assert mock_gh.find_review_by_marker("octo/repo", 7,
                                         "octo/repo#7", "other") is None


def test_issue_comment_create_and_edit_in_place(mock_gh):
    created = mock_gh.create_issue_comment("octo/repo", 7, "summary v1")
    cid = created["id"]
    assert created["body"] == "summary v1"
    edited = mock_gh.update_issue_comment("octo/repo", cid, "summary v2")
    assert edited["id"] == cid and edited["body"] == "summary v2"  # same comment
