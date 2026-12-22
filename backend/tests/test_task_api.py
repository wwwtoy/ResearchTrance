"""Stage B acceptance checks with no model or search service calls."""

import asyncio
from contextlib import asynccontextmanager
import os
import secrets
import socket
import sys

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event, func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from api import routes
from db.database import Base, get_session
from db.models import Report, Task, Thread, User
from main import app
from tests.test_task_model import postgres_scratch_schema, running_fields


async def sign_up(client):
    response = await client.post(
        "/auth/signup",
        json={
            "email": f"stage-b-{secrets.token_hex(8)}@example.com",
            "password": secrets.token_urlsafe(18),
        },
    )
    assert response.status_code == 201
    return {"Authorization": "Bearer " + response.json()["token"]}


@pytest_asyncio.fixture
async def postgres_api(monkeypatch):
    async with postgres_scratch_schema() as (engine, _):
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)

        async def get_test_session():
            async with sessions() as session:
                yield session

        calls = []

        async def fake_pipeline(*args):
            calls.append(args)

        monkeypatch.setattr(routes, "run_pipeline", fake_pipeline)
        monkeypatch.setitem(app.dependency_overrides, get_session, get_test_session)
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            headers = await sign_up(client)
            yield client, headers, engine, calls


@pytest.mark.parametrize("existing_thread", [False, True], ids=["new-thread", "existing-thread"])
async def test_b1_task_insert_failure_rolls_back_report_and_new_thread(postgres_api, existing_thread):
    client, headers, engine, calls = postgres_api
    payload = {"query": "Roll back every insert"}
    if existing_thread:
        created = await client.post("/threads", json={"title": "Existing"}, headers=headers)
        assert created.status_code == 201
        payload["thread_id"] = created.json()["id"]

    async with engine.begin() as connection:
        await connection.execute(text(
            "ALTER TABLE research_tasks ADD CONSTRAINT b1_reject_pending "
            "CHECK (status <> 'pending')"
        ))

    database_errors = []

    @event.listens_for(engine.sync_engine, "handle_error")
    def record_database_error(context):
        database_errors.append(str(context.original_exception))

    result = await client.post("/reports", json=payload, headers=headers)
    assert result.status_code == 500
    assert any("b1_reject_pending" in error for error in database_errors)
    assert calls == []
    async with engine.connect() as reader:
        assert await reader.scalar(select(func.count()).select_from(Task)) == 0
        assert await reader.scalar(select(func.count()).select_from(Report)) == 0
        thread_ids = (await reader.scalars(select(Thread.id))).all()
        assert thread_ids == ([payload["thread_id"]] if existing_thread else [])


async def test_b2_http_201_follows_commit_visible_on_a_separate_connection(postgres_api):
    client, headers, engine, calls = postgres_api
    # Keep this physical connection checked out while the API uses a different one.
    async with engine.connect() as reader:
        result = await client.post(
            "/reports",
            json={"query": "  Persist a task  ", "context": "previous answer", "year_min": 2020},
            headers=headers,
        )
        assert result.status_code == 201
        report = result.json()
        row = (await reader.execute(
            select(Report.status, Report.context, Report.year_min, Task.id, Task.status)
            .join(Task, Task.report_id == Report.id)
            .where(Report.id == report["id"])
        )).one()
        assert row[:3] == ("pending", "previous answer", 2020)
        assert row[3] > 0 and row[4] == "pending"
        assert await reader.scalar(select(Thread.id).where(Thread.id == report["thread_id"]))

    assert report["query"] == "Persist a task"
    assert report["status"] == "pending"
    loaded = await client.get(f"/reports/{report['id']}", headers=headers)
    assert loaded.status_code == 200
    assert loaded.json() == {
        "id": report["id"],
        "query": report["query"],
        "status": "pending",
        "mode": "deep",
        "source_scope": "web",
        "sections": [],
    }
    assert calls == []


START_API = """
import os
from pathlib import Path

import uvicorn
from sqlalchemy.ext.asyncio import create_async_engine

from db import database

database.engine = create_async_engine(
    database.engine.url,
    connect_args={
        **database._connect_args,
        "server_settings": {"search_path": os.environ['STAGE_B_DB_SEARCH_PATH']},
    },
)
database.AsyncSessionLocal.configure(bind=database.engine)

from api import routes
from main import app

async def record_unexpected_pipeline(*args, **kwargs):
    Path(os.environ['STAGE_B_PIPELINE_MARKER']).touch()

routes.run_pipeline = record_unexpected_pipeline
uvicorn.run(app, host='127.0.0.1', port=int(os.environ['STAGE_B_API_PORT']), access_log=False)
"""


@asynccontextmanager
async def api_process(env, log_path):
    with log_path.open("wb") as log:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", START_API,
            env=env, stdout=log, stderr=asyncio.subprocess.STDOUT,
        )
        try:
            yield process
        finally:
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=5)
                except TimeoutError:
                    process.kill()
                    await process.wait()


async def wait_until_healthy(client, process, log_path):
    for _ in range(200):
        if process.returncode is not None:
            pytest.fail(f"API exited before startup: {log_path.read_text(encoding='utf-8')}")
        try:
            result = await client.get("/health")
            if result.status_code == 200:
                assert result.json() == {"status": "ok"}
                return
        except httpx.TransportError:
            pass
        await asyncio.sleep(0.1)
    pytest.fail(f"API startup timed out: {log_path.read_text(encoding='utf-8')}")


