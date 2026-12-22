"""PostgreSQL transactions for research task ownership and status."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from db.models import Report, Task
from pipeline.control import LeaseLost


FAILURE_MESSAGES = {
    "execution_error": "The pipeline failed.",
    "timeout": "The pipeline exceeded its time limit.",
    "invalid_result": "The pipeline returned an invalid result.",
    "lease_expired": "The worker lease expired.",
}


class QueueInvariantError(RuntimeError):
    """A task's report did not have the expected status."""


@dataclass(frozen=True)
class Claim:
    task_id: int
    report_id: int
    owner: str
    token: UUID
    stop_requested: asyncio.Event = field(default_factory=asyncio.Event, compare=False, repr=False)


@dataclass(frozen=True)
class PipelineResult:
    status: str
    error_code: str | None = None

    @property
    def error_message(self) -> str | None:
        return FAILURE_MESSAGES.get(self.error_code)

    def is_execution_result(self) -> bool:
        if self.status == "completed":
            return self.error_code is None
        return (
            self.status == "failed"
            and self.error_code in ("execution_error", "timeout", "invalid_result")
        )


class TaskQueue:
    def __init__(self, sessions: async_sessionmaker[AsyncSession], lease_seconds: float):
        self.sessions = sessions
        self.lease_duration = timedelta(seconds=lease_seconds)

    async def check_ready(self) -> None:
        async with self.sessions() as session:
            if session.get_bind().dialect.name != "postgresql":
                raise RuntimeError("The task worker requires PostgreSQL")
            await session.execute(select(Task).limit(0))
            await session.execute(select(Report.id, Report.status).limit(0))

    async def check_claim(self, claim: Claim) -> None:
        if claim.stop_requested.is_set():
            raise LeaseLost
        async with self.sessions() as session:
            valid = await session.scalar(
                select(Task.id).where(
                    *self._claim_conditions(claim),
                    Task.lease_until > func.clock_timestamp(),
                )
            )
            if valid is None or claim.stop_requested.is_set():
                raise LeaseLost

    @asynccontextmanager
    async def protected_write(self, claim: Claim):
        """Authorize and commit one database-only write batch."""
        if claim.stop_requested.is_set():
            raise LeaseLost
        async with asyncio.timeout(6):
            async with self._transaction() as session:
                task = await self._lock_claim(session, claim)
                now = await session.scalar(select(func.clock_timestamp()))
                if task is None or task.lease_until <= now or claim.stop_requested.is_set():
                    raise LeaseLost
                yield session
                await session.flush()
                now = await session.scalar(select(func.clock_timestamp()))
                if task.lease_until <= now or claim.stop_requested.is_set():
                    raise LeaseLost

    @asynccontextmanager
    async def _transaction(self):
        async with self.sessions.begin() as session:
            await session.execute(text(
                "SELECT set_config('lock_timeout', '2s', true), "
                "set_config('statement_timeout', '5s', true)"
            ))
            yield session

    async def claim(self, owner: str) -> Claim | None:
        async with self._transaction() as session:
            task = await session.scalar(
                select(Task)
                .where(Task.status == "pending")
                .order_by(Task.created_at, Task.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if task is None:
                return None
            # Take the report lock before starting the lease clock.
            await self._set_report_status(session, task.report_id, "pending", "running")
            now = await session.scalar(select(func.clock_timestamp()))
            task.status = "running"
            task.started_at = task.heartbeat_at = now
            task.lease_until = now + self.lease_duration
            task.lease_owner = owner
            task.lease_token = uuid4()
            return Claim(task.id, task.report_id, owner, task.lease_token)

    async def renew(self, claim: Claim) -> bool:
        async with self._transaction() as session:
            task = await self._lock_claim(session, claim)
            now = await session.scalar(select(func.clock_timestamp()))
            if task is None or task.lease_until <= now:
                return False
            task.heartbeat_at = now
            task.lease_until = now + self.lease_duration
            return True

    async def finish(self, claim: Claim, result: PipelineResult) -> bool:
        if not result.is_execution_result():
            raise ValueError("Invalid pipeline result")
        try:
            async with self._transaction() as session:
                task = await self._lock_claim(session, claim)
                now = await session.scalar(select(func.clock_timestamp()))
                if task is None or task.lease_until <= now or claim.stop_requested.is_set():
                    return False
                await self._set_report_status(session, task.report_id, "running", result.status)
                now = await session.scalar(select(func.clock_timestamp()))
                if task.lease_until <= now or claim.stop_requested.is_set():
                    raise LeaseLost
                self._set_terminal_task(task, result, now)
                return True
        except LeaseLost:
            return False

    async def reap_expired(self) -> int | None:
        async with self._transaction() as session:
            task = await session.scalar(
                select(Task)
                .where(Task.status == "running", Task.lease_until <= func.statement_timestamp())
                .order_by(Task.lease_until, Task.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if task is None:
                return None
            now = await session.scalar(select(func.clock_timestamp()))
            if task.lease_until > now:
                return None
            await self._set_report_status(session, task.report_id, "running", "failed")
            self._set_terminal_task(task, PipelineResult("failed", "lease_expired"), now)
            return task.id

    @staticmethod
    def _claim_conditions(claim: Claim):
        return (
            Task.id == claim.task_id,
            Task.report_id == claim.report_id,
            Task.status == "running",
            Task.lease_owner == claim.owner,
            Task.lease_token == claim.token,
        )

    async def _lock_claim(self, session: AsyncSession, claim: Claim) -> Task | None:
        return await session.scalar(
            select(Task).where(*self._claim_conditions(claim)).with_for_update()
        )

    @staticmethod
    async def _set_report_status(
        session: AsyncSession, report_id: int, expected: str, status: str
    ) -> None:
        updated_id = await session.scalar(
            update(Report)
            .where(Report.id == report_id, Report.status == expected)
            .values(status=status)
            .returning(Report.id)
        )
        if updated_id is None:
            raise QueueInvariantError(f"Report {report_id} expected status {expected}")

    @staticmethod
    def _set_terminal_task(task: Task, result: PipelineResult, now: datetime) -> None:
        task.status = result.status
        task.completed_at = now
        task.error_code = result.error_code
        task.error_message = result.error_message
        task.lease_owner = task.lease_token = task.lease_until = None
