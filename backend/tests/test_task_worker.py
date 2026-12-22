"""Phase C acceptance on PostgreSQL with offline fake executors."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import os
import socket
import sys
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker

from db.database import Base, get_session
from db.models import Report, Task, User
from api.auth import create_token
from db.task_queue import PipelineResult, QueueInvariantError, TaskQueue
from main import app
from tests.test_task_api import api_process, sign_up, wait_until_healthy
from tests.test_task_model import postgres_scratch_schema
from worker import Worker, WorkerSettings


SETTINGS = WorkerSettings(
    poll_seconds=0.05, sweep_seconds=0.05, lease_seconds=2, heartbeat_seconds=0.2,
    shutdown_grace_seconds=0.5,
)


@pytest_asyncio.fixture
async def queue_db():
    async with postgres_scratch_schema() as (engine, schema):
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield engine, schema, async_sessionmaker(engine, expire_on_commit=False)


async def enqueue(sessions):
    async with sessions.begin() as session:
        report = Report(query="Stage C offline task", task=Task())
        session.add(report)
        await session.flush()
        return report.id, report.task.id


async def state(sessions, task_id):
    async with sessions() as session:
        return (await session.execute(
            select(Report.status, Task.status, Task.error_code, Task.error_message)
            .join(Task, Task.report_id == Report.id)
            .where(Task.id == task_id)
        )).one_or_none()


async def expire(sessions, task_id):
    async with sessions.begin() as session:
        await session.execute(
            update(Task).where(Task.id == task_id)
            .values(lease_until=text("clock_timestamp() - interval '1 second'"))
        )


async def wait_for(check):
    async with asyncio.timeout(20):
        while not (result := await check()):
            await asyncio.sleep(0.04)
        return result


async def wait_for_status(sessions, task_id, status):
    async def check():
        row = await state(sessions, task_id)
        return row if row and row.status == status else None

    return await wait_for(check)


async def wait_for_file(path):
    async def check():
        return path.exists()

    await wait_for(check)


@asynccontextmanager
async def local_worker(sessions, execute, settings=SETTINGS):
    stop = asyncio.Event()
    worker = Worker(TaskQueue(sessions, settings.lease_seconds), execute, settings)
    execution = asyncio.create_task(worker.run(stop))
    try:
        yield stop, execution
    finally:
        stop.set()
        await asyncio.wait_for(execution, timeout=6)


CHILD_WORKER = """
import asyncio
import os
from pathlib import Path

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from db.database import _engine_url_and_args
from db.task_queue import PipelineResult, TaskQueue
from worker import Worker, WorkerSettings, install_shutdown_handlers

root = Path(os.environ["STAGE_C_FILES"])
name = os.environ["STAGE_C_WORKER"]

class PausedBeforeExecution(Worker):
    async def _drain_on_shutdown(self, claim, deadline, stop):
        (root / f"claimed-{name}").touch()
        await asyncio.Event().wait()

async def execute(claim):
    with (root / "calls").open("a") as log:
        log.write(f"{claim.task_id}:{name}\\n")
    (root / f"entered-{name}").touch()
    if os.getenv("STAGE_C_PAUSE") == "1":
        await asyncio.Event().wait()
    return PipelineResult("completed")

async def main():
    url, args = _engine_url_and_args(os.environ["DATABASE_URL"])
    args["server_settings"] = {"search_path": os.environ["STAGE_B_DB_SEARCH_PATH"]}
    engine = create_async_engine(url, connect_args=args)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    settings = WorkerSettings.from_env()
    stop = asyncio.Event()
    install_shutdown_handlers(stop)
    try:
        (root / f"ready-{name}").touch()
        while not (root / "start").exists() and not stop.is_set():
            await asyncio.sleep(0.03)
        worker_type = PausedBeforeExecution if os.getenv("STAGE_C_PAUSE") == "before" else Worker
        await worker_type(TaskQueue(sessions, settings.lease_seconds), execute, settings).run(stop)
    finally:
        await engine.dispose()

