"""An API on its own database, a clock the test controls, and one credential per role."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest

from sre_agent.api.app import create_app
from sre_agent.db.pool import Pool
from sre_agent.db.tenants import Role, add_environment, create_tenant, issue_key
from sre_agent.domain.inventory import Inventory, Service
from sre_agent.settings import Settings

SHOP = Inventory(
    services=(
        Service(name="frontend"),
        Service(name="checkoutservice", aliases=("checkout",)),
        Service(name="paymentservice", aliases=("payment",), addresses=("paymentservice:50051",)),
    )
)
START = datetime(2026, 12, 29, 3, 1, 0, tzinfo=UTC)


@dataclass
class Clock:
    now: datetime = START

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **by: float) -> None:
        self.now += timedelta(**by)


@dataclass
class Tenant:
    id: UUID
    keys: dict[Role, str]


@dataclass
class Api:
    client: httpx.AsyncClient
    clock: Clock
    pool: Pool
    acme: Tenant
    rival: Tenant
    settings: Settings
    routes: list[tuple[str, str]] = field(default_factory=list)

    async def call(self, method: str, path: str, *, key: str | None = None, **options: Any) -> httpx.Response:
        headers = {"Authorization": f"Bearer {key or self.acme.keys['commander']}"}
        headers |= options.pop("headers", {})
        return await self.client.request(method, path, headers=headers, **options)

    async def alert(
        self, *, key: str | None = None, idempotency_key: str | None = None, **changes: Any
    ) -> httpx.Response:
        headers = {"Idempotency-Key": idempotency_key or str(uuid4())}
        return await self.call("POST", "/v1/incidents", key=key, json=alert_body(**changes), headers=headers)

    async def one(self, query: str, *args: object) -> Mapping[str, Any]:
        async with self.pool.connection() as conn:
            row = await (await conn.execute(query.encode(), args)).fetchone()
        assert row is not None
        return row


def alert_body(**changes: Any) -> dict[str, Any]:
    body = {
        "environment": "lab-shop-1",
        "fingerprint": "checkout-error-rate-high",
        "service": "checkout",
        "onset": "2026-12-29T03:00:00Z",
        "window_seconds": 600,
        "severity": "high",
        "affected_route": "POST /checkout",
    }
    return {name: value for name, value in (body | changes).items() if value is not ...}


async def make_tenant(pool: Pool, name: str) -> Tenant:
    roles: tuple[Role, ...] = ("source", "viewer", "commander")
    async with pool.connection() as conn, conn.transaction():
        tenant = await create_tenant(conn, name)
        for environment in ("lab-shop-1", "lab-shop-2"):
            await add_environment(conn, tenant, environment, adapter="none", config={}, inventory=SHOP)
        keys = {role: await issue_key(conn, tenant, actor=f"{name}-{role}", role=role) for role in roles}
    return Tenant(tenant, keys)


@pytest.fixture
def overrides() -> dict[str, Any]:
    """Settings a test wants to change; parametrise or override this fixture."""
    return {}


@pytest.fixture
async def api(dsn: str, pool: Pool, overrides: dict[str, Any]) -> AsyncIterator[Api]:
    settings = Settings(database_url=dsn, **overrides)
    clock = Clock()
    app = create_app(settings, clock=clock)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app, raise_app_exceptions=False), base_url="http://api"
        ) as client,
    ):
        yield Api(
            client=client,
            clock=clock,
            pool=pool,
            acme=await make_tenant(pool, "acme"),
            rival=await make_tenant(pool, "rival"),
            settings=settings,
            routes=sorted(
                (method.upper(), path)
                for path, methods in app.openapi()["paths"].items()
                if path.startswith("/v1/")
                for method in methods
            ),
        )
