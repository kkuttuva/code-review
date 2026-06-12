"""Provider interface + implementations (design doc §3.5, §7).

The gateway is the ONLY holder of provider API keys. AnthropicProvider reads the
key from the environment via the SDK, in-process — the key never enters shared
config. MockProvider needs no key and powers the dev pipeline. `anthropic` is
lazy-imported so the unit suite and the mock default run without the SDK.
"""
import logging
from dataclasses import dataclass, field
from typing import Protocol

from crp.config import settings
from crp.models import Finding
from crp.services.gateway.schema import (BASE_SYSTEM, CONSOLIDATE_TOOL,
                                         JUDGE_SYSTEM, REPORT_REVIEW_TOOL,
                                         render_context, render_judge_context)

log = logging.getLogger("crp.gateway")


@dataclass
class ProviderResult:
    findings: list[Finding] = field(default_factory=list)
    completed: bool = True
    tokens_in: int = 0
    tokens_out: int = 0


class Provider(Protocol):
    async def review(self, *, skill_id: str, skill_content: str, context: dict,
                     model: str, max_tokens: int,
                     timeout: float) -> ProviderResult: ...

    async def judge(self, *, findings: list[dict], coverage: dict, model: str,
                    max_tokens: int, timeout: float) -> ProviderResult: ...


class MockProvider:
    """Dev default — no API key. Deterministic: one minor finding anchored to the
    first changed RIGHT-side line, so the pipeline produces a postable result."""

    async def review(self, *, skill_id, skill_content, context, model,
                     max_tokens, timeout) -> ProviderResult:
        for f in context.get("files", []):
            lines = f.get("lines") or []
            if lines:
                line = lines[0]
                return ProviderResult(findings=[Finding(
                    category="style", severity="minor",
                    description=f"[mock:{skill_id}] placeholder finding",
                    file_path=f["path"], line_start=line, line_end=line,
                    diff_side="RIGHT", issue_class="mock_placeholder",
                    snippet=f"line {line}", confidence=0.3)])
        return ProviderResult(findings=[], completed=True)

    async def judge(self, *, findings, coverage, model, max_tokens,
                    timeout) -> ProviderResult:
        # Pass-through consolidation: keep the (already deduped) findings.
        return ProviderResult(
            findings=_parse_findings(findings, "judge"),
            completed=all(coverage.values()) if coverage else True)


class AnthropicProvider:
    """Real provider. Structured output via a forced report_review tool call.
    Pass `client` to inject a fake (tests); otherwise the Anthropic SDK is
    lazy-imported and reads ANTHROPIC_API_KEY from the environment."""

    def __init__(self, client=None):
        if client is None:
            from anthropic import AsyncAnthropic
            client = AsyncAnthropic()
        self._client = client

    async def review(self, *, skill_id, skill_content, context, model,
                     max_tokens, timeout) -> ProviderResult:
        system = [
            {"type": "text", "text": BASE_SYSTEM,
             "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": skill_content,
             "cache_control": {"type": "ephemeral"}},
        ]
        # Retries (429/5xx, SDK backoff) fit inside the per-call deadline.
        client = self._client.with_options(timeout=timeout, max_retries=2)
        resp = await client.messages.create(
            model=model,
            max_tokens=max_tokens,
            system=system,
            tools=[REPORT_REVIEW_TOOL],
            tool_choice={"type": "tool", "name": "report_review"},
            messages=[{"role": "user", "content": render_context(context)}],
        )
        data = _tool_input(resp, "report_review")
        findings = _parse_findings(data.get("findings", []), skill_id)
        usage = getattr(resp, "usage", None)
        return ProviderResult(
            findings=findings,
            completed=bool(data.get("completed", True)),
            tokens_in=getattr(usage, "input_tokens", 0) or 0,
            tokens_out=getattr(usage, "output_tokens", 0) or 0,
        )

    async def judge(self, *, findings, coverage, model, max_tokens,
                    timeout) -> ProviderResult:
        system = [{"type": "text", "text": JUDGE_SYSTEM,
                   "cache_control": {"type": "ephemeral"}}]
        client = self._client.with_options(timeout=timeout, max_retries=2)
        resp = await client.messages.create(
            model=model,
            max_tokens=max_tokens,
            system=system,
            tools=[CONSOLIDATE_TOOL],
            tool_choice={"type": "tool", "name": "consolidate_findings"},
            messages=[{"role": "user",
                       "content": render_judge_context(findings, coverage)}],
        )
        data = _tool_input(resp, "consolidate_findings")
        usage = getattr(resp, "usage", None)
        return ProviderResult(
            findings=_parse_findings(data.get("findings", []), "judge"),
            completed=bool(data.get("completed", True)),
            tokens_in=getattr(usage, "input_tokens", 0) or 0,
            tokens_out=getattr(usage, "output_tokens", 0) or 0,
        )


def _tool_input(resp, name: str) -> dict:
    for block in getattr(resp, "content", []):
        if getattr(block, "type", None) == "tool_use" and block.name == name:
            return block.input or {}
    return {"findings": [], "completed": False}    # no tool call => coverage gap


def _parse_findings(items: list, skill_id: str) -> list[Finding]:
    out: list[Finding] = []
    for item in items:
        try:
            out.append(Finding.model_validate(item))
        except Exception:
            log.warning("subagent=%s dropped malformed finding", skill_id)
    return out


def build_provider() -> Provider:
    if settings.gateway_provider == "anthropic":
        return AnthropicProvider()
    return MockProvider()
