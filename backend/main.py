"""Deepfield — FastAPI application entrypoint."""
from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from sqlalchemy import update

from api.auth import router as auth_router
from api.routes import router as rest_router
from api.websocket import ws_router
from db.database import AsyncSessionLocal, init_db
from db.models import Report


async def _backfill_claim_history() -> None:
    """Reconstruct claim-evolution snapshots for claims that predate snapshot
    tracking. Idempotent (no-ops once snapshots exist) and fail-soft so a
    backfill hiccup never blocks startup."""
    try:
        from agents.graph_store import backfill_claim_snapshots

        async with AsyncSessionLocal() as session:
            inserted = await backfill_claim_snapshots(session)
            if inserted:
                await session.commit()
    except Exception:  # noqa: BLE001 — backfill is best-effort
        pass


async def _fail_orphaned_reports() -> None:
    """Fail unfinished in-process reports; persisted tasks survive a restart."""
    async with AsyncSessionLocal() as session:
        await session.execute(
            update(Report)
            .where(Report.status.in_(["pending", "running"]), ~Report.task.has())
            .values(status="failed")
        )
        await session.commit()


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    await _fail_orphaned_reports()
    await _backfill_claim_history()
    yield


app = FastAPI(title="Deepfield", version="1.0.0", lifespan=lifespan)

# CORS: in production set ALLOWED_ORIGINS to a comma-separated list of the
# frontend origin(s), e.g. "https://deepfield.up.railway.app". When it's unset
# (local dev) we fall back to "*". Auth uses a Bearer header, not cookies, so we
# don't need credentialed CORS — keeping allow_credentials=False also lets the
# "*" dev fallback stay spec-compliant.
_origins_env = os.getenv("ALLOWED_ORIGINS", "").strip()
_allowed_origins = (
    [o.strip() for o in _origins_env.split(",") if o.strip()] if _origins_env else ["*"]
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(rest_router)
app.include_router(ws_router)
app.include_router(auth_router)


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


# Single-service deploy: if the built frontend was bundled into the image (see
# the root Dockerfile), serve it from the backend so the whole app runs as one
# service. Mounted last so every API route above takes precedence; the SPA uses
# hash routing, so serving index.html at "/" is all that's needed. Skipped in
# local docker-compose, where the frontend is a separate nginx container.
_static_dir = os.path.join(os.path.dirname(__file__), "static")
if os.path.isdir(_static_dir):
    from fastapi.staticfiles import StaticFiles

    app.mount("/", StaticFiles(directory=_static_dir, html=True), name="frontend")
