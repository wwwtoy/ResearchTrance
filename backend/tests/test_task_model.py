"""Task schema checks on SQLite and a dedicated PostgreSQL test database.

Set DEEPFIELD_TEST_POSTGRES_URL to a database with pgvector installed in
public and permission to create scratch schemas.
"""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import os
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, insert, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import joinedload, selectinload
from sqlalchemy.schema import CreateSchema, DropSchema

from db import database
from db.models import Report, Task, Thread, User


@asynccontextmanager
async def postgres_scratch_schema():
    raw_url = os.environ.get("DEEPFIELD_TEST_POSTGRES_URL")
    if not raw_url:
        pytest.skip("Set DEEPFIELD_TEST_POSTGRES_URL for PostgreSQL schema tests")
    url, connect_args = database._engine_url_and_args(database.normalise_db_url(raw_url))
    if url.drivername != "postgresql+asyncpg":
        pytest.fail("DEEPFIELD_TEST_POSTGRES_URL must use PostgreSQL with asyncpg")

    schema = f"task_test_{uuid4().hex}"
    admin_engine = create_async_engine(url, connect_args=connect_args)
    try:
        async with admin_engine.begin() as conn:
            await conn.execute(CreateSchema(schema))
        test_engine = create_async_engine(
            url,
            connect_args={**connect_args, "server_settings": {"search_path": f"{schema},public"}},
        )
        try:
            yield test_engine, schema
        finally:
            await test_engine.dispose()
            async with admin_engine.begin() as conn:
                await conn.execute(DropSchema(schema, cascade=True))
    finally:
        await admin_engine.dispose()


@pytest_asyncio.fixture(params=["sqlite", "postgres"])
async def task_engine(request):
    if request.param == "postgres":
        async with postgres_scratch_schema() as (engine, _):
            async with engine.begin() as conn:
                await conn.run_sync(database.Base.metadata.create_all)
            yield engine
        return

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.execute(text("PRAGMA foreign_keys = ON"))
            await conn.run_sync(database.Base.metadata.create_all)
        yield engine
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def task_session(task_engine):
    async with async_sessionmaker(task_engine, expire_on_commit=False)() as session:
        yield session


def running_fields():
    started = datetime.now(timezone.utc)
    return {
        "status": "running",
        "started_at": started,
        "lease_owner": "test-worker",
        "lease_token": uuid4(),
        "heartbeat_at": started,
        "lease_until": started + timedelta(seconds=60),
    }


def terminal_fields(status):
    started = datetime.now(timezone.utc)
    fields = {"status": status, "started_at": started, "completed_at": started}
    if status == "failed":
        fields.update(error_code="lease_expired", error_message="The worker lease expired.")
    return fields


async def test_task_defaults_and_optional_one_to_one(task_session):
    old = Report(query="Historical report")
    new = Report(query="Queued report", task=Task())
    task_session.add_all([old, new])
    await task_session.commit()
    old_id, new_id, task_id = old.id, new.id, new.task.id
    task_session.expunge_all()

    reports = (
        await task_session.scalars(select(Report).options(selectinload(Report.task)))
    ).all()
    by_id = {report.id: report for report in reports}
    task = await task_session.scalar(
        select(Task).where(Task.id == task_id).options(joinedload(Task.report))
    )
    assert by_id[old_id].task is None
    assert by_id[new_id].task is task
    assert task.report is by_id[new_id]
    assert task.status == "pending"
    assert task.created_at is not None


async def test_task_rejects_invalid_report_links(task_session):
    report = Report(query="One task only", task=Task())
    task_session.add(report)
    await task_session.flush()
    for report_id in (report.id, report.id + 1000, None):
        with pytest.raises(IntegrityError):
            async with task_session.begin_nested():
                await task_session.execute(insert(Task).values(report_id=report_id))


async def test_task_lifecycle_and_failure_constraints(task_session):
    running = running_fields()
    completed = terminal_fields("completed")
    completed["heartbeat_at"] = completed["started_at"]
    failed = terminal_fields("failed")
    invalid_cases = [
        ({"status": "unknown"}, None),
        ({"started_at": running["started_at"]}, "lifecycle"),
        ({"heartbeat_at": running["heartbeat_at"]}, "lifecycle"),
        ({"lease_token": running["lease_token"]}, "lifecycle"),
        ({**running, "lease_owner": None}, "lifecycle"),
        ({**running, "lease_token": None}, "lifecycle"),
        ({**running, "lease_until": None}, "lifecycle"),
        ({**running, "heartbeat_at": None}, "lifecycle"),
        ({**running, "completed_at": completed["completed_at"]}, "lifecycle"),
        ({**completed, "started_at": None}, "lifecycle"),
        ({**completed, "completed_at": None}, "lifecycle"),
        ({**completed, "lease_token": running["lease_token"]}, "lifecycle"),
        ({**completed, "error_code": "unexpected"}, "failure_details"),
        ({**failed, "error_code": None}, "failure_details"),
        ({**failed, "error_message": None}, "failure_details"),
    ]
    for fields, constraint in invalid_cases:
        report = Report(query="Invalid task")
        task_session.add(report)
        await task_session.flush()
        expected = f"ck_research_tasks_{constraint}" if constraint else None
        with pytest.raises(IntegrityError, match=expected):
            async with task_session.begin_nested():
                await task_session.execute(insert(Task).values(report_id=report.id, **fields))

    valid = [Report(query="Accepted task", task=Task(**fields)) for fields in (running, completed, failed)]
    task_session.add_all(valid)
    await task_session.commit()
    rows = {
        task.status: task
        for task in (await task_session.scalars(select(Task))).all()
    }
    assert set(rows) == {"running", "completed", "failed"}
    await task_session.refresh(rows["running"])
    assert rows["running"].lease_token == running["lease_token"]
    assert rows["completed"].heartbeat_at is not None
    assert rows["failed"].error_code == "lease_expired"


