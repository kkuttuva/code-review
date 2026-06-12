"""One subagent = one skill run against shared context (design doc §3.4 step 3).

A subagent is skill content + shared context + a structured-output gateway call,
bounded by a hard timeout. Timeout or error becomes a coverage gap
(`completed=False`) rather than an exception, so one slow/failed agent never
aborts the fan-out and the judge (T9) still learns which agents actually ran.
"""
import asyncio
import logging

from crp import obs
from crp.gateway_client import GatewayClient
from crp.models import ReviewResult
from crp.services.reviewer.context import ReviewContext
from crp.services.reviewer.skills import Skill

log = logging.getLogger("crp.reviewer.subagent")


async def run_subagent(gateway: GatewayClient, skill: Skill, ctx: ReviewContext,
                       *, timeout: float) -> ReviewResult:
    try:
        return await asyncio.wait_for(
            gateway.review(skill_id=skill.skill_id, skill_content=skill.content,
                           context=ctx.to_payload(), timeout=timeout),
            timeout=timeout,
        )
    except asyncio.CancelledError:
        raise                                   # honor deadline/heartbeat cancel
    except Exception as e:                       # timeout or gateway failure
        obs.incr("subagent_coverage_gaps")
        log.warning("subagent skill=%s coverage gap: %s",
                    skill.skill_id, type(e).__name__)
        return ReviewResult(source_agent=skill.skill_id, findings=[],
                            completed=False)