asyncio.run(main())
"""


def child_environment(engine, schema):
    env = dict(
        os.environ,
        DATABASE_URL=engine.url.render_as_string(hide_password=False),
        STAGE_B_DB_SEARCH_PATH=f"{schema},public",
        DEEPFIELD_ENV="development",
        JWT_SECRET=uuid4().hex,
    )
    for key in ("ANTHROPIC_API_KEY", "TAVILY_API_KEY", "VOYAGE_API_KEY"):
        env.pop(key, None)
    return env


@asynccontextmanager
async def child_worker(engine, schema, root, name, *, pause=False, pause_before=False):
    env = child_environment(engine, schema)
    env.update(
        {f"TASK_{key.upper()}": str(value) for key, value in vars(SETTINGS).items()},
        STAGE_C_FILES=str(root),
        STAGE_C_WORKER=name,
        STAGE_C_PAUSE="before" if pause_before else str(int(pause)),
    )
    log_path = root / f"worker-{name}.log"
    with log_path.open("wb") as log:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", CHILD_WORKER, env=env, stdout=log, stderr=asyncio.subprocess.STDOUT
        )
        try:
            yield proc
        finally:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                except TimeoutError:
                    proc.kill()
                    await asyncio.wait_for(proc.wait(), timeout=5)
                    pytest.fail(f"Worker did not shut down: {log_path.read_text(encoding='utf-8')}")


async def test_t2_accepted_report_completes_after_real_api_restart(queue_db, tmp_path):
    engine, schema, sessions = queue_db
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    env = child_environment(engine, schema)
    env.update(STAGE_B_API_PORT=str(port), STAGE_B_PIPELINE_MARKER=str(tmp_path / "api-background"))
    async with httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{port}", timeout=2, trust_env=False
    ) as client:
        before_log = tmp_path / "api-before.log"
        async with api_process(env, before_log) as before:
            await wait_until_healthy(client, before, before_log)
            headers = await sign_up(client)
            created = await client.post("/reports", json={"query": "Survive restart"}, headers=headers)
            assert created.status_code == 201
            report_id = created.json()["id"]
            async with sessions() as session:
                task_id = await session.scalar(select(Task.id).where(Task.report_id == report_id))
            assert (await state(sessions, task_id))[:2] == ("pending", "pending")
            before.kill()
            assert await asyncio.wait_for(before.wait(), timeout=5) != 0

        after_log = tmp_path / "api-after.log"
        async with api_process(env, after_log) as after:
            await wait_until_healthy(client, after, after_log)
            assert before.pid != after.pid
            assert (await client.get(f"/reports/{report_id}", headers=headers)).json()["status"] == "pending"
            assert (await state(sessions, task_id))[:2] == ("pending", "pending")
            (tmp_path / "start").touch()
            async with child_worker(engine, schema, tmp_path, "completes") as proc:
                assert await wait_for_status(sessions, task_id, "completed") == (
                    "completed", "completed", None, None,
                )
            assert proc.returncode == 0
            response = await client.get(f"/reports/{report_id}", headers=headers)
            assert response.status_code == 200
            assert response.json()["id"] == report_id and response.json()["status"] == "completed"
            assert not (tmp_path / "api-background").exists()
            assert (tmp_path / "calls").read_text().splitlines() == [f"{task_id}:completes"]
            print(f"T2: HTTP 201 report={report_id}, task={task_id}, API {before.pid}->{after.pid}, completed/completed, fake_calls=1")


async def test_t3_two_processes_contend_and_pipeline_holds_no_task_lock(queue_db, tmp_path):
    engine, schema, sessions = queue_db
    _, task_id = await enqueue(sessions)
    async with (
        child_worker(engine, schema, tmp_path, "one", pause=True) as one,
        child_worker(engine, schema, tmp_path, "two", pause=True) as two,
    ):
        await wait_for_file(tmp_path / "ready-one")
        await wait_for_file(tmp_path / "ready-two")
        (tmp_path / "start").touch()
        await wait_for_file(tmp_path / "calls")
        async def lock_during_fake():
            try:
                async with sessions.begin() as session:
                    locked = await session.scalar(
                        select(Task).where(Task.id == task_id).with_for_update(nowait=True)
                    )
                    assert locked.status == "running"
                    return locked.heartbeat_at
            except DBAPIError as exc:
                if getattr(exc.orig, "sqlstate", None) != "55P03":
                    raise
                return None

        heartbeat = await wait_for(lock_during_fake)

        async def renewed():
            async with sessions() as session:
                task = await session.get(Task, task_id)
                return task.heartbeat_at > heartbeat

        await wait_for(renewed)
        assert len((tmp_path / "calls").read_text().splitlines()) == 1
        assert one.returncode is None and two.returncode is None
    assert one.returncode == two.returncode == 0
    print(f"T3: two worker PIDs {one.pid}/{two.pid}, fake_calls=1, NOWAIT lock acquired during fake and heartbeat advanced")


async def test_skip_locked_claim_moves_to_next_task_without_waiting(queue_db):
    _, _, sessions = queue_db
    _, first_id = await enqueue(sessions)
    _, next_id = await enqueue(sessions)
    queue = TaskQueue(sessions, SETTINGS.lease_seconds)
    async with sessions.begin() as locked:
        await locked.scalar(select(Task).where(Task.id == first_id).with_for_update())
        async with asyncio.timeout(1):
            claim = await queue.claim("other-worker")
        assert claim.task_id == next_id
    assert (await queue.claim("next-worker")).task_id == first_id


async def test_t4_crashed_process_is_reaped_without_rerunning_fake(queue_db, tmp_path, monkeypatch):
    engine, schema, sessions = queue_db
    report_id, task_id = await enqueue(sessions)
    async with sessions.begin() as session:
        user = User(email="worker-test@example.com", password_hash="unused")
        session.add(user)
        await session.flush()
        await session.execute(update(Report).where(Report.id == report_id).values(user_id=user.id))
        headers = {"Authorization": "Bearer " + create_token(user)}
    (tmp_path / "start").touch()
    async with child_worker(engine, schema, tmp_path, "crashes", pause=True) as crashed:
        await wait_for_file(tmp_path / "entered-crashes")
        crashed.kill()
        assert await asyncio.wait_for(crashed.wait(), timeout=5) != 0
    async with child_worker(engine, schema, tmp_path, "reaper") as reaper:
        assert await wait_for_status(sessions, task_id, "failed") == (
            "failed", "failed", "lease_expired", "The worker lease expired.",
        )
        assert await TaskQueue(sessions, 2).claim("verify-no-retry") is None
        assert (tmp_path / "calls").read_text().splitlines() == [f"{task_id}:crashes"]
    assert reaper.returncode == 0

    async def test_session():
        async with sessions() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_session, test_session)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/reports/{report_id}", headers=headers)
        assert response.status_code == 200 and response.json()["status"] == "failed"
    print(f"T4: killed worker={crashed.pid}, reaper={reaper.pid}, failed/lease_expired, fake_calls=1")


async def test_t4_crash_after_commit_before_fake_does_not_attempt_execution(queue_db, tmp_path):
    engine, schema, sessions = queue_db
    _, task_id = await enqueue(sessions)
    (tmp_path / "start").touch()
    async with child_worker(engine, schema, tmp_path, "before-fake", pause_before=True) as proc:
        await wait_for_file(tmp_path / "claimed-before-fake")
        assert (await state(sessions, task_id))[:2] == ("running", "running")
        proc.kill()
        assert await asyncio.wait_for(proc.wait(), timeout=5) != 0
    async with child_worker(engine, schema, tmp_path, "reaps-before-fake"):
        assert (await wait_for_status(sessions, task_id, "failed"))[:3] == (
            "failed", "failed", "lease_expired",
        )
    assert not (tmp_path / "calls").exists()


async def test_t5_wrong_and_expired_tokens_cannot_renew_or_finalize(queue_db):
    _, _, sessions = queue_db
    _, task_id = await enqueue(sessions)
    queue = TaskQueue(sessions, SETTINGS.lease_seconds)
    claim = await queue.claim("owner")
    success = PipelineResult("completed")
    for invalid in (replace(claim, token=uuid4()), replace(claim, owner="other")):
        assert not await queue.renew(invalid)
        assert not await queue.finish(invalid, success)
    assert await queue.renew(claim)
    await expire(sessions, task_id)
    assert not await queue.renew(claim)
    assert not await queue.finish(claim, success)
    assert (await state(sessions, task_id))[:2] == ("running", "running")
    assert await queue.reap_expired() == task_id
    assert not await queue.renew(claim)
    assert not await queue.finish(claim, success)
    assert (await state(sessions, task_id))[:3] == ("failed", "failed", "lease_expired")


@pytest.mark.parametrize("behavior", ["returned", "raised", "timeout", "invalid"])
async def test_t6_worker_honors_structured_failures(queue_db, behavior):
    _, _, sessions = queue_db
    _, task_id = await enqueue(sessions)
    calls = []

    async def fake(claim):
        calls.append(claim.task_id)
        if behavior == "timeout":
            await asyncio.Event().wait()
        if behavior == "invalid":
            return None
        try:
            raise ValueError("private data must not appear in task errors")
        except ValueError:
            if behavior == "raised":
                raise
            return PipelineResult("failed", "execution_error")

    expected = {"timeout": "timeout", "invalid": "invalid_result"}.get(behavior, "execution_error")
    async with local_worker(sessions, fake, replace(SETTINGS, pipeline_timeout_seconds=0.2)):
        row = await wait_for_status(sessions, task_id, "failed")
        assert row[:3] == ("failed", "failed", expected)
        assert row.error_message == PipelineResult("failed", expected).error_message
    assert calls == [task_id]


async def test_t8_renew_finish_and_reaper_agree_on_expired_claims(queue_db):
    _, _, sessions = queue_db
    _, task_id = await enqueue(sessions)
    queue = TaskQueue(sessions, SETTINGS.lease_seconds)
    claim = await queue.claim("concurrent")
    assert (await asyncio.gather(queue.renew(claim), queue.reap_expired())) == [True, None]
    await expire(sessions, task_id)
    async with sessions.begin() as locked:
        await locked.scalar(select(Task).where(Task.id == task_id).with_for_update())
        async with asyncio.timeout(1):
            assert await queue.reap_expired() is None
    renewed, finished, reaped = await asyncio.gather(
        queue.renew(claim), queue.finish(claim, PipelineResult("completed")), queue.reap_expired()
    )
    assert not renewed and not finished
    # If a rejected renew/finalize held the lock, that sweep skipped it.
    if reaped is None:
        reaped = await queue.reap_expired()
    assert reaped == task_id
    assert (await state(sessions, task_id))[:3] == ("failed", "failed", "lease_expired")


@pytest.mark.parametrize("loss", ["token_changed", "task_deleted", "renewal_unavailable"])
async def test_worker_cancels_pipeline_and_rejects_late_success_on_lease_loss(
    queue_db, monkeypatch, loss
):
    _, _, sessions = queue_db
    report_id, task_id = await enqueue(sessions)
    entered = asyncio.Event()
    exited = asyncio.Event()

    async def fake(_):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # Even an executor that returns success on cancellation cannot finalize.
            return PipelineResult("completed")
        finally:
            exited.set()

    if loss == "renewal_unavailable":
        async def unavailable(*_):
            raise TimeoutError
        monkeypatch.setattr(TaskQueue, "renew", unavailable)
    async with local_worker(sessions, fake):
        await asyncio.wait_for(entered.wait(), timeout=5)
        if loss == "token_changed":
            async with sessions.begin() as session:
                await session.execute(update(Task).where(Task.id == task_id).values(lease_token=uuid4()))
        elif loss == "task_deleted":
            async with sessions.begin() as session:
                await session.execute(delete(Report).where(Report.id == report_id))
        await asyncio.wait_for(exited.wait(), timeout=5)
        if loss == "renewal_unavailable":
            # Local cancellation is conservative. PostgreSQL can still see an
            # unexpired lease briefly, so leave the sweeper running.
            assert (await wait_for_status(sessions, task_id, "failed"))[:3] == (
                "failed", "failed", "lease_expired",
            )
    if loss == "token_changed":
        assert (await state(sessions, task_id))[:2] == ("running", "running")
    elif loss == "task_deleted":
        assert await state(sessions, task_id) is None


@pytest.mark.parametrize("already_committed", [False, True])
async def test_finalization_connection_error_does_not_repeat_the_pipeline(
    queue_db, monkeypatch, already_committed
):
    _, _, sessions = queue_db
    _, task_id = await enqueue(sessions)
    calls = []
    attempts = []
    finish = TaskQueue.finish

    async def fake(claim):
        calls.append(claim.task_id)
        return PipelineResult("completed")

    async def lose_connection_once(queue, claim, result):
        attempts.append(claim.task_id)
        if len(attempts) == 1:
            if already_committed:
                assert await finish(queue, claim, result)
            raise ConnectionError("simulated connection loss")
        return await finish(queue, claim, result)

    monkeypatch.setattr(TaskQueue, "finish", lose_connection_once)
    async with local_worker(sessions, fake):
        assert (await wait_for_status(sessions, task_id, "completed"))[:2] == (
            "completed", "completed",
        )
    assert calls == [task_id]
    assert attempts == [task_id, task_id]


@pytest.mark.parametrize("release_in_grace", [True, False])
async def test_shutdown_stops_new_claims_and_waits_for_active_pipeline(queue_db, release_in_grace):
    _, _, sessions = queue_db
    _, first = await enqueue(sessions)
    _, second = await enqueue(sessions)
    entered = asyncio.Event()
    release = asyncio.Event()
    exited = asyncio.Event()
    calls = []

    async def fake(claim):
        calls.append(claim.task_id)
        entered.set()
        try:
            await release.wait()
            return PipelineResult("completed")
        finally:
            exited.set()

    async with local_worker(sessions, fake) as (stop, worker):
        await asyncio.wait_for(entered.wait(), timeout=5)
        stop.set()
        if release_in_grace:
            release.set()
        await asyncio.wait_for(worker, timeout=5)
        assert exited.is_set()
    assert calls == [first]
    assert (await state(sessions, second))[:2] == ("pending", "pending")
    expected = "completed" if release_in_grace else "running"
    assert (await state(sessions, first))[:2] == (expected, expected)
    if not release_in_grace:
        await expire(sessions, first)
        assert await TaskQueue(sessions, 2).reap_expired() == first


async def test_report_status_mismatch_rolls_back_queue_transition(queue_db):
    _, _, sessions = queue_db
    report_id, task_id = await enqueue(sessions)
    async with sessions.begin() as session:
        await session.execute(update(Report).where(Report.id == report_id).values(status="failed"))
    with pytest.raises(QueueInvariantError):
        await TaskQueue(sessions, 2).claim("queue-test")
    assert (await state(sessions, task_id))[:2] == ("failed", "pending")