@pytest.mark.parametrize("parent", [Report, Thread, User])
async def test_database_cascade_also_deletes_active_tasks(task_session, parent):
    user = User(email="cascade@example.com", password_hash="unused")
    thread = Thread(title="Cascade test")
    user_thread_reports = [
        Report(query="Pending", task=Task(), thread=thread),
        Report(query="Running", task=Task(**running_fields()), thread=thread),
        Report(query="Completed", task=Task(**terminal_fields("completed")), thread=thread),
    ]
    task_session.add(user)
    await task_session.flush()
    thread.user_id = user.id
    task_session.add_all(user_thread_reports)
    await task_session.flush()
    assert await task_session.scalar(select(func.count()).select_from(Task)) == 3
    ids = {
        Report: [report.id for report in user_thread_reports],
        Thread: [thread.id],
        User: [user.id],
    }
    await task_session.execute(delete(parent).where(parent.id.in_(ids[parent])))
    await task_session.commit()

    assert await task_session.scalar(select(func.count()).select_from(Report)) == 0
    assert await task_session.scalar(select(func.count()).select_from(Task)) == 0


def read_task_indexes(connection, schema=None):
    return {
        index["name"]: index
        for index in inspect(connection).get_indexes(Task.__tablename__, schema=schema)
    }


def assert_partial_indexes(indexes, dialect):
    for status, column in (("pending", "created_at"), ("running", "lease_until")):
        index = indexes[f"ix_research_tasks_{status}"]
        assert index["column_names"] == [column, "id"]
        predicate = str(index["dialect_options"][f"{dialect}_where"])
        assert "status" in predicate and f"'{status}'" in predicate


async def test_task_partial_indexes(task_engine):
    async with task_engine.connect() as connection:
        assert_partial_indexes(await connection.run_sync(read_task_indexes), task_engine.dialect.name)


@pytest.mark.parametrize("legacy_schema", [False, True], ids=["empty", "existing"])
async def test_postgres_task_initialization_is_idempotent(legacy_schema, monkeypatch):
    async with postgres_scratch_schema() as (engine, schema):
        monkeypatch.setattr(database, "engine", engine)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        if legacy_schema:
            async with engine.begin() as conn:
                old_tables = [
                    table for table in database.Base.metadata.sorted_tables
                    if table is not Task.__table__
                ]
                await conn.run_sync(database.Base.metadata.create_all, tables=old_tables)
                assert not await conn.run_sync(
                    lambda connection: inspect(connection).has_table(Task.__tablename__, schema=schema)
                )
            async with sessions() as session:
                session.add_all([
                    Report(query="Legacy research", status="completed", context="Preserve this"),
                    Report(query="Pending legacy research", status="pending"),
                ])
                await session.commit()

        await database.init_db()
        async with sessions() as session:
            assert await session.scalar(select(func.count()).select_from(Task)) == 0
            reports = (await session.scalars(select(Report).order_by(Report.id))).all()
            if legacy_schema:
                assert [(r.query, r.status, r.context) for r in reports] == [
                    ("Legacy research", "completed", "Preserve this"),
                    ("Pending legacy research", "pending", None),
                ]
            else:
                assert reports == []
            report = Report(query="Retain task across startup", task=Task())
            session.add(report)
            await session.commit()
            task_id = report.task.id

        async with engine.begin() as conn:
            pending_index = next(
                index for index in Task.__table__.indexes if index.name == "ix_research_tasks_pending"
            )
            await conn.run_sync(pending_index.drop)
        await database.init_db()
        await database.init_db()

        async with engine.connect() as conn:
            assert_partial_indexes(await conn.run_sync(read_task_indexes, schema), "postgresql")
        async with sessions() as session:
            assert (await session.get(Task, task_id)).status == "pending"
            assert await session.scalar(select(func.count()).select_from(Task)) == 1
