"""The 5-layer LangGraph chain — the heart of Deepfield.

Each layer is a node. Edges run them strictly in order, and because all nodes
read and write the same shared `PipelineState`, every layer's output is the next
layer's input:

    recall → search → summarise → crossref → conflict → graph → synthesis

    Layer 0 writes  state["prior_knowledge"]  ← consumed by Layer 5
    Layer 1 writes  state["sources"]          ← consumed by Layer 2
    Layer 2 writes  state["claims"]           ← consumed by Layer 3
    Layer 3 writes  state["claim_map"]        ← consumed by Layer 4, 5 & 6
    Layer 4 writes  state["conflicts"/"gaps"] ← consumed by Layer 5 & 6
    Layer 6 contributes claim_map + conflicts to the global disagreement graph
    Layer 5 writes  state["sections"]         ← the final report
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, List, Optional, TypedDict

from langgraph.graph import END, START, StateGraph
from sqlalchemy import select, update

from agents import (
    layer0_recall,
    layer1_search,
    layer2_summariser,
    layer3_crossref,
    layer4_conflict,
    layer5_synthesis,
    layer6_graph,
)
from agents.base import AgentContext
from api.websocket import manager
from db.database import AsyncSessionLocal
from db.models import Report
from db.task_queue import Claim, PipelineResult, TaskQueue
from pipeline.control import LeaseLost


logger = logging.getLogger(__name__)


class PipelineState(TypedDict, total=False):
    report_id: int
    query: str
    context: Optional[str]
    source_scope: str
    year_min: Optional[int]
    include_domains: Optional[str]
    exclude_domains: Optional[str]
    ctx: AgentContext
    prior_knowledge: dict
    sources: List[dict]
    claims: List[dict]
    claim_map: List[dict]
    conflicts: List[dict]
    gaps: List[dict]
    graph_contributed: dict
    sections: Any


def _build_graph():
    graph = StateGraph(PipelineState)

    graph.add_node("layer0_recall", _with_lease_check(layer0_recall.run))
    graph.add_node("layer1_search", _with_lease_check(layer1_search.run))
    graph.add_node("layer2_summarise", _with_lease_check(layer2_summariser.run))
    graph.add_node("layer3_crossref", _with_lease_check(layer3_crossref.run))
    graph.add_node("layer4_conflict", _with_lease_check(layer4_conflict.run))
    graph.add_node("layer6_graph", _with_lease_check(layer6_graph.run))
    graph.add_node("layer5_synthesis", _with_lease_check(layer5_synthesis.run))

    graph.add_edge(START, "layer0_recall")
    graph.add_edge("layer0_recall", "layer1_search")
    graph.add_edge("layer1_search", "layer2_summarise")
    graph.add_edge("layer2_summarise", "layer3_crossref")
    graph.add_edge("layer3_crossref", "layer4_conflict")
    graph.add_edge("layer4_conflict", "layer6_graph")
    graph.add_edge("layer6_graph", "layer5_synthesis")
    graph.add_edge("layer5_synthesis", END)

    return graph.compile()


def _with_lease_check(run):
    async def checked(state: PipelineState):
        await state["ctx"].check_lease()
        return await run(state)

    return checked


# Compiled once at import; reused across reports.
COMPILED_GRAPH = _build_graph()

# A run that hasn't finished in this many seconds is almost certainly wedged
# (a hung upstream call, a stalled layer). Fail it loudly rather than letting
# the report spin forever — the UI then shows a clean "didn't finish" state.
PIPELINE_TIMEOUT_SECONDS = 600


async def _set_legacy_status(report_id: int, status: str) -> bool:
    async with AsyncSessionLocal.begin() as session:
        updated_id = await session.scalar(
            update(Report)
            .where(Report.id == report_id, ~Report.task.has())
            .values(status=status)
            .returning(Report.id)
        )
        return updated_id is not None


async def run_pipeline(
    report_id: int,
    query: str,
    context: Optional[str] = None,
    mode: str = "deep",
    source_scope: str = "web",
    year_min: Optional[int] = None,
    include_domains: Optional[str] = None,
    exclude_domains: Optional[str] = None,
    keys: Optional[dict] = None,
    *,
    ctx: AgentContext | None = None,
) -> PipelineResult:
    """Execute research and return its outcome to the status owner."""
    ctx = ctx or AgentContext(report_id)
    if ctx.report_id != report_id or (ctx.claim is not None and (mode != "deep" or keys)):
        return PipelineResult("failed", "invalid_result")

    # Bind any bring-your-own-keys to this run's async context before any client
    # is constructed downstream. Falls back to server env keys when absent.
    if keys:
        from agents.keys import set_request_keys

        set_request_keys(
            anthropic=keys.get("anthropic"),
            tavily=keys.get("tavily"),
            voyage=keys.get("voyage"),
        )

    initial: PipelineState = {
        "report_id": report_id,
        "query": query,
        "context": context,
        "source_scope": source_scope,
        "year_min": year_min,
        "include_domains": include_domains,
        "exclude_domains": exclude_domains,
        "ctx": ctx,
    }

    try:
        async with asyncio.timeout(PIPELINE_TIMEOUT_SECONDS):
            await ctx.check_lease()
            if mode == "chat":
                from pipeline.chat import run_chat

                await ctx.emit(0, "orchestrator", "💬 Chat started")
                await run_chat(ctx, query, context or "")
            elif mode == "basic":
                from pipeline.basic import run_basic

                await ctx.emit(0, "orchestrator", "🚀 Basic research started")
                await run_basic(
                    ctx, query, context or "", source_scope,
                    year_min, include_domains, exclude_domains,
                )
            else:
                await ctx.emit(0, "orchestrator", "🚀 Deepfield pipeline started")
                await COMPILED_GRAPH.ainvoke(initial, config={"recursion_limit": 50})
        result = PipelineResult("completed")
    except LeaseLost:
        raise
    except TimeoutError:
        result = PipelineResult("failed", "timeout")
    except Exception as exc:  # noqa: BLE001
        logger.warning("Report %s pipeline failed (%s)", report_id, type(exc).__name__)
        result = PipelineResult("failed", "execution_error")

    try:
        await ctx.emit(0, "orchestrator", result.error_message or "🏁 Research complete")
    except LeaseLost:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("Report %s final log failed (%s)", report_id, type(exc).__name__)
    return result


async def run_legacy_pipeline(report_id: int, *args, **kwargs) -> None:
    """Own legacy Report status and its in-process completion notification."""
    if not await _set_legacy_status(report_id, "running"):
        return
    try:
        result = await run_pipeline(report_id, *args, **kwargs)
        await _set_legacy_status(report_id, result.status)
    finally:
        await manager.mark_complete(report_id)


async def execute_claim(queue: TaskQueue, claim: Claim) -> PipelineResult:
    """Load execution inputs and invoke the real graph without a held session."""
    await queue.check_claim(claim)
    async with queue.sessions() as session:
        inputs = (await session.execute(
            select(
                Report.query, Report.context, Report.mode, Report.source_scope,
                Report.year_min, Report.include_domains, Report.exclude_domains,
            ).where(Report.id == claim.report_id)
        )).mappings().one_or_none()
    if inputs is None:
        raise LeaseLost
    ctx = AgentContext(claim.report_id, queue=queue, claim=claim)
    return await run_pipeline(claim.report_id, **inputs, ctx=ctx)
