"""Independent research worker with an explicit test-only fake mode."""

import argparse
import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
import logging
import math
import os
import signal
import socket
from uuid import uuid4

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from db.database import _engine_url_and_args, normalise_db_url
from db.task_queue import Claim, LeaseLost, PipelineResult, TaskQueue


logger = logging.getLogger(__name__)
DATABASE_ERRORS = (SQLAlchemyError, OSError)


@dataclass(frozen=True)
class WorkerSettings:
    poll_seconds: float = 1
    sweep_seconds: float = 5
    lease_seconds: float = 60
    heartbeat_seconds: float = 15
    shutdown_grace_seconds: float = 30
    pipeline_timeout_seconds: float = 600

    def __post_init__(self) -> None:
        if any(not math.isfinite(value) or value <= 0 for value in vars(self).values()):
            raise ValueError("Worker durations must be positive finite numbers")
        if self.heartbeat_seconds * 2 >= self.lease_seconds:
            raise ValueError("The heartbeat interval must be less than half the lease")

    @classmethod
    def from_env(cls) -> "WorkerSettings":
        defaults = cls()
        return cls(**{
            name: float(os.getenv(f"TASK_{name.upper()}", str(value)))
            for name, value in vars(defaults).items()
        })


async def _wait_or_stop(stop: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except TimeoutError:
        pass


class Worker:
    def __init__(
        self,
        queue: TaskQueue,
        execute: Callable[[Claim], Awaitable[PipelineResult]],
        settings: WorkerSettings,
    ):
        self.queue = queue
        self.execute = execute
        self.settings = settings
        self.owner = f"{socket.gethostname()[:72]}:{os.getpid()}:{uuid4().hex}"

    async def run(self, stop: asyncio.Event) -> None:
        await self.queue.check_ready()
        clock = asyncio.get_running_loop().time
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(self._sweep(stop))
            while not stop.is_set():
                started = clock()
                try:
                    claim = await self.queue.claim(self.owner)
                except DATABASE_ERRORS as exc:
                    logger.warning("Claim failed (%s)", type(exc).__name__)
                    await _wait_or_stop(stop, self.settings.poll_seconds)
                    continue
                if claim is None:
                    await _wait_or_stop(stop, self.settings.poll_seconds)
                    continue
                deadline = started + self.settings.lease_seconds
                if not stop.is_set() and clock() < deadline:
                    await self._drain_on_shutdown(claim, deadline, stop)

    async def _sweep(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                # Bound each pass even if the database has a large backlog.
                for _ in range(32):
                    if stop.is_set() or await self.queue.reap_expired() is None:
                        break
            except DATABASE_ERRORS as exc:
                logger.warning("Lease sweep failed (%s)", type(exc).__name__)
            await _wait_or_stop(stop, self.settings.sweep_seconds)

    async def _drain_on_shutdown(
        self, claim: Claim, deadline: float, stop: asyncio.Event
    ) -> None:
        execution = asyncio.create_task(self._run_claim(claim, deadline))
        closing = asyncio.create_task(stop.wait())
        try:
            await asyncio.wait((execution, closing), return_when=asyncio.FIRST_COMPLETED)
            if execution.done():
                await execution
            else:
                try:
                    await asyncio.wait_for(
                        asyncio.shield(execution), self.settings.shutdown_grace_seconds
                    )
                except TimeoutError:
                    logger.info("Shutdown grace elapsed for task %s", claim.task_id)
        finally:
            closing.cancel()
            if not execution.done():
                execution.cancel()
            await asyncio.gather(closing, execution, return_exceptions=True)

    async def _run_claim(self, claim: Claim, deadline: float) -> None:
        if asyncio.get_running_loop().time() >= deadline:
            return
        pipeline = asyncio.create_task(self._invoke(claim))
        heartbeat = asyncio.create_task(self._keep_lease(claim, deadline))
        try:
            await asyncio.wait((pipeline, heartbeat), return_when=asyncio.FIRST_COMPLETED)
            if heartbeat.done():
                heartbeat.result()
                return
            result = pipeline.result()
            for attempt in range(2):
                try:
                    # Each attempt rechecks the token and expiry in a new transaction.
                    await self.queue.finish(claim, result)
                    return
                except DATABASE_ERRORS as exc:
                    logger.warning("Task %s finalization failed (%s)", claim.task_id, type(exc).__name__)
                    if heartbeat.done() or attempt == 1:
                        return
        except LeaseLost:
            return
        finally:
            claim.stop_requested.set()
            heartbeat.cancel()
            if not pipeline.done():
                pipeline.cancel()
            await asyncio.gather(heartbeat, pipeline, return_exceptions=True)

    async def _invoke(self, claim: Claim) -> PipelineResult:
        try:
            async with asyncio.timeout(self.settings.pipeline_timeout_seconds):
                result = await self.execute(claim)
        except LeaseLost:
            raise
        except TimeoutError:
            return PipelineResult("failed", "timeout")
        except Exception as exc:
            logger.warning("Task %s execution failed (%s)", claim.task_id, type(exc).__name__)
            return PipelineResult("failed", "execution_error")
        if not isinstance(result, PipelineResult) or not result.is_execution_result():
            return PipelineResult("failed", "invalid_result")
        return result

    async def _keep_lease(self, claim: Claim, deadline: float) -> None:
        clock = asyncio.get_running_loop().time
        interval = self.settings.heartbeat_seconds
        delay = interval
        while True:
            remaining = deadline - clock()
            if remaining <= 0:
                claim.stop_requested.set()
                return
            await asyncio.sleep(min(delay, remaining))
            started = clock()
            if started >= deadline:
                claim.stop_requested.set()
                return
            try:
                async with asyncio.timeout(min(interval, deadline - started)):
                    if not await self.queue.renew(claim):
                        claim.stop_requested.set()
                        return
            except DATABASE_ERRORS as exc:
                logger.warning("Task %s heartbeat failed (%s)", claim.task_id, type(exc).__name__)
                delay = min(1, interval / 2)
            else:
                deadline = started + self.settings.lease_seconds
                delay = interval


async def fake_pipeline(claim: Claim) -> PipelineResult:
    logger.info("Fake pipeline invoked for report %s, task %s", claim.report_id, claim.task_id)
    return PipelineResult("completed")


def install_shutdown_handlers(stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))


async def run_worker(raw_url: str, settings: WorkerSettings, *, fake: bool) -> None:
    url, connect_args = _engine_url_and_args(normalise_db_url(raw_url))
    engine = create_async_engine(url, connect_args=connect_args, pool_pre_ping=True)
    stop = asyncio.Event()
    install_shutdown_handlers(stop)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    queue = TaskQueue(sessions, settings.lease_seconds)
    try:
        if fake:
            execute = fake_pipeline
        else:
            from pipeline.graph import execute_claim

            execute = partial(execute_claim, queue)
        await Worker(queue, execute, settings).run(stop)
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the Deepfield research worker")
    parser.add_argument("--fake", action="store_true", help="use the test-only pipeline")
    args = parser.parse_args()
    db_variable = "DEEPFIELD_TEST_POSTGRES_URL" if args.fake else "DATABASE_URL"
    raw_url = os.getenv(db_variable)
    if not raw_url:
        parser.error(f"set {db_variable} to an initialized PostgreSQL database")
    if not args.fake and not all(os.getenv(key) for key in ("ANTHROPIC_API_KEY", "TAVILY_API_KEY")):
        parser.error("real workers require ANTHROPIC_API_KEY and TAVILY_API_KEY")
    try:
        settings = WorkerSettings.from_env()
    except ValueError as exc:
        parser.error(str(exc))
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_worker(raw_url, settings, fake=args.fake))


if __name__ == "__main__":
    main()
