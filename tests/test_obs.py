import logging

import httpx
from fastapi.testclient import TestClient

from crp import obs
from crp.github import GitHubClient
from crp.github.auth import FakeSigner


def test_counters_increment_and_render():
    obs.reset()
    obs.incr("widgets")
    obs.incr("widgets", 2)
    obs.incr("gizmos", 0.5)
    assert obs.counters()["widgets"] == 3
    out = obs.render_prometheus()
    assert "crp_widgets 3\n" in out            # whole numbers render without .0
    assert "crp_gizmos 0.5\n" in out


def test_render_empty_is_comment():
    obs.reset()
    assert obs.render_prometheus().startswith("#")


def test_setup_logging_idempotent():
    obs.setup_logging()
    obs.setup_logging()
    assert logging.getLogger().handlers


def test_trace_injects_mr_and_short_sha_then_resets():
    rec = logging.LogRecord("crp.x", logging.INFO, __file__, 1, "hi", None, None)
    with obs.trace("org/repo#9", "deadbeefcafe"):
        obs._TRACE_FILTER.filter(rec)
        assert rec.mr == "org/repo#9" and rec.sha == "deadbeef"   # sha shortened
    after = logging.LogRecord("crp.x", logging.INFO, __file__, 1, "hi", None, None)
    obs._TRACE_FILTER.filter(after)
    assert after.mr == "-" and after.sha == "-"                   # reset on exit


def test_trace_nesting_restores_outer():
    rec = logging.LogRecord("crp.x", logging.INFO, __file__, 1, "hi", None, None)
    with obs.trace("outer#1", "aaaa"):
        with obs.trace("inner#2", "bbbb"):
            pass
        obs._TRACE_FILTER.filter(rec)
        assert rec.mr == "outer#1"                                # inner reset



def test_gateway_metrics_endpoint_exposes_counters():
    from crp.services.gateway.app import app
    obs.reset()
    obs.incr("gateway_review_calls")
    body = TestClient(app).get("/metrics").text
    assert "crp_gateway_review_calls 1" in body


def test_fetch_diff_logs_size_not_content(caplog):
    """Governance §7: diff content never reaches the logs — only its size."""
    sentinel = "TOPSECRET_DIFF_LINE_xyz"
    diff = f"diff --git a/x b/x\n@@ -1 +1 @@\n+{sentinel}\n"

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/access_tokens"):
            return httpx.Response(201, json={"token": "t",
                                             "expires_at": "2999-01-01T00:00:00Z"})
        return httpx.Response(200, text=diff)

    http = httpx.Client(transport=httpx.MockTransport(handler),
                        base_url="http://gh")
    gh = GitHubClient(app_id="1", installation_id="1", signer=FakeSigner(),
                      _http=http)
    with caplog.at_level(logging.INFO, logger="crp.github"):
        assert gh.fetch_diff("o/r", 1) == diff      # the client returns the diff
    assert sentinel not in caplog.text              # but never logs its content
    assert "bytes=" in caplog.text                  # logs the size instead
