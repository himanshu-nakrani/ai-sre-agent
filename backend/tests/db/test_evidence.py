"""Evidence survives storage unchanged, once, and in an order that never depends on luck (SRE-07 AC1)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

from sre_agent.agent.collect import default_steps, run_step
from sre_agent.db import jobs
from sre_agent.db.evidence import load_evidence, save_step, stored_steps
from sre_agent.db.incidents import Origin, accept_alert, investigate_again
from sre_agent.db.pool import Conn, Pool, fetch_all
from sre_agent.db.read import read_incident
from sre_agent.db.tenants import add_environment, create_tenant
from sre_agent.domain.alert import Alert
from sre_agent.domain.inventory import Inventory, Service
from sre_agent.domain.observation import Observation
from sre_agent.domain.steps import Outcome, Step
from sre_agent.telemetry.replay import load_case
from sre_agent.tools.service import ToolService
from tests.claims import SPEC, metric, obs
from tests.shop import write_shop

ALERT = Alert(fingerprint="f", service="web", onset=SPEC.onset, severity="high")


@pytest.fixture
async def conn(pool: Pool) -> AsyncIterator[Conn]:
    async with pool.connection() as opened:
        yield opened


@pytest.fixture
async def job(conn: Conn) -> jobs.Job:
    tenant = await create_tenant(conn, "acme")
    shop = Inventory(services=(Service(name="web"),))
    await add_environment(conn, tenant, "shop", adapter="none", config={}, inventory=shop)
    return await claimed(conn, tenant)


async def claimed(conn: Conn, tenant: UUID, incident: UUID | None = None) -> jobs.Job:
    origin = Origin(tenant, "test", "trace")
    async with conn.transaction():
        if incident is None:
            received = datetime.now(UTC)
            await accept_alert(conn, origin, "shop", ALERT, received_at=received, max_waiting=9)
        else:
            await investigate_again(conn, origin, incident)
    job = await jobs.claim(conn, "w", 30)
    assert job is not None
    return job


def answered(*observations: Observation, tool: str = "metric_window") -> Outcome:
    step = Step(tool=tool, args={"services": ["web"]}, reason="to find out")
    return Outcome(step=step, status="ok", latency_ms=7, observations=list(observations), data_until=SPEC.end)


async def ids(conn: Conn, job: jobs.Job) -> list[str | None]:
    return [o.evidence_id for o in (await load_evidence(conn, job)).observations]


async def test_real_evidence_comes_back_as_it_went_in(conn: Conn, job: jobs.Job, tmp_path: Path) -> None:
    case = load_case(write_shop(tmp_path / "case"))
    tools, spec = ToolService(case.inventory, case.backend), case.alert.window
    outcomes = [await run_step(tools, s, spec, timeout_s=10) for s in default_steps(spec, case.inventory)]
    for n, outcome in enumerate(outcomes):
        await save_step(conn, job, n, 1, outcome)

    evidence = await load_evidence(conn, job)
    sent = [o for outcome in outcomes for o in outcome.observations]
    assert len(sent) > 30
    assert [o.model_copy(update={"evidence_id": None}) for o in evidence.observations] == sent
    assert [o.evidence_id for o in evidence.observations][:2] == ["ev_0001", "ev_0002"]
    assert [(c.tool, c.status, c.data_until) for c in evidence.calls] == [
        (o.step.tool, "ok", o.data_until) for o in outcomes
    ]
    assert evidence.calls[0].args == outcomes[0].step.args


async def test_a_step_is_stored_once(conn: Conn, job: jobs.Job) -> None:
    outcome = answered(*metric("web"))
    assert await save_step(conn, job, 0, 1, outcome) == 4
    assert await save_step(conn, job, 0, 1, outcome) is None
    assert await stored_steps(conn, job) == {0}
    assert await ids(conn, job) == ["ev_0001", "ev_0002", "ev_0003", "ev_0004"]


async def test_two_calls_with_the_same_answer_leave_one_observation(conn: Conn, job: jobs.Job) -> None:
    both = [*metric("web"), *metric("cart")]
    await save_step(conn, job, 0, 1, answered(*metric("web")))
    assert await save_step(conn, job, 1, 1, answered(*both)) == 4
    assert await save_step(conn, job, 2, 2, answered(*both)) == 0, "a second look that sees the same"


async def test_within_a_round_the_first_answer_stands(conn: Conn, job: jobs.Job) -> None:
    before, after = obs("metric", "cpu", "web", "healthy"), obs("metric", "cpu", "web", "deviating")
    await save_step(conn, job, 0, 1, answered(before))
    assert await save_step(conn, job, 1, 1, answered(after)) == 0
    assert await save_step(conn, job, 2, 1, answered(after, before)) == 0


async def test_a_second_round_that_sees_more_replaces_the_first_answer(conn: Conn, job: jobs.Job) -> None:
    before, after = obs("metric", "cpu", "web", "insufficient"), obs("metric", "cpu", "web", "deviating")
    await save_step(conn, job, 0, 1, answered(before, obs("metric", "memory", "web", "healthy")))
    await save_step(conn, job, 1, 2, answered(after))
    found = {o.signal: o.verdict for o in (await load_evidence(conn, job)).observations}
    assert found == {"cpu": "deviating", "memory": "healthy"}
    kept = await fetch_all(conn, "SELECT verdict FROM observations WHERE signal = 'cpu' ORDER BY evidence_id")
    assert [row["verdict"] for row in kept] == ["insufficient", "deviating"], "the audit trail has both"


async def test_another_investigation_collects_its_own_evidence(conn: Conn, job: jobs.Job) -> None:
    await save_step(conn, job, 0, 1, answered(*metric("web")))
    await jobs.finish(conn, job, "succeeded")
    await conn.execute("UPDATE incidents SET state = 'succeeded'")
    again = await claimed(conn, job.tenant_id, job.incident_id)
    assert again.ordinal == 2
    assert await save_step(conn, again, 0, 1, answered(*metric("web"))) == 4
    assert await ids(conn, job) == ["ev_0001", "ev_0002", "ev_0003", "ev_0004"]
    assert await ids(conn, again) == ["ev_0005", "ev_0006", "ev_0007", "ev_0008"], "ids are never reused"

    shown = await read_incident(conn, job.tenant_id, job.incident_id)
    assert shown is not None
    assert shown["report"] is None
    assert [o["evidence_id"] for o in shown["observations"]] == [
        "ev_0001",
        "ev_0002",
        "ev_0003",
        "ev_0004",
        "ev_0005",
        "ev_0006",
        "ev_0007",
        "ev_0008",
    ]
    assert [call["seq"] for call in shown["tool_calls"]] == [1, 2]


async def test_evidence_is_read_in_the_order_it_was_numbered(conn: Conn, job: jobs.Job) -> None:
    await conn.execute("UPDATE incidents SET evidence_seq = 9998")
    await save_step(conn, job, 0, 1, answered(*metric("web")))
    numbered = ["ev_9999", "ev_10000", "ev_10001", "ev_10002"]
    assert await ids(conn, job) == numbered
    shown = await read_incident(conn, job.tenant_id, job.incident_id)
    assert shown is not None
    assert [o["evidence_id"] for o in shown["observations"]] == numbered


async def test_a_failed_call_is_stored_with_its_reason(conn: Conn, job: jobs.Job) -> None:
    step = Step(tool="search_logs", args={"services": ["web"]})
    down = Outcome(step=step, status="error", latency_ms=3, error_code="source_unavailable", message="down")
    assert await save_step(conn, job, 0, 1, down) == 0
    [call] = (await load_evidence(conn, job)).calls
    assert (call.tool, call.status, call.error_code) == ("search_logs", "error", "source_unavailable")


async def test_a_nul_character_in_a_log_line_does_not_stop_the_investigation(
    conn: Conn, job: jobs.Job
) -> None:
    line = obs("log", "error_logs", "web", "deviating", templates=[{"example": "bad\x00bytes"}])
    outcome = answered(line.model_copy(update={"summary": "web wrote bad\x00bytes"}))
    outcome = outcome.model_copy(update={"step": Step(tool="search_logs", args={"query": "a\x00b"})})
    await save_step(conn, job, 0, 1, outcome)
    [stored] = (await load_evidence(conn, job)).observations
    assert stored.summary == "web wrote badbytes"
    assert stored.data["templates"] == [{"example": "badbytes"}]
