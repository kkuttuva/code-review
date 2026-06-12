"""LLM Gateway service (design doc §3.5).

The only component holding provider API keys (§7). Subagents (T6) and the judge
(T9) POST here instead of calling a provider directly. Responsibilities present
in Drop 1: model routing per task type, per-repo concurrency caps (tenant
isolation), retry-inside-deadline (in the provider), prompt caching (in the
provider). Batching / token-budget / A/B routing are deferred (low value at
Drop-1 volume).
"""
import asyncio
import logging

from fastapi import FastAPI, Response
from pydantic import BaseModel

from crp import obs
from crp.config import settings
from crp.models import ReviewResult
from crp.services.gateway.provider import build_provider

log = logging.getLogger("crp.gateway")
obs.setup_logging()
app = FastAPI(title="CRP LLM Gateway")
app.state.provider = build_provider()

# One semaphore per repo: a single repo's refactor storm cannot starve other
# tenants' calls (§3.5 — doubles as an isolation control).
_sems: dict[str, asyncio.Semaphore] = {}


def _sem(repo_id: str) -> asyncio.Semaphore:
    sem = _sems.get(repo_id)
    if sem is None:
        sem = asyncio.Semaphore(settings.gateway_per_repo_concurrency)
        _sems[repo_id] = sem
    return sem


def route(model_hint: str) -> str:
    """Model routing per task type (§3.5): judge vs subagent."""
    return (settings.gateway_judge_model if model_hint == "judge"
            else settings.gateway_subagent_model)


class ReviewRequest(BaseModel):
    skill_id: str
    skill_content: str
    context: dict
    model_hint: str = "subagent"


class JudgeRequest(BaseModel):
    findings: list[dict]
    coverage: dict = {}
    repo_id: str = "_"
    model_hint: str = "judge"
    mr_id: str = "-"
    commit_hash: str = "-"


@app.post("/v1/review")
async def review(req: ReviewRequest) -> ReviewResult:
    obs.incr("gateway_review_calls")
    repo = req.context.get("repo_id", "_")
    with obs.trace(req.context.get("mr_id"), req.context.get("commit_hash")):
        async with _sem(repo):
            result = await app.state.provider.review(
                skill_id=req.skill_id, skill_content=req.skill_content,
                context=req.context, model=route(req.model_hint),
                max_tokens=settings.gateway_max_tokens,
                timeout=float(settings.gateway_provider_timeout))
        log.info("review skill=%s repo=%s findings=%d tokens_in=%d",
                 req.skill_id, repo, len(result.findings), result.tokens_in)
        return ReviewResult(source_agent=req.skill_id, findings=result.findings,
                            completed=result.completed,
                            tokens_in=result.tokens_in,
                            tokens_out=result.tokens_out)


@app.post("/v1/judge")
async def judge(req: JudgeRequest) -> ReviewResult:
    obs.incr("gateway_judge_calls")
    with obs.trace(req.mr_id, req.commit_hash):
        async with _sem(req.repo_id):
            result = await app.state.provider.judge(
                findings=req.findings, coverage=req.coverage,
                model=route(req.model_hint),
                max_tokens=settings.gateway_max_tokens,
                timeout=float(settings.gateway_provider_timeout))
        log.info("judge repo=%s in=%d out=%d", req.repo_id, len(req.findings),
                 len(result.findings))
        return ReviewResult(source_agent="judge", findings=result.findings,
                            completed=result.completed,
                            tokens_in=result.tokens_in,
                            tokens_out=result.tokens_out)


@app.get("/metrics")
def metrics():
    return Response(obs.render_prometheus(), media_type="text/plain")


@app.get("/healthz")
def healthz():
    return Response(status_code=204)
