"""Reviewer/judge client to the LLM Gateway (design doc §3.5).

The gateway is the ONLY component holding provider API keys (governance §7);
workers never call a provider directly. This module defines the *client side* of
that contract — the T7 gateway server implements a matching `POST /v1/review`.
Async so a worker can fan subagents out as parallel in-process tasks.

Wire contract (request JSON):
    {"skill_id", "skill_content", "context": <ReviewContext.to_payload()>,
     "model_hint": "subagent" | "judge"}
Response JSON conforms to crp.models.ReviewResult.
"""
from typing import Protocol

import httpx

from crp.config import settings
from crp.models import ReviewResult


class GatewayClient(Protocol):
    async def review(self, *, skill_id: str, skill_content: str,
                     context: dict, model_hint: str = "subagent",
                     timeout: float) -> ReviewResult: ...

    async def judge(self, *, findings: list[dict], coverage: dict, repo_id: str,
                    model_hint: str = "judge", mr_id: str = "-",
                    commit_hash: str = "-", timeout: float) -> ReviewResult: ...


class HttpGatewayClient:
    """Talks HTTP to the gateway. Pass an httpx.AsyncClient to reuse a pool;
    otherwise a short-lived client is created per call."""

    def __init__(self, base_url: str | None = None,
                 client: httpx.AsyncClient | None = None):
        self.base_url = (base_url or settings.gateway_url).rstrip("/")
        self._client = client

    async def review(self, *, skill_id: str, skill_content: str, context: dict,
                     model_hint: str = "subagent",
                     timeout: float) -> ReviewResult:
        payload = {"skill_id": skill_id, "skill_content": skill_content,
                   "context": context, "model_hint": model_hint}
        return await self._post("/v1/review", payload, timeout)

    async def judge(self, *, findings: list[dict], coverage: dict, repo_id: str,
                    model_hint: str = "judge", mr_id: str = "-",
                    commit_hash: str = "-", timeout: float) -> ReviewResult:
        payload = {"findings": findings, "coverage": coverage,
                   "repo_id": repo_id, "model_hint": model_hint,
                   "mr_id": mr_id, "commit_hash": commit_hash}
        return await self._post("/v1/judge", payload, timeout)

    async def _post(self, path: str, payload: dict,
                    timeout: float) -> ReviewResult:
        client = self._client or httpx.AsyncClient(base_url=self.base_url)
        owns = self._client is None
        try:
            resp = await client.post(path, json=payload, timeout=timeout)
            resp.raise_for_status()
            return ReviewResult.model_validate(resp.json())
        finally:
            if owns:
                await client.aclose()
