"""The queue's promises: one owner at a time, urgent work first, no writes from a worker that lost its job."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest

from sre_agent.db import jobs
from sre_agent.db.incidents import Origin, accept_alert
from sre_agent.db.jobs import Cancelled, LeaseLost
from sre_agent.db.pool import Conn, Pool, fetch_one
from sre_agent.db.tenants import add_environment, create_tenant
from sre_agent.domain.alert import Alert, Severity
from sre_agent.domain.inventory import Inventory, Service

LEASE = 30.0
RECEIVED = datetime(2026, 12, 29, 3, 1, tzinfo=UTC)


@pytest.fixture
async def conn(pool: Pool) -> AsyncIterator[Conn]:
    async with pool.connection() as opened:
        yield opened


@pytest.fixture
async def tenant(conn: Conn) -> UUID:
    tenant = await create_tenant(conn, "acme")
    inventory = Inventory(services=(Service(name="checkout"),))
    await add_environment(conn, tenant, "shop", adapter="none", config={}, inventory=inventory)
    return tenant


async def _queue(conn: Conn, tenant: UUID, name: str, severity: Severity = "high") -> UUID:
    alert = Alert(fingerprint=name, service="checkout", onset=1_798_513_200, severity=severity)
    async with conn.transaction():
        accepted = await accept_alert(
            conn, Origin(tenant, "test", "trace"), "shop", alert, received_at=RECEIVED, max_waiting=100
        )
    return accepted.incident_id


async def _expire(conn: Conn, job: jobs.Job) -> None:
    await conn.execute(
        "UPDATE jobs_outbox SET lease_until = now() - interval '1 second' WHERE id = %s", (job.id,)
    )


async def test_urgent_work_first_then_oldest(conn: Conn, tenant: UUID) -> None:
    queued = [
        await _queue(conn, tenant, name, severity)
        for name, severity in [("a", "low"), ("b", "critical"), ("c", "critical"), ("d", "medium")]
    ]
    taken = [await jobs.claim(conn, "w", LEASE) for _ in range(5)]
    assert [job and job.incident_id for job in taken] == [queued[1], queued[2], queued[3], queued[0], None]


async def test_two_workers_never_take_the_same_job(pool: Pool, conn: Conn, tenant: UUID) -> None:
    for n in range(12):
        await _queue(conn, tenant, f"f{n}")

    async def drain(worker: str) -> list[UUID]:
        taken = []
        async with pool.connection() as own:
            while (job := await jobs.claim(own, worker, LEASE)) is not None:
                taken.append(job.id)
        return taken

    shares = await asyncio.gather(*(drain(f"w{n}") for n in range(4)))
    everything = [job for share in shares for job in share]
    assert len(everything) == len(set(everything)) == 12


async def test_a_job_whose_worker_went_silent_is_taken_over(conn: Conn, tenant: UUID) -> None:
    await _queue(conn, tenant, "a")
    first = await jobs.claim(conn, "w1", LEASE)
    assert first is not None
    assert await jobs.claim(conn, "w2", LEASE) is None, "the lease still holds"
    await jobs.heartbeat(conn, first, LEASE)

    await _expire(conn, first)
    second = await jobs.claim(conn, "w2", LEASE)
    assert second is not None
    assert (second.id, second.attempts, second.started_at) == (first.id, 2, first.started_at)

    # The first worker wakes up. Nothing it tries may have an effect.
    for attempt in (
        jobs.heartbeat(conn, first, LEASE),
        jobs.hold(conn, first),
        jobs.finish(conn, first, "succeeded"),
        jobs.retry_later(conn, first, 0, "late"),
    ):
        with pytest.raises(LeaseLost):
            await attempt
    await jobs.hold(conn, second)


async def test_a_worker_that_was_only_slow_keeps_its_job(conn: Conn, tenant: UUID) -> None:
    await _queue(conn, tenant, "a")
    job = await jobs.claim(conn, "w1", LEASE)
    assert job is not None
    await _expire(conn, job)
    await jobs.hold(conn, job)  # nobody took over, so its work still counts


async def test_holding_a_job_blocks_a_takeover_until_the_write_commits(
    pool: Pool, conn: Conn, tenant: UUID
) -> None:
    await _queue(conn, tenant, "a")
    job = await jobs.claim(conn, "w1", LEASE)
    assert job is not None
    await _expire(conn, job)
    async with pool.connection() as other:
        async with conn.transaction():
            await jobs.hold(conn, job)
            assert await jobs.claim(other, "w2", LEASE) is None
        assert await jobs.claim(other, "w2", LEASE) is not None


async def test_a_retry_waits_for_its_delay(conn: Conn, tenant: UUID) -> None:
    await _queue(conn, tenant, "a")
    job = await jobs.claim(conn, "w", LEASE)
    assert job is not None
    await jobs.retry_later(conn, job, 60, "database went away")
    assert await jobs.claim(conn, "w", LEASE) is None
    row = await fetch_one(conn, "SELECT state, last_error, lease_owner FROM jobs_outbox")
    assert row == {"state": "waiting", "last_error": "database went away", "lease_owner": None}
    await conn.execute("UPDATE jobs_outbox SET available_at = now()")
    again = await jobs.claim(conn, "w", LEASE)
    assert again is not None
    assert again.attempts == 2


async def test_a_running_job_learns_that_it_was_cancelled(conn: Conn, tenant: UUID) -> None:
    incident = await _queue(conn, tenant, "a")
    job = await jobs.claim(conn, "w", LEASE)
    assert job is not None
    assert await jobs.request_cancel(conn, tenant, incident) == "running"
    for attempt in (jobs.heartbeat(conn, job, LEASE), jobs.hold(conn, job)):
        with pytest.raises(Cancelled):
            await attempt
    await jobs.finish(conn, job, "cancelled")
    assert await jobs.request_cancel(conn, tenant, incident) is None


async def test_a_finished_job_is_never_taken_again(conn: Conn, tenant: UUID) -> None:
    await _queue(conn, tenant, "a")
    job = await jobs.claim(conn, "w", LEASE)
    assert job is not None
    await jobs.finish(conn, job, "succeeded")
    assert await jobs.claim(conn, "w", LEASE) is None
    with pytest.raises(LeaseLost):
        await jobs.finish(conn, job, "failed")


async def test_cancelling_reaches_only_the_named_incident(conn: Conn, tenant: UUID) -> None:
    await _queue(conn, tenant, "a")
    assert await jobs.request_cancel(conn, tenant, uuid4()) is None
    assert await jobs.count_waiting(conn, tenant) == 1
