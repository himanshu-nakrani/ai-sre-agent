"""A queued incident whose environment is a recorded shop, and workers to investigate it."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from sre_agent.agent.collect import ToolClient
from sre_agent.db.incidents import Origin, accept_alert
from sre_agent.db.pool import Pool, fetch_all, fetch_one
from sre_agent.db.read import read_incident
from sre_agent.db.tenants import Environment, add_environment, create_tenant
from sre_agent.settings import Settings
from sre_agent.telemetry.replay import load_case
from sre_agent.tools.results import ToolResult
from sre_agent.worker.main import OpenTools, Worker, open_tools
from tests.shop import write_shop

FINAL = ("succeeded", "failed", "cancelled")

Intercept = Callable[[str, Callable[[], Awaitable[ToolResult]]], Awaitable[ToolResult]]


@dataclass
class Tools:
    """The real tools of the shop, with a record of what was called and a place to interfere."""

    before: Intercept | None = None
    called: list[str] = field(default_factory=list)

    @asynccontextmanager
    async def open(self, environment: Environment) -> AsyncIterator[ToolClient]:
        async with open_tools(environment) as real:
            outer = self

            class Client:
                async def call(self, tool: str, args: Mapping[str, Any]) -> ToolResult:
                    outer.called.append(tool)
                    if outer.before is None:
                        return await real.call(tool, args)
                    return await outer.before(tool, lambda: real.call(tool, args))

            yield Client()


@dataclass
class Shop:
    dsn: str
    pool: Pool
    tenant: UUID
    settings: Settings
    tools: Tools = field(default_factory=Tools)

    async def alert(self, fingerprint: str = "f") -> UUID:
        alert = load_case(await self._folder()).alert.model_copy(update={"fingerprint": fingerprint})
        async with self.pool.connection() as conn, conn.transaction():
            accepted = await accept_alert(
                conn,
                Origin(self.tenant, "pager", "trace-1"),
                "shop",
                alert,
                received_at=datetime.now(UTC),
                max_waiting=100,
            )
        return accepted.incident_id

    async def _folder(self) -> Path:
        return Path((await self.one("SELECT config FROM environments"))["config"]["folder"])

    def worker(self, *, open_tools: OpenTools | None = None, name: str = "w1", **changes: Any) -> Worker:
        settings = self.settings.model_copy(update=changes)
        return Worker(settings, open_tools=open_tools or self.tools.open, name=name)

    async def run(self, worker: Worker, until: Callable[[], Awaitable[bool]], within: float = 30) -> None:
        """Run a worker in this process until something is true."""
        working = asyncio.create_task(worker.run())
        try:
            async with asyncio.timeout(within):
                while not await until():
                    if working.done():
                        await working
                        raise AssertionError("the worker stopped by itself")
                    await asyncio.sleep(0.02)
        finally:
            worker.stop()
            await working

    async def finish(self, incident: UUID, **changes: Any) -> dict[str, Any]:
        """Let a worker bring the incident to its end, and read it as the API would."""
        await self.run(self.worker(**changes), lambda: self.ended(incident))
        return await self.read(incident)

    async def tidy(self) -> bool:
        """Whether every finished investigation has given up its checkpoints."""
        return (await self.one("SELECT count(*) AS n FROM checkpoints.checkpoints"))["n"] == 0

    async def ended(self, incident: UUID) -> bool:
        return (await self.one("SELECT state FROM incidents WHERE id = %s", incident))["state"] in FINAL

    async def read(self, incident: UUID) -> dict[str, Any]:
        async with self.pool.connection() as conn:
            found = await read_incident(conn, self.tenant, incident)
        assert found is not None
        return found

    async def one(self, query: str, *args: object) -> Mapping[str, Any]:
        async with self.pool.connection() as conn:
            row = await fetch_one(conn, query, args)  # type: ignore[arg-type]
        assert row is not None
        return row

    async def all(self, query: str, *args: object) -> list[dict[str, Any]]:
        async with self.pool.connection() as conn:
            return await fetch_all(conn, query, args)  # type: ignore[arg-type]

    async def events(self, incident: UUID) -> list[str]:
        rows = await self.all("SELECT type FROM events WHERE incident_id = %s ORDER BY sequence", incident)
        return [row["type"] for row in rows]


@pytest.fixture
async def shop(dsn: str, pool: Pool, tmp_path: Path) -> Shop:
    folder = write_shop(tmp_path / "case")
    case = load_case(folder)
    async with pool.connection() as conn:
        tenant = await create_tenant(conn, "acme")
        await add_environment(
            conn, tenant, "shop", adapter="replay", config={"folder": str(folder)}, inventory=case.inventory
        )
    samples = (tmp_path / "samples").as_uri()
    settings = Settings(database_url=dsn, poll_seconds=0.05, lease_seconds=5, samples=samples)
    return Shop(dsn, pool, tenant, settings)
