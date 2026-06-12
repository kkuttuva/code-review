import asyncio
import types

import pytest
from fastapi.testclient import TestClient

from crp.models import Finding
from crp.services.gateway import app as gw
from crp.services.gateway.provider import (AnthropicProvider, MockProvider,
                                          ProviderResult)

CTX = {"repo_id": "org/repo", "diff": "<diff>",
       "files": [{"path": "src/app.py", "language": "python", "lines": [2, 3]}]}


# ---- routing -----------------------------------------------------------
def test_route_picks_model_by_hint():
    assert gw.route("judge") == gw.settings.gateway_judge_model
    assert gw.route("subagent") == gw.settings.gateway_subagent_model
    assert gw.route("anything-else") == gw.settings.gateway_subagent_model


# ---- mock provider over HTTP -------------------------------------------
def test_review_endpoint_returns_reviewresult():
    client = TestClient(gw.app)
    resp = client.post("/v1/review", json={
        "skill_id": "security", "skill_content": "find secrets",
        "context": CTX, "model_hint": "subagent"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["source_agent"] == "security" and body["completed"] is True
    assert len(body["findings"]) == 1
    f = body["findings"][0]
    assert f["file_path"] == "src/app.py" and f["line_start"] == 2  # anchored


def test_healthz():
    assert TestClient(gw.app).get("/healthz").status_code == 204


_FINDING = {"category": "security", "severity": "major", "description": "d",
            "suggested_fix": None, "file_path": "src/app.py", "line_start": 2,
            "line_end": 2, "diff_side": "RIGHT", "issue_class": "secret",
            "snippet": "x", "confidence": 0.9}


def test_judge_endpoint_passthrough_and_coverage():
    client = TestClient(gw.app)
    resp = client.post("/v1/judge", json={
        "findings": [_FINDING], "coverage": {"security": True, "general": False},
        "repo_id": "org/repo"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["source_agent"] == "judge"
    assert len(body["findings"]) == 1
    assert body["completed"] is False              # a skill did not complete


@pytest.mark.asyncio
async def test_mock_provider_no_lines_is_empty():
    res = await MockProvider().review(
        skill_id="s", skill_content="", context={"repo_id": "r", "files": []},
        model="m", max_tokens=100, timeout=1.0)
    assert res.findings == [] and res.completed is True


# ---- anthropic provider with an injected fake client -------------------
def _fake_response(tool_input):
    block = types.SimpleNamespace(type="tool_use", name="report_review",
                                  input=tool_input)
    usage = types.SimpleNamespace(input_tokens=120, output_tokens=45)
    return types.SimpleNamespace(content=[block], usage=usage)


class _FakeMessages:
    def __init__(self, response):
        self.response = response
        self.kwargs = None

    async def create(self, **kwargs):
        self.kwargs = kwargs
        return self.response


class _FakeClient:
    """Mimics the bits of AsyncAnthropic the provider touches."""
    def __init__(self, response):
        self.messages = _FakeMessages(response)
        self.options = None

    def with_options(self, **kwargs):
        self.options = kwargs
        return self


@pytest.mark.asyncio
async def test_anthropic_provider_forces_tool_caches_and_parses():
    valid = {"category": "security", "severity": "major", "description": "d",
             "suggested_fix": None, "file_path": "src/app.py", "line_start": 2,
             "line_end": 2, "diff_side": "RIGHT", "issue_class": "secret",
             "snippet": "x", "confidence": 0.9}
    invalid = {**valid, "severity": "catastrophic"}  # fails Finding validation
    fake = _FakeClient(_fake_response({"findings": [valid, invalid],
                                       "completed": True}))
    provider = AnthropicProvider(client=fake)

    res = await provider.review(skill_id="security", skill_content="guideline",
                                context=CTX, model="claude-opus-4-8",
                                max_tokens=8000, timeout=90.0)

    kw = fake.messages.kwargs
    assert kw["tool_choice"] == {"type": "tool", "name": "report_review"}
    assert kw["tools"][0]["name"] == "report_review"
    assert all(b["cache_control"] == {"type": "ephemeral"} for b in kw["system"])
    assert fake.options == {"timeout": 90.0, "max_retries": 2}  # retry in deadline
    assert len(res.findings) == 1                                # invalid dropped
    assert isinstance(res.findings[0], Finding)
    assert res.tokens_in == 120 and res.tokens_out == 45


@pytest.mark.asyncio
async def test_anthropic_provider_judge_forces_consolidate_tool():
    valid = {"category": "security", "severity": "major", "description": "d",
             "suggested_fix": None, "file_path": "src/app.py", "line_start": 2,
             "line_end": 2, "diff_side": "RIGHT", "issue_class": "secret",
             "snippet": "x", "confidence": 0.9}
    invalid = {**valid, "severity": "nope"}
    block = types.SimpleNamespace(type="tool_use", name="consolidate_findings",
                                  input={"findings": [valid, invalid],
                                         "completed": True})
    resp = types.SimpleNamespace(
        content=[block], usage=types.SimpleNamespace(input_tokens=5,
                                                     output_tokens=2))
    fake = _FakeClient(resp)
    res = await AnthropicProvider(client=fake).judge(
        findings=[valid, invalid], coverage={"security": True},
        model="claude-opus-4-8", max_tokens=8000, timeout=30.0)

    kw = fake.messages.kwargs
    assert kw["tool_choice"] == {"type": "tool", "name": "consolidate_findings"}
    assert all(b["cache_control"] == {"type": "ephemeral"} for b in kw["system"])
    assert len(res.findings) == 1 and isinstance(res.findings[0], Finding)


@pytest.mark.asyncio
async def test_anthropic_provider_no_tool_call_is_coverage_gap():
    empty = types.SimpleNamespace(content=[], usage=None)
    res = await AnthropicProvider(client=_FakeClient(empty)).review(
        skill_id="s", skill_content="", context=CTX, model="m",
        max_tokens=10, timeout=1.0)
    assert res.findings == [] and res.completed is False


# ---- per-repo concurrency cap ------------------------------------------
@pytest.mark.asyncio
async def test_per_repo_semaphore_serializes_same_repo(monkeypatch):
    monkeypatch.setattr(gw.settings, "gateway_per_repo_concurrency", 1)
    gw._sems.clear()
    inflight = peak = 0

    class Blocking:
        async def review(self, **kw):
            nonlocal inflight, peak
            inflight += 1
            peak = max(peak, inflight)
            await asyncio.sleep(0.02)
            inflight -= 1
            return ProviderResult(findings=[], completed=True)

    monkeypatch.setattr(gw.app.state, "provider", Blocking())
    req = gw.ReviewRequest(skill_id="s", skill_content="", context=CTX)
    await asyncio.gather(*[gw.review(req) for _ in range(3)])
    assert peak == 1   # cap=1 means never more than one concurrent provider call
