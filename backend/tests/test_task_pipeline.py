"""Phase D exercises the real graph with no external services."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import json
import re
import sys
from uuid import uuid4

import pytest
from sqlalchemy import delete, select, text, update

from agents import (
    academic_sources, base, keys, layer0_recall, layer1_search, layer2_summariser,
    layer3_crossref, layer4_conflict, layer5_synthesis, layer6_graph,
)
from db.models import (
    AgentLog, CanonicalClaim, CanonicalSource, Claim, ClaimEvidence, ClaimLink,
    ClaimSnapshot, Conflict, Gap, Report, ReportSection, Source, Task,
)
from db.task_queue import PipelineResult, TaskQueue
from pipeline import basic, chat, graph
from pipeline.control import LeaseLost
from tests.test_task_worker import (
    child_environment, enqueue, expire, local_worker, queue_db, state, wait_for_status,
)


GRAPH_MODELS = (CanonicalSource, CanonicalClaim, ClaimEvidence, ClaimLink, ClaimSnapshot)


def stub_services(monkeypatch):
    for key in ("ANTHROPIC_API_KEY", "TAVILY_API_KEY", "VOYAGE_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    credential_checks = []
    external_probes = []

    async def probe():
        if external_probes:
            await external_probes[0]()

    class Search:
        def __init__(self, **kwargs):
            pass

        async def search(self, **kwargs):
            await probe()
            return {"results": [
                {"url": f"https://example.com/{title}", "title": title, "content": f"{title} data"}
                for title in ("Alpha", "Beta")
            ]}

    async def tavily():
        credential_checks.append((keys.anthropic_key(), keys.tavily_key()))
        return Search()

    async def academic(*args, **kwargs):
        await probe()
        return []

    async def extract(prompt, **kwargs):
        await probe()
        title = "Alpha" if "Source title: Alpha" in prompt else "Beta"
        return json.dumps({
            "core_argument": f"{title} summary", "authors": "Test Author",
            "year": 2024, "venue": "Fixture Journal", "claims": [{"claim": f"{title} claim"}],
        })

    async def cluster(prompt, **kwargs):
        await probe()
        return json.dumps({"clusters": [
            {"canonical": name, "member_ids": [int(cid)]}
            for cid, name in re.findall(r"\[(\d+)\] \(source \d+\) (\w+) claim", prompt)
        ]})

    async def conflict(prompt, **kwargs):
        await probe()
        a, b = [int(cid) for cid in re.findall(r"\[claims \[(\d+)\]\]", prompt)]
        return json.dumps({
            "contradictions": [{
                "topic": "Test disagreement",
                "claim_a_id": a, "claim_b_id": b, "description": "Alpha and Beta disagree.",
            }],
            "gaps": [{"description": "Unmeasured baseline."}],
            "open_questions": [{"description": "Does the effect persist?"}],
        })

    async def synthesis(prompt, **kwargs):
        await probe()
        return json.dumps({"executive_summary": "Offline synthesis.", "key_findings": []})

    def vector(axis):
        return [float(index == axis) for index in range(1024)]

    async def embedding(_):
        await probe()
        return vector(0)

    async def embeddings(texts):
        await probe()
        return [vector(int(title == "Beta")) for title in texts]

    async def chat_answer(*args, **kwargs):
        return "Offline chat."

    async def empty_embedding(_):
        return None

    monkeypatch.setattr(layer1_search, "_tavily_search", tavily)
    monkeypatch.setattr(layer1_search, "gather_academic", academic)
    monkeypatch.setattr(layer2_summariser, "claude_complete", extract)
    monkeypatch.setattr(layer3_crossref, "claude_complete", cluster)
    monkeypatch.setattr(layer4_conflict, "claude_complete", conflict)
    monkeypatch.setattr(layer5_synthesis, "claude_complete", synthesis)
    monkeypatch.setattr(layer0_recall, "has_embeddings", lambda: True)
    monkeypatch.setattr(layer0_recall, "embed_query", embedding)
    monkeypatch.setattr(layer6_graph, "has_embeddings", lambda: True)
    monkeypatch.setattr(layer6_graph, "embed_texts", embeddings)
    monkeypatch.setattr(basic, "has_embeddings", lambda: False)
    monkeypatch.setattr(basic, "AsyncTavilyClient", Search)
    monkeypatch.setattr(basic, "gather_academic", academic)
    monkeypatch.setattr(basic, "claude_complete", synthesis)
    monkeypatch.setattr(chat, "embed_query", empty_embedding)
    monkeypatch.setattr(chat, "claude_complete", chat_answer)
    return credential_checks, external_probes


@pytest.fixture
def offline(monkeypatch):
    return stub_services(monkeypatch)


async def rows(sessions, model):
    async with sessions() as session:
        return list((await session.scalars(select(model).order_by(model.id))).all())


async def test_real_worker_runs_all_nodes_and_persists_every_write(queue_db, offline, monkeypatch):
    _, _, sessions = queue_db
    report_id, task_id = await enqueue(sessions)
    probes = []
    result_seen = []

    async def no_lock_during_external_call():
        async with sessions.begin() as session:
            locked_id = await session.scalar(
                select(Task.id).where(Task.id == task_id).with_for_update(nowait=True)
            )
            assert locked_id == task_id
        probes.append(locked_id)

    offline[1].append(no_lock_during_external_call)
    monkeypatch.setattr(layer2_summariser, "_MAX_CONCURRENCY", 1)

    async def unexpected_broadcast(*_):
        pytest.fail("A queued execution used the in-process WebSocket manager")

    monkeypatch.setattr(base.manager, "broadcast", unexpected_broadcast)
    monkeypatch.setattr(base.manager, "mark_complete", unexpected_broadcast)

    async def execute(claim):
        result = await graph.execute_claim(TaskQueue(sessions, 60), claim)
        result_seen.append(result)
        assert (await state(sessions, task_id))[:2] == ("running", "running")
        return result

    from worker import WorkerSettings

    async with local_worker(sessions, execute, WorkerSettings(poll_seconds=0.05)):
        assert (await wait_for_status(sessions, task_id, "completed"))[:2] == (
            "completed", "completed",
        )
    assert result_seen == [PipelineResult("completed")]
    assert len(probes) >= 9

    sources = await rows(sessions, Source)
    assert {source.summary for source in sources} == {"Alpha summary", "Beta summary"}
    assert all(
        source.report_id == report_id and source.authors == "Test Author"
        and source.year == 2024 and source.venue == "Fixture Journal"
        for source in sources
    )
    claims = await rows(sessions, Claim)
    assert {claim.claim_text for claim in claims} == {"Alpha claim", "Beta claim"}
    assert all(claim.layer_origin == 3 and claim.confidence_score == 0.3 for claim in claims)
    assert len(await rows(sessions, Conflict)) == 1
    assert {item.kind for item in await rows(sessions, Gap)} == {"gap", "open_question"}
    sections = await rows(sessions, ReportSection)
    assert len(sections) == 6 and sections[0].content == "Offline synthesis."
    for model, count in zip(GRAPH_MODELS, (2, 2, 2, 1, 2)):
        assert len(await rows(sessions, model)) == count, model.__name__
    logs = await rows(sessions, AgentLog)
    assert {log.layer for log in logs} == set(range(7))
    assert all(log.report_id == report_id for log in logs)
    print(f"D1: real worker task={task_id}, completed/completed; {len(probes)} network probes held no Task lock")


async def test_actual_graph_failure_returns_result_and_worker_owns_terminal_state(queue_db, offline, monkeypatch):
    _, _, sessions = queue_db
    _, task_id = await enqueue(sessions)
    observed = []

    async def fail_search_client():
        raise RuntimeError("private provider detail")

    monkeypatch.setattr(layer1_search, "_tavily_search", fail_search_client)

    async def execute(claim):
        outcome = await graph.execute_claim(TaskQueue(sessions, 2), claim)
        observed.append(outcome)
        assert (await state(sessions, task_id))[:2] == ("running", "running")
        return outcome

    async with local_worker(sessions, execute):
        result = await wait_for_status(sessions, task_id, "failed")
        assert result == ("failed", "failed", "execution_error", "The pipeline failed.")
    assert observed == [PipelineResult("failed", "execution_error")]
    assert all("private" not in log.message for log in await rows(sessions, AgentLog))


async def task_context(sessions):
    _, task_id = await enqueue(sessions)
    queue = TaskQueue(sessions, 20)
    claim = await queue.claim("phase-d-test")
    assert claim.task_id == task_id
    return base.AgentContext(claim.report_id, queue=queue, claim=claim)


@pytest.mark.parametrize("reason", ["token", "expiry", "deleted", "stop_signal"])
async def test_log_rejects_invalid_leases(queue_db, reason):
    _, _, sessions = queue_db
    ctx = await task_context(sessions)
    assert (ctx.report_id, ctx.task_id, ctx.lease_owner, ctx.lease_token) == (
        ctx.claim.report_id, ctx.claim.task_id, ctx.claim.owner, ctx.claim.token,
    )
    await ctx.emit(1, "test", "Authorized")
    if reason == "token":
        ctx = replace(ctx, claim=replace(ctx.claim, token=uuid4()))
    elif reason == "expiry":
        await expire(sessions, ctx.task_id)
    elif reason == "stop_signal":
        ctx.claim.stop_requested.set()
    else:
        async with sessions.begin() as session:
            await session.execute(delete(Task).where(Task.id == ctx.task_id))

    with pytest.raises(LeaseLost):
        await ctx.emit(1, "test", "Unauthorized")
    assert [log.message for log in await rows(sessions, AgentLog)] == ["Authorized"]


async def test_protected_write_rolls_back_even_after_flush_on_expiry(queue_db):
    _, _, sessions = queue_db
    ctx = await task_context(sessions)
    await ctx.emit(1, "test", "Previously committed")
    async with sessions.begin() as session:
        await session.execute(update(Task).where(Task.id == ctx.task_id).values(
            lease_until=text("clock_timestamp() + interval '0.5 seconds'")
        ))
    with pytest.raises(LeaseLost):
        async with ctx.write_session() as session:
            session.add(AgentLog(report_id=ctx.report_id, agent_name="test", message="In flight"))
            await session.flush()
            assert await session.scalar(select(AgentLog.id).where(AgentLog.message == "In flight"))
            await session.execute(text("SELECT pg_sleep(0.55)"))
    assert [log.message for log in await rows(sessions, AgentLog)] == ["Previously committed"]


async def seeded_node_state(sessions, ctx):
    source_values = []
    claim_values = []
    claim_map = []
    async with sessions.begin() as session:
        for name in ("Alpha", "Beta"):
            source = Source(report_id=ctx.report_id, url=f"https://example.com/{name}", title=name)
            session.add(source)
            await session.flush()
            claim = Claim(report_id=ctx.report_id, source_id=source.id, claim_text=f"{name} claim")
            session.add(claim)
            await session.flush()
            source_values.append({"id": source.id, "title": name, "content": name})
            claim_values.append({"id": claim.id, "source_id": source.id, "claim_text": claim.claim_text})
            claim_map.append({
                "canonical": name, "source_ids": [source.id], "member_claim_ids": [claim.id],
                "support_count": 1, "confidence": 0.3,
            })
    return {
        "ctx": ctx, "query": "Test report", "sources": source_values, "claims": claim_values,
        "claim_map": claim_map, "conflicts": [{
            "claim_a_id": claim_values[0]["id"], "claim_b_id": claim_values[1]["id"],
            "description": "Disagreement",
        }],
    }


@pytest.mark.parametrize("node", [
    layer1_search, layer2_summariser, layer3_crossref,
    layer4_conflict, layer5_synthesis, layer6_graph,
], ids=["L1", "L2", "L3", "L4", "L5", "L6"])
async def test_every_node_write_batch_revalidates_lease(queue_db, offline, monkeypatch, node):
    _, _, sessions = queue_db
    ctx = await task_context(sessions)
    inputs = await seeded_node_state(sessions, ctx)
    guarded_write = base.AgentContext.write_session
    attempts = []

    async def no_log(*_):
        pass

    @asynccontextmanager
    async def expire_before_node_write(context):
        attempts.append(context.task_id)
        await expire(sessions, context.task_id)
        async with guarded_write(context) as session:
            yield session

    # Isolate node writes from log checks so a missing node guard cannot pass.
    monkeypatch.setattr(base.AgentContext, "emit", no_log)
    monkeypatch.setattr(base.AgentContext, "write_session", expire_before_node_write)
    with pytest.raises(LeaseLost):
        await node.run(inputs)
    assert attempts and set(attempts) == {ctx.task_id}
    assert len(await rows(sessions, Source)) == 2
    assert all(source.summary is None and source.authors is None for source in await rows(sessions, Source))
    assert len(await rows(sessions, Claim)) == 2
    assert all(claim.confidence_score == 0 and claim.layer_origin == 2 for claim in await rows(sessions, Claim))
    for model in (Conflict, Gap, ReportSection, *GRAPH_MODELS):
        assert await rows(sessions, model) == [], model.__name__


async def test_graph_stops_before_next_node_when_lease_expires(queue_db, offline, monkeypatch):
    _, _, sessions = queue_db
    ctx = await task_context(sessions)
    recall = layer0_recall.run
    visited = []

    async def recall_then_expire(inputs):
        result = await recall(inputs)
        visited.append("L0")
        await expire(sessions, ctx.task_id)
        return result

    async def unexpected_search(_):
        visited.append("L1")
        pytest.fail("Next research node started after lease expiry")

    monkeypatch.setattr(layer0_recall, "run", recall_then_expire)
    monkeypatch.setattr(layer1_search, "run", unexpected_search)
    monkeypatch.setattr(graph, "COMPILED_GRAPH", graph._build_graph())
    with pytest.raises(LeaseLost):
        await graph.execute_claim(ctx.queue, ctx.claim)
    assert visited == ["L0"]
    assert await rows(sessions, Source) == []


async def test_recall_does_not_swallow_lease_lost_from_embedding(queue_db, offline, monkeypatch):
    _, _, sessions = queue_db
    ctx = await task_context(sessions)

    async def lost(_):
        raise LeaseLost

    monkeypatch.setattr(layer0_recall, "embed_query", lost)
    with pytest.raises(LeaseLost):
        await layer0_recall.run({"ctx": ctx, "query": "test"})
    assert await rows(sessions, AgentLog) == []


@pytest.mark.parametrize("signal", ["lease_lost", "cancel_parent"])
async def test_layer2_cancels_and_awaits_children(queue_db, offline, monkeypatch, signal):
    _, _, sessions = queue_db
    ctx = await task_context(sessions)
    inputs = await seeded_node_state(sessions, ctx)
    inputs["sources"].append({"id": 1000, "title": "Queued", "content": ""})
    beta_started = asyncio.Event()
    beta_cleanup = asyncio.Event()
    allow_cleanup = asyncio.Event()
    called = []

    async def interrupted_llm(prompt, **kwargs):
        title = re.search(r"Source title: (\w+)", prompt)[1]
        called.append(title)
        if title == "Alpha":
            await beta_started.wait()
            if signal == "lease_lost":
                raise LeaseLost
            await asyncio.Event().wait()
        elif title == "Beta":
            beta_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                beta_cleanup.set()
                await allow_cleanup.wait()
        else:
            pytest.fail("A waiting source started after lease loss")

    monkeypatch.setattr(layer2_summariser, "_MAX_CONCURRENCY", 2)
    monkeypatch.setattr(layer2_summariser, "claude_complete", interrupted_llm)
    task = asyncio.create_task(layer2_summariser.run(inputs))
    try:
        await asyncio.wait_for(beta_started.wait(), 5)
        if signal == "cancel_parent":
            task.cancel()
        await asyncio.wait_for(beta_cleanup.wait(), 5)
        assert not task.done()
        if signal == "cancel_parent":
            task.cancel()
        allow_cleanup.set()
        expected = LeaseLost if signal == "lease_lost" else asyncio.CancelledError
        with pytest.raises(expected):
            await asyncio.wait_for(task, 5)
    finally:
        allow_cleanup.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert sorted(called) == ["Alpha", "Beta"]
    assert all(source.summary is None for source in await rows(sessions, Source))


async def test_academic_connector_cancel_is_propagated_and_siblings_drain(monkeypatch):
    started, exited = asyncio.Event(), asyncio.Event()

    async def cancelled(*_):
        await started.wait()
        raise asyncio.CancelledError

    async def sibling(*_):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            exited.set()

    monkeypatch.setattr(academic_sources, "_FETCHERS", {"arxiv": cancelled, "pubmed": sibling})
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(academic_sources.gather_academic("offline"), 5)
    assert exited.is_set()


async def test_concurrent_queue_and_legacy_graph_writers_keep_exact_counts(queue_db, offline, monkeypatch):
    _, _, sessions = queue_db
    first = await task_context(sessions)
    async with sessions.begin() as session:
        legacy = Report(query="Legacy graph", status="running")
        session.add(legacy)
        await session.flush()
        legacy_id = legacy.id
    monkeypatch.setattr(base, "AsyncSessionLocal", sessions)
    left = await seeded_node_state(sessions, first)
    right = await seeded_node_state(sessions, base.AgentContext(legacy_id))
    upsert = layer6_graph.upsert_canonical_claim

    async def yield_between_graph_updates(*args, **kwargs):
        result = await upsert(*args, **kwargs)
        await asyncio.sleep(0.05)
        return result

    monkeypatch.setattr(layer6_graph, "upsert_canonical_claim", yield_between_graph_updates)
    results = await asyncio.gather(layer6_graph.run(left), layer6_graph.run(right))
    assert all(result["graph_contributed"] == {"claims": 2, "disagreements": 1} for result in results)
    assert [source.times_cited for source in await rows(sessions, CanonicalSource)] == [2, 2]
    counters = [(claim.report_count, claim.support_count) for claim in await rows(sessions, CanonicalClaim)]
    assert counters == [(2, 1), (2, 1)]
    assert [link.observed_count for link in await rows(sessions, ClaimLink)] == [2]
    assert len(await rows(sessions, ClaimEvidence)) == 2
    assert sorted(snap.report_count for snap in await rows(sessions, ClaimSnapshot)) == [1, 1, 2, 2]
    print("D graph: queue + BYOK-compatible writer, citations=2/2, reports=2/2, disagreement=2")


@pytest.mark.parametrize("mode", ["basic", "deep", "chat"], ids=["basic", "byok-deep", "chat"])
async def test_legacy_pipeline_uses_real_mode_and_reports_completion(queue_db, offline, monkeypatch, mode):
    _, _, sessions = queue_db
    for module in (graph, base, basic, chat):
        monkeypatch.setattr(module, "AsyncSessionLocal", sessions)
    events = []

    async def mark_complete(report_id):
        reports = await rows(sessions, Report)
        assert reports[0].id == report_id and reports[0].status == "completed"
        events.append(report_id)

    monkeypatch.setattr(base.manager, "mark_complete", mark_complete)
    async with sessions.begin() as session:
        report = Report(query="Legacy read", mode=mode)
        session.add(report)
        await session.flush()
        report_id = report.id
    supplied_keys = {"anthropic": "fake-anthropic", "tavily": "fake-tavily"} if mode == "deep" else None
    await graph.run_legacy_pipeline(report_id, "Legacy read", mode=mode, keys=supplied_keys)
    assert events == [report_id]
    assert await rows(sessions, Task) == []
    assert await rows(sessions, ReportSection)
    assert await rows(sessions, AgentLog)
    if mode == "deep":
        assert offline[0] == [("fake-anthropic", "fake-tavily")]


REAL_WORKER_WITH_STUBS = """
import os
import sys
import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from tests.test_task_pipeline import stub_services
import worker

