"""Authenticated report recovery and durable log pagination."""

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from db.models import AgentLog, Comment, Report, Source, Thread
from tests.test_task_api import postgres_api, sign_up


async def test_progress_cursor_and_private_response_shape(postgres_api):
    client, headers, engine, calls = postgres_api
    report_id = (await client.post("/reports", json={"query": "Private question"}, headers=headers)).json()["id"]
    sessions = async_sessionmaker(engine)
    async with sessions.begin() as session:
        session.add_all([
            AgentLog(report_id=report_id, layer=layer, agent_name="fixture", message=f"event {layer}")
            for layer in range(3)
        ])
    path = f"/reports/{report_id}/progress"
    first = await client.get(f"{path}?limit=2", headers=headers)
    assert first.status_code == 200 and first.headers["cache-control"] == "no-store"
    result = first.json()
    assert set(result) == {
        "id", "query", "thread_id", "mode", "source_scope", "status", "queued",
        "logs", "next_cursor", "has_more",
    }
    assert result["queued"] and result["status"] == "pending" and result["has_more"]
    assert [log["message"] for log in result["logs"]] == ["event 0", "event 1"]
    assert set(result["logs"][0]) == {"id", "layer", "agent", "message", "timestamp"}
    last = (await client.get(f"{path}?after_id={result['next_cursor']}", headers=headers)).json()
    assert not last["has_more"] and [log["message"] for log in last["logs"]] == ["event 2"]
    empty = (await client.get(f"{path}?after_id={last['next_cursor']}", headers=headers)).json()
    assert empty["logs"] == [] and empty["next_cursor"] == last["next_cursor"]
    assert calls == []


async def test_owner_boundary_covers_report_subresources_and_indirect_reads(postgres_api):
    client, owner, engine, _ = postgres_api
    stranger = await sign_up(client)
    report = (await client.post("/reports", json={"query": "Private"}, headers=owner)).json()
    report_id = report["id"]
    async with async_sessionmaker(engine, expire_on_commit=False).begin() as session:
        source = Source(report_id=report_id, title="Private source", url="https://example.com/private")
        comment = Comment(report_id=report_id, body="Private comment")
        session.add_all([source, comment])
        await session.flush()
        source_id, comment_id = source.id, comment.id
    for suffix in ("", "/progress", "/sources", "/conflicts", "/gaps", "/citations", "/comments"):
        path = f"/reports/{report_id}{suffix}"
        assert (await client.get(path)).status_code == 401
        assert (await client.get(path, headers=stranger)).status_code == 404
        assert (await client.get(path, headers=owner)).status_code == 200
    assert (await client.get(f"/threads/{report['thread_id']}", headers=stranger)).status_code == 404
    assert (await client.post("/compare", headers=stranger, json={
        "source_a_id": source_id, "source_b_id": source_id,
    })).status_code == 404
    assert (await client.patch(
        f"/comments/{comment_id}", headers=stranger, json={"resolved": True}
    )).status_code == 404
    assert (await client.post(
        f"/reports/{report_id}/comments", headers=stranger, json={"body": "Denied"}
    )).status_code == 404


@pytest.mark.parametrize("owned_thread", [True, False])
async def test_legacy_reports_with_no_user_follow_thread_ownership(postgres_api, owned_thread):
    client, owner, engine, _ = postgres_api
    user_id = (await client.get("/auth/me", headers=owner)).json()["id"]
    async with async_sessionmaker(engine, expire_on_commit=False).begin() as session:
        thread = Thread(title="Legacy", user_id=user_id if owned_thread else None)
        report = Report(query="Legacy", thread=thread, user_id=None)
        session.add(report)
        await session.flush()
        report_id = report.id
    result = await client.get(f"/reports/{report_id}/progress", headers=owner)
    assert result.status_code == (200 if owned_thread else 404)
