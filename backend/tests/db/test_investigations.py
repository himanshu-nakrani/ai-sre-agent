"""Whoever does not hold the job writes nothing: not evidence, not a report, not even an audit event."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from uuid import UUID

import pytest

from sre_agent.agent.assess import assess
from sre_agent.agent.wording import compose
from sre_agent.db import investigations as worker
from sre_agent.db.incidents import Origin, accept_alert, cancel, investigate_again
from sre_agent.db.investigations import StoredLedger
from sre_agent.db.jobs import Cancelled, Job, LeaseLost
from sre_agent.db.pool import Pool, fetch_all, fetch_one
from sre_agent.db.reports import InvalidCitationError
from sre_agent.db.tenants import add_environment, create_tenant
from sre_agent.domain.alert import Alert
from sre_agent.domain.inventory import Inventory, Service
from sre_agent.domain.model_call import ModelCallRecord
from sre_agent.domain.report import Provenance
from sre_agent.domain.steps import Evidence, Outcome, Step
from tests.claims import SPEC, metric

ALERT = Alert(fingerprint="f", service="web", onset=SPEC.onset, severity="high")
SHOP = Inventory(services=(Service(name="web"),))
STEP = Step(tool="metric_window", args={})
SEEN = Outcome(step=STEP, status="ok", latency_ms=1, observations=metric("web"))
REPORT = compose(assess(ALERT, SHOP, Evidence(), now=SPEC.end), provenance=Provenance(wall_time_ms=1))
MODEL_CALL = ModelCallRecord(
    operation="plan",
    model_id="m",
    model_revision="r",
    served_model="served-r",
    prompt_revision="p",
    status="ok",
    call_key="call-1",
)

WRITES: dict[str, Callable[[Pool, Job], Awaitable[None]]] = {
    "plan": lambda pool, job: StoredLedger(pool, job, "w1").plan([STEP], 1),
    "save": lambda pool, job: StoredLedger(pool, job, "w1").save(0, 1, SEEN),
    "conclude": lambda pool, job: StoredLedger(pool, job, "w1").conclude(REPORT, None),
    "model_call": lambda pool, job: StoredLedger(pool, job, "w1").record_model_call(MODEL_CALL),
    "postpone": lambda pool, job: worker.postpone(pool, job, "w1", delay_seconds=1, error="X"),
    "hand_back": lambda pool, job: worker.hand_back(pool, job, "w1"),
}
ENDS: dict[str, Callable[[Pool, Job], Awaitable[None]]] = {
    "stop": lambda pool, job: worker.stop(pool, job, "w1"),
    "give_up": lambda pool, job: worker.give_up(pool, job, "w1", error="X"),
}


async def begun(pool: Pool) -> tuple[UUID, Job]:
    async with pool.connection() as conn, conn.transaction():
        tenant = await create_tenant(conn, "acme")
        await add_environment(conn, tenant, "shop", adapter="none", config={}, inventory=SHOP)
        origin = Origin(tenant, "test", "trace")
        await accept_alert(conn, origin, "shop", ALERT, received_at=datetime.now(UTC), max_waiting=9)
    job = await worker.begin(pool, "w1", 30)
    assert job is not None
    return tenant, job


async def everything(pool: Pool) -> list[object]:
    async with pool.connection() as conn:
        tables = (
            "incidents", "jobs_outbox", "tool_calls", "observations", "reports", "model_calls", "events"
        )
        return [await fetch_all(conn, f"SELECT * FROM {name} ORDER BY 1, 2") for name in tables]  # type: ignore[arg-type]


@pytest.mark.parametrize("name", [*WRITES, *ENDS])
async def test_a_worker_whose_lease_was_taken_over_changes_nothing(pool: Pool, name: str) -> None:
    _, job = await begun(pool)
    async with pool.connection() as conn:
        await conn.execute("UPDATE jobs_outbox SET lease_until = now() - interval '1 second'")
    assert await worker.begin(pool, "w2", 30) is not None
    before = await everything(pool)
    with pytest.raises(LeaseLost):
        await (WRITES | ENDS)[name](pool, job)
    assert await everything(pool) == before


@pytest.mark.parametrize("name", WRITES)
async def test_a_cancelled_job_accepts_no_more_work(pool: Pool, name: str) -> None:
    tenant, job = await begun(pool)
    async with pool.connection() as conn, conn.transaction():
        await cancel(conn, Origin(tenant, "ann", "trace"), job.incident_id)
    before = await everything(pool)
    with pytest.raises(Cancelled):
        await WRITES[name](pool, job)
    assert await everything(pool) == before
    await worker.stop(pool, job, "w1")
    async with pool.connection() as conn:
        row = await fetch_one(
            conn, "SELECT i.state AS incident, j.state AS job FROM incidents i, jobs_outbox j"
        )
    assert row == {"incident": "cancelled", "job": "cancelled"}


async def test_logical_model_call_is_recorded_only_once(pool: Pool) -> None:
    _, job = await begun(pool)
    ledger = StoredLedger(pool, job, "w1")
    await ledger.record_model_call(MODEL_CALL)
    await ledger.record_model_call(MODEL_CALL)

    async with pool.connection() as conn:
        rows = await fetch_all(conn, "SELECT call_key, served_model FROM model_calls")
        events = await fetch_one(conn, "SELECT count(*) AS n FROM events WHERE type = 'model.called'")
    assert rows == [{"call_key": "call-1", "served_model": "served-r"}]
    assert events == {"n": 1}


async def test_report_citations_must_resolve_in_the_same_investigation(pool: Pool) -> None:
    _, job = await begun(pool)
    invalid = REPORT.model_copy(
        update={"state": "complete", "suspected_service": "web", "evidence_ids": ("ev_9999",)}
    )

    with pytest.raises(InvalidCitationError, match="ev_9999"):
        await StoredLedger(pool, job, "w1").conclude(invalid, None)

    async with pool.connection() as conn:
        assert await fetch_one(conn, "SELECT count(*) AS n FROM reports") == {"n": 0}
        assert await fetch_one(conn, "SELECT state FROM incidents") == {"state": "running"}


async def test_a_second_look_that_learns_less_keeps_what_was_known(pool: Pool) -> None:
    """The first abnormal time survives an investigation that could not see anything."""
    _, job = await begun(pool)
    await StoredLedger(pool, job, "w1").conclude(REPORT, SPEC.onset)
    async with pool.connection() as conn, conn.transaction():
        await investigate_again(conn, Origin(job.tenant_id, "ann", "trace"), job.incident_id)
    again = await worker.begin(pool, "w1", 30)
    assert again is not None
    await StoredLedger(pool, again, "w1").conclude(REPORT, None)
    async with pool.connection() as conn:
        row = await fetch_one(conn, "SELECT first_abnormal_at FROM incidents")
    assert row == {"first_abnormal_at": datetime.fromtimestamp(SPEC.onset, UTC)}