def isolated_engine(url, *, connect_args, **options):
    args = {**connect_args, "server_settings": {"search_path": os.environ["STAGE_B_DB_SEARCH_PATH"]}}
    return create_async_engine(url, connect_args=args, **options)

with pytest.MonkeyPatch.context() as patch:
    stub_services(patch)
    patch.setattr(worker, "create_async_engine", isolated_engine)
    patch.setenv("ANTHROPIC_API_KEY", "offline-stub")
    patch.setenv("TAVILY_API_KEY", "offline-stub")
    sys.argv = ["worker"]
    worker.main()
"""


async def test_independent_real_worker_cli_produces_research_sections(queue_db, tmp_path):
    engine, schema, sessions = queue_db
    _, task_id = await enqueue(sessions)
    env = child_environment(engine, schema)
    log_file = tmp_path / "stage-d-worker.log"
    with log_file.open("wb") as log:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", REAL_WORKER_WITH_STUBS,
            env=env, stdout=log, stderr=asyncio.subprocess.STDOUT,
        )
        try:
            result = await wait_for_status(sessions, task_id, "completed")
            assert result[:2] == ("completed", "completed")
        except TimeoutError:
            pytest.fail(f"Real worker timed out: {log_file.read_text(encoding='utf-8')}")
        finally:
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=5)
                except TimeoutError:
                    process.kill()
                    await process.wait()
    assert process.returncode == 0
    assert (await rows(sessions, ReportSection))[0].content == "Offline synthesis."
    assert len(await rows(sessions, ClaimLink)) == 1
    print(f"D CLI: real worker pid={process.pid}, completed/completed, SIGTERM exit=0")