async def test_b3_real_api_restart_preserves_task_backed_reports(tmp_path):
    async with postgres_scratch_schema() as (engine, schema):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        pipeline_marker = tmp_path / "pipeline-called"
        env = dict(
            os.environ,
            DATABASE_URL=engine.url.render_as_string(hide_password=False),
            DEEPFIELD_ENV="development",
            JWT_SECRET=secrets.token_urlsafe(32),
            STAGE_B_DB_SEARCH_PATH=f"{schema},public",
            STAGE_B_PIPELINE_MARKER=str(pipeline_marker),
            STAGE_B_API_PORT=str(port),
        )
        for key in ("ANTHROPIC_API_KEY", "TAVILY_API_KEY", "VOYAGE_API_KEY"):
            env.pop(key, None)
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", timeout=2, trust_env=False
        ) as client:
            before_log = tmp_path / "before.log"
            async with api_process(env, before_log) as before:
                await wait_until_healthy(client, before, before_log)
                headers = await sign_up(client)
                user_id = (await client.get("/auth/me", headers=headers)).json()["id"]
                created = await client.post("/reports", json={"query": "Keep me queued"}, headers=headers)
                assert created.status_code == 201
                pending_id = created.json()["id"]
                assert created.json()["status"] == "pending"
                sessions = async_sessionmaker(engine, expire_on_commit=False)
                async with sessions.begin() as session:
                    running = Report(
                        query="Already claimed", status="running", user_id=user_id,
                        task=Task(**running_fields())
                    )
                    legacy = {
                        status: Report(query=f"Legacy {status}", status=status, user_id=user_id)
                        for status in ("pending", "running", "completed", "failed")
                    }
                    session.add_all([running, *legacy.values()])
                    await session.flush()
                    expected = {
                        pending_id: "pending",
                        running.id: "running",
                        legacy["pending"].id: "failed",
                        legacy["running"].id: "failed",
                        legacy["completed"].id: "completed",
                        legacy["failed"].id: "failed",
                    }
                    task_rows = dict((await session.execute(select(Task.id, Task.status))).all())
                    assert sorted(task_rows.values()) == ["pending", "running"]
                before.kill()
                assert await asyncio.wait_for(before.wait(), timeout=5) != 0

            after_log = tmp_path / "after.log"
            async with api_process(env, after_log) as after:
                await wait_until_healthy(client, after, after_log)
                assert before.pid != after.pid
                for report_id, status in expected.items():
                    loaded = await client.get(f"/reports/{report_id}", headers=headers)
                    assert loaded.status_code == 200 and loaded.json()["status"] == status
                async with sessions() as session:
                    assert dict((await session.execute(select(Task.id, Task.status))).all()) == task_rows
                    assert dict((await session.execute(select(Report.id, Report.status))).all()) == expected
                assert not pipeline_marker.exists()
                print(
                    f"201 report={pending_id}; API {before.pid}->{after.pid}; "
                    "queued=pending/running; legacy pending/running->failed; "
                    "legacy terminal states unchanged; pipeline calls=0"
                )


@pytest.mark.parametrize("mode", ["basic", "deep", "chat"], ids=["basic", "byok-deep", "chat"])
async def test_b4_legacy_modes_still_schedule_pipeline_without_a_task(
    client, db_session, monkeypatch, mode
):
    calls = []

    async def fake_pipeline(*args):
        calls.append(args)

    monkeypatch.setattr(routes, "run_pipeline", fake_pipeline)
    headers = {}
    keys = None
    if mode == "deep":
        keys = {name: f"fake-{name}" for name in ("anthropic", "tavily", "voyage")}
        headers = {f"X-{name}-Key": value for name, value in keys.items()}
        # BYOK bypasses the usage cap as before.
        monkeypatch.setattr(routes, "FREE_DEEP_RUNS_PER_MONTH", 0)

    response = await client.post(
        "/reports",
        json={"query": "Legacy execution", "mode": mode, "context": "test context"},
        headers=headers,
    )
    assert response.status_code == 201
    report_id = response.json()["id"]
    assert calls == [
        (report_id, "Legacy execution", "test context", mode, "web", None, None, None, keys)
    ]
    assert await db_session.scalar(select(Task.id).where(Task.report_id == report_id)) is None


async def test_b5_no_application_delete_or_edit_entrypoint_for_an_active_report(postgres_api):
    client, headers, engine, _ = postgres_api
    me = await client.get("/auth/me", headers=headers)
    assert me.status_code == 200
    user_id = me.json()["id"]
    inputs = {
        "query": "Keep the original question",
        "context": "Keep the original context",
        "mode": "deep",
        "source_scope": "pubmed",
        "year_min": 2020,
        "include_domains": "example.com",
        "exclude_domains": "example.org",
    }
    created = await client.post("/reports", json=inputs, headers=headers)
    assert created.status_code == 201
    report_id = created.json()["id"]
    thread_id = created.json()["thread_id"]
    for path in (f"/reports/{report_id}", f"/threads/{thread_id}", f"/users/{user_id}", "/auth/me"):
        assert (await client.delete(path, headers=headers)).status_code in (404, 405)
    for method in ("PATCH", "PUT"):
        edited = await client.request(
            method, f"/reports/{report_id}", json={"query": "Do not apply"}, headers=headers
        )
        assert edited.status_code == 405

    async with async_sessionmaker(engine)() as session:
        report = await session.get(Report, report_id)
        assert {field: getattr(report, field) for field in inputs} == inputs
        assert report.status == "pending"
        assert await session.get(Thread, thread_id) is not None
        assert await session.get(User, user_id) is not None
        task = await session.scalar(select(Task).where(Task.report_id == report_id))
        assert task.status == "pending"
