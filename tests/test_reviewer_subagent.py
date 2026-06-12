import asyncio

import pytest

from crp.models import Finding, ReviewResult
from crp.services.reviewer.context import build_context
from crp.services.reviewer.skills import Skill
from crp.services.reviewer.subagent import run_subagent

DIFF = """diff --git a/a.py b/a.py
--- a/a.py
+++ b/a.py
@@ -1,1 +1,2 @@
 x = 1
+y = 2
"""
CTX = build_context(DIFF, "org/repo")
SKILL = Skill("security", 1, "look for secrets")


class FakeGateway:
    def __init__(self, *, result=None, delay=0.0, fail=False):
        self.result, self.delay, self.fail = result, delay, fail

    async def review(self, *, skill_id, skill_content, context,
                     model_hint="subagent", timeout):
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("provider exploded")
        return self.result or ReviewResult(source_agent=skill_id, findings=[],
                                            completed=True)


@pytest.mark.asyncio
async def test_happy_path_returns_findings():
    finding = Finding(category="security", severity="major", description="d",
                      file_path="a.py", line_start=2, line_end=2,
                      issue_class="secret", snippet="y = 2")
    gw = FakeGateway(result=ReviewResult(source_agent="security",
                                         findings=[finding], completed=True))
    res = await run_subagent(gw, SKILL, CTX, timeout=1.0)
    assert res.completed and len(res.findings) == 1


@pytest.mark.asyncio
async def test_timeout_is_coverage_gap_not_exception():
    gw = FakeGateway(delay=0.2)
    res = await run_subagent(gw, SKILL, CTX, timeout=0.02)
    assert res.completed is False and res.findings == []
    assert res.source_agent == "security"


@pytest.mark.asyncio
async def test_gateway_error_is_coverage_gap():
    res = await run_subagent(FakeGateway(fail=True), SKILL, CTX, timeout=1.0)
    assert res.completed is False and res.findings == []
