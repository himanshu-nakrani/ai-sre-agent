"""Assembles the API. Nothing here decides anything about incidents."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from fastapi import FastAPI, Request

from sre_agent import __version__
from sre_agent.api.errors import RETRY_SOON, ApiError, install
from sre_agent.api.routes import Clock, connect, router
from sre_agent.api.samples import signed_links
from sre_agent.db.pool import fetch_one, open_pool
from sre_agent.samples import FolderSamples, open_samples
from sre_agent.settings import Settings


def _utc_now() -> datetime:
    return datetime.now(UTC)


def create_app(settings: Settings, *, clock: Clock = _utc_now) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with open_pool(settings.database_url, max_size=settings.db_connections) as pool:
            app.state.pool = pool
            yield

    app = FastAPI(title="AI SRE Agent", version=__version__, lifespan=lifespan)
    app.state.settings = settings
    app.state.clock = clock
    app.state.samples = samples = open_samples(settings.samples)
    install(app)
    app.include_router(router)
    if isinstance(samples, FolderSamples):
        app.include_router(signed_links(samples))

    @app.get("/healthz", tags=["health"])
    async def healthz() -> dict[str, str]:
        """The process is up. Says nothing about the database."""
        return {"status": "ok"}

    @app.get("/readyz", tags=["health"])
    async def readyz(request: Request) -> dict[str, str]:
        """Requests can be served."""
        async with connect(request) as conn:
            found = await fetch_one(conn, "SELECT to_regclass('incidents') AS table")
        if found is None or found["table"] is None:
            raise ApiError(
                503, "database_not_migrated", "The database has no schema yet.", headers=RETRY_SOON
            )
        return {"status": "ready"}

    return app
