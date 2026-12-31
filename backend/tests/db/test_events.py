"""Atomic audit sequencing and tenant isolation under concurrent writers."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from uuid import UUID

import pytest

from sre_agent.db import events
from sre_agent.db.incidents import Origin, accept_alert
from sre_agent.db.pool import Pool, fetch_one
from sre_agent.db.tenants import add_environment, create_tenant
from sre_agent.domain.alert import Alert
from sre_agent.domain.inventory import Inventory, Service

SHOP = Inventory(services=(Service(name="checkout"),))


@pytest.fixture
async def case(pool: Pool) -> tuple[UUID, UUID, UUID]:
    async with pool.connection() as conn, conn.transaction():
        tenant_id = await create_tenant(conn, "acme")
        rival_id = await create_tenant(conn, "rival")
        await add_environment(conn, tenant_id, "shop", adapter="none", config={}, inventory=SHOP)
        accepted = await accept_alert(
            conn,
            Origin(tenant_id, "test", "trace-initial"),
            "shop",
            Alert(fingerprint="events", service="checkout", onset=1_768_443_600, severity="high"),
            received_at=datetime(2026, 1, 15, 3, 0, tzinfo=UTC),
            max_waiting=9,
        )
    return tenant_id, rival_id, accepted.incident_id


async def test_concurrent_appends_have_contiguous_unique_sequences_and_intact_payloads(
    pool: Pool, case: tuple[UUID, UUID, UUID]
) -> None:
    tenant_id, _, incident_id = case
    barrier = asyncio.Barrier(8)

    async def append(index: int) -> None:
        async with pool.connection() as conn, conn.transaction():
            await asyncio.wait_for(barrier.wait(), timeout=10)
            await events.append(
                conn,
                tenant_id=tenant_id,
                incident_id=incident_id,
                type="test.concurrent",
                actor=f"actor-{index}",
                trace_id=f"trace-{index}",
                payload={"index": index, "unicode": "café 🚀"},
            )

    await asyncio.gather(*(append(index) for index in range(8)))

    async with pool.connection() as conn:
        stored = await events.list_events(conn, tenant_id, incident_id, after=0, limit=500)
    assert [event["sequence"] for event in stored] == list(range(1, 11))
    concurrent = [event for event in stored if event["type"] == "test.concurrent"]
    assert len(concurrent) == 8
    assert {event["payload"]["index"] for event in concurrent} == set(range(8))
    for event in concurrent:
        index = event["payload"]["index"]
        assert event["actor"] == f"actor-{index}"
        assert event["trace_id"] == f"trace-{index}"
        assert event["payload"]["unicode"] == "café 🚀"


async def test_an_append_with_another_tenants_id_cannot_write_to_the_incident(
    pool: Pool, case: tuple[UUID, UUID, UUID]
) -> None:
    tenant_id, rival_id, incident_id = case

    async with pool.connection() as conn, conn.transaction():
        await events.append(
            conn,
            tenant_id=rival_id,
            incident_id=incident_id,
            type="test.cross-tenant",
            actor="rival",
            trace_id="rival-trace",
            payload={"secret": "must not be stored"},
        )

    async with pool.connection() as conn:
        stored = await events.list_events(conn, tenant_id, incident_id, after=0, limit=500)
        rival = await fetch_one(conn, "SELECT count(*) AS n FROM events WHERE tenant_id = %s", (rival_id,))
    assert [event["type"] for event in stored] == ["incident.created", "investigation.queued"]
    assert rival is not None
    assert rival["n"] == 0
