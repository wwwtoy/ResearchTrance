"""Start isolated API and worker processes for the Playwright acceptance test."""

import asyncio
from contextvars import ContextVar
import json
import os
from pathlib import Path
import secrets
import signal
import sys


def run_child(kind):
    import pytest
    import uvicorn

    from agents import layer1_search
    from pipeline import graph
    from tests.test_task_pipeline import stub_services

    with pytest.MonkeyPatch.context() as patch:
        stub_services(patch)
        if kind == "api":
            uvicorn.run("main:app", host="0.0.0.0", port=8000, access_log=False)
            return

        import worker
        from agents.base import AgentContext
        from db.models import Report

        controls = Path(os.environ["DEEPFIELD_BROWSER_CONTROLS"])
        real_execute = graph.execute_claim
        fake_search = layer1_search._tavily_search
        fail_search = ContextVar("browser_fail_search", default=False)

        async def controlled_search():
            if fail_search.get():
                raise RuntimeError("Browser acceptance: simulated search failure")
            return await fake_search()

        async def controlled_execute(queue, claim):
            async with queue.sessions() as session:
                query = (await session.get(Report, claim.report_id)).query
            token = fail_search.set(query == "Browser simulated failure")
            try:
                if query == "Browser restart acceptance":
                    ctx = AgentContext(claim.report_id, queue=queue, claim=claim)
                    await ctx.emit(0, "test", "Worker is waiting at the restart checkpoint.")
                    (controls / "worker-paused").touch()
                    while not (controls / "release-worker").exists():
                        await asyncio.sleep(0.05)
                return await real_execute(queue, claim)
            finally:
                fail_search.reset(token)

        patch.setattr(graph, "execute_claim", controlled_execute)
        patch.setattr(layer1_search, "_tavily_search", controlled_search)
        settings = worker.WorkerSettings(poll_seconds=0.1, heartbeat_seconds=1)
        asyncio.run(worker.run_worker(os.environ["DATABASE_URL"], settings, fake=False))


async def supervise():
    from sqlalchemy import select

    from db.database import AsyncSessionLocal, engine, init_db
    from db.models import Report, Task

    controls = Path(os.environ["DEEPFIELD_BROWSER_CONTROLS"])
    if engine.url.database != "deepfield_phase_e_browser_test":
        raise RuntimeError("Use the dedicated Phase E browser test database")
    await init_db()
    os.environ["JWT_SECRET"] = secrets.token_urlsafe(48)
    stop = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)

    async def launch(kind):
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "tests.stage_e_browser_harness", kind
        )
        print(f"{kind} pid={process.pid}", flush=True)
        return process

    api = await launch("api")
    worker = None
    try:
        while not stop.is_set():
            if worker is None and (controls / "start-worker").exists():
                worker = await launch("worker")
            if (controls / "restart-api").exists():
                (controls / "restart-api").unlink()
                api.kill()
                await api.wait()
                print(f"api stopped pid={api.pid} exit={api.returncode}", flush=True)
                (controls / "api-stopped").touch()
                while not stop.is_set() and not (controls / "start-api").exists():
                    await asyncio.sleep(0.05)
                if stop.is_set():
                    break
                api = await launch("api")
                (controls / "api-restarted").touch()

            if (controls / "snapshot").exists():
                (controls / "snapshot").unlink()
                async with AsyncSessionLocal() as session:
                    rows = (await session.execute(
                        select(Report.id, Report.status, Task.id, Task.status)
                        .outerjoin(Task, Task.report_id == Report.id).order_by(Report.id)
                    )).all()
                payload = {"api": api.pid, "worker": worker.pid if worker else None, "rows": [list(row) for row in rows]}
                pending = controls / "snapshot.tmp"
                pending.write_text(json.dumps(payload), encoding="utf-8")
                pending.replace(controls / "snapshot.json")
            await asyncio.sleep(0.05)
    finally:
        for process in (api, worker):
            if process is not None and process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=7)
                except TimeoutError:
                    process.kill()
                    await process.wait()
        await engine.dispose()


if __name__ == "__main__":
    if len(sys.argv) == 2:
        run_child(sys.argv[1])
    else:
        asyncio.run(supervise())
