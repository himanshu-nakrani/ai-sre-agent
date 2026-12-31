"""From a queued alert to a recorded end, whatever the tools, the clock or a person do in between."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from uuid import UUID

import pytest

from sre_agent.agent.graph import Investigation
from sre_agent.db.incidents import Origin, cancel
from sre_agent.db.tenants import Environment
from sre_agent.telemetry.backend import SourceUnavailable
from sre_agent.tools.results import ToolResult
from sre_agent.tools.service import ToolError
from sre_agent.worker import main as worker_main
from tests.telemetry.cases import ONSET
from tests.worker.conftest import Shop

Real = Callable[[], Awaitable[ToolResult]]


async def test_an_alert_becomes_a_report_with_stored_evidence(shop: Shop) -> None:
    """SRE-02, SRE-07 AC2: the report, what it rests on, and what it took."""
    incident = await shop.alert()
    found = await shop.finish(incident)
    report = found["report"]
    assert (found["state"], report["state"], report["suspected_service"]) == (
        "succeeded",
        "complete",
        "payment",
    )
    assert found["first_abnormal_at"] == datetime.fromtimestamp(ONSET - 120, UTC)
    assert set(report["evidence_ids"]) <= {o["evidence_id"] for o in found["observations"]}
    assert [(c["tool"], c["status"]) for c in found["tool_calls"]] == [
        ("metric_window", "ok"),
        ("trace_sample", "ok"),
        ("search_logs", "ok"),
        ("list_changes", "ok"),
    ]
    made = report["provenance"]
    assert 0 < made["wall_time_ms"] < 30_000
    assert (made["tool_failures"], made["model_id"], made["cost_usd"]) == ([], None, 0)


async def test_every_step_is_in_the_audit_trail(shop: Shop) -> None:
    incident = await shop.alert()
    await shop.finish(incident)
    assert await shop.events(incident) == [
        "incident.created",
        "investigation.queued",
        "investigation.started",
        "investigation.planned",
        *["evidence.saved"] * 4,
        "report.saved",
        "investigation.succeeded",
    ]
    rows = await shop.all("SELECT DISTINCT trace_id FROM events")
    assert rows == [{"trace_id": "trace-1"}], "one trace from the alert to the report"
    [planned] = await shop.all("SELECT payload FROM events WHERE type = 'investigation.planned'")
    assert planned["payload"] == {
        "round": 1,
        "tools": ["metric_window", "trace_sample", "search_logs", "list_changes"],
    }


async def test_a_source_that_is_down_is_named_and_the_rest_still_counts(shop: Shop) -> None:
    async def before(tool: str, real: Real) -> ToolResult:
        if tool == "search_logs":
            raise ToolError("source_unavailable", "down", retryable=True)
        return await real()

    shop.tools.before = before
    found = await shop.finish(await shop.alert())
    report = found["report"]
    assert (report["state"], report["suspected_service"]) == ("complete", "payment")
    assert report["failed_sources"] == ["search_logs"]
    assert report["provenance"]["tool_failures"] == [{"tool": "search_logs", "code": "source_unavailable"}]


async def test_an_environment_that_cannot_be_reached_ends_in_an_abstention(shop: Shop) -> None:
    def refuse(environment: Environment) -> object:
        raise SourceUnavailable("no route to the cluster")

    incident = await shop.alert()
    await shop.run(shop.worker(open_tools=refuse), lambda: shop.ended(incident))  # type: ignore[arg-type]
    report = (await shop.read(incident))["report"]
    assert (report["state"], report["suspected_service"]) == ("insufficient_evidence", None)
    assert report["failed_sources"] == ["metric_window", "trace_sample", "search_logs", "list_changes"]
    assert report["next_check"]["tool"] == "metric_window"


async def test_running_out_of_time_still_leaves_a_report(shop: Shop) -> None:
    """SRE-07 AC3: marked partial, with whatever was collected."""

    async def before(tool: str, real: Real) -> ToolResult:
        if tool == "search_logs":
            await asyncio.sleep(60)
        return await real()

    shop.tools.before = before
    found = await shop.finish(await shop.alert(), wall_budget_seconds=1.0)
    report = found["report"]
    assert (found["state"], report["state"], report["cut_short"]) == ("succeeded", "partial", "time_budget")
    assert report["suspected_service"] == "payment"
    assert [c["error_code"] for c in found["tool_calls"]] == [None, None, "time_budget", None]


async def test_a_step_that_hangs_outside_the_tools_is_cut_off_too(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def hang(*_: object, **__: object) -> None:
        await asyncio.sleep(60)

    monkeypatch.setattr(worker_main, "GRACE_S", 0.2)
    monkeypatch.setattr(worker_main, "investigate", hang)
    report = (await shop.finish(await shop.alert(), wall_budget_seconds=0.2))["report"]
    assert (report["state"], report["cut_short"]) == ("insufficient_evidence", "time_budget")


async def test_a_running_investigation_can_be_cancelled(shop: Shop) -> None:
    reached = asyncio.Event()

    async def before(tool: str, real: Real) -> ToolResult:
        reached.set()
        await asyncio.sleep(60)
        return await real()

    shop.tools.before = before
    incident = await shop.alert()

    async def cancel_once_running() -> None:
        await reached.wait()
        async with shop.pool.connection() as conn, conn.transaction():
            assert await cancel(conn, Origin(shop.tenant, "ann", "trace-2"), incident) == "running"

    asking = asyncio.create_task(cancel_once_running())
    found = await shop.finish(incident, lease_seconds=1)
    await asking
    assert (found["state"], found["report"]) == ("cancelled", None)
    assert (await shop.events(incident))[-2:] == ["investigation.cancel_requested", "investigation.cancelled"]


async def test_a_failure_is_retried_later_and_goes_on_from_the_checkpoint(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    real, failures = worker_main.conclude, [RuntimeError("password=hunter2")]
    from sre_agent.agent import graph

    async def flaky(work: Investigation, **options: object) -> None:
        if failures:
            raise failures.pop()
        await real(work, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(graph, "conclude", flaky)
    monkeypatch.setattr(worker_main, "MAX_DELAY_S", 0.1)
    incident = await shop.alert()
    found = await shop.finish(incident)
    assert (found["state"], found["report"]["state"]) == ("succeeded", "complete")
    assert len(shop.tools.called) == 4, "stored evidence is not collected again"
    kinds = await shop.events(incident)
    assert kinds[-5:] == [
        "evidence.saved",
        "investigation.postponed",
        "investigation.resumed",
        "report.saved",
        "investigation.succeeded",
    ]
    written = await shop.all("SELECT payload::text AS text FROM events")
    assert not [row for row in written if "hunter2" in row["text"]], "an error text may hold a secret"


async def test_an_investigation_that_always_fails_ends_with_what_was_stored(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sre_agent.agent import graph

    async def broken(work: Investigation) -> None:
        raise RuntimeError

    monkeypatch.setattr(graph, "conclude", broken)
    monkeypatch.setattr(worker_main, "MAX_DELAY_S", 0.01)
    found = await shop.finish(await shop.alert(), max_attempts=2)
    report = found["report"]
    assert (found["state"], report["state"], report["cut_short"]) == (
        "succeeded",
        "partial",
        "repeated_failures",
    )
    assert report["suspected_service"] == "payment"


async def test_without_even_a_partial_report_it_is_failed(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SPEC §9: ``failed`` only if no report could be produced."""
    from sre_agent.agent import graph

    async def broken(work: Investigation, **_: object) -> None:
        raise RuntimeError

    monkeypatch.setattr(graph, "conclude", broken)
    monkeypatch.setattr(worker_main, "conclude", broken)
    monkeypatch.setattr(worker_main, "MAX_DELAY_S", 0.01)
    incident = await shop.alert()
    found = await shop.finish(incident, max_attempts=2)
    assert (found["state"], found["report"]) == ("failed", None)
    assert (await shop.events(incident))[-1] == "investigation.failed"
    job = await shop.one("SELECT state, attempts, last_error FROM jobs_outbox")
    assert job == {"state": "failed", "attempts": 3, "last_error": "RuntimeError"}


async def test_a_worker_that_is_stopped_hands_its_work_back(shop: Shop) -> None:
    reached = asyncio.Event()

    async def before(tool: str, real: Real) -> ToolResult:
        if tool == "search_logs" and not reached.is_set():
            await wait_for_two()
            reached.set()
            await asyncio.sleep(60)
        return await real()

    async def wait_for_two() -> None:
        while (await shop.one("SELECT count(*) AS n FROM tool_calls"))["n"] < 2:
            await asyncio.sleep(0.01)

    async def was_reached() -> bool:
        return reached.is_set()

    shop.tools.before = before
    incident = await shop.alert()
    await shop.run(shop.worker(name="first"), was_reached)
    assert await shop.one("SELECT state, attempts, lease_owner FROM jobs_outbox") == {
        "state": "waiting",
        "attempts": 0,
        "lease_owner": None,
    }
    assert (await shop.read(incident))["state"] == "waiting"

    shop.tools.called.clear()
    found = await shop.finish(incident, name="second")
    assert sorted(shop.tools.called) == ["list_changes", "search_logs"], "only what was not stored"
    assert (found["report"]["state"], found["report"]["suspected_service"]) == ("complete", "payment")


async def test_several_investigations_run_at_once_but_not_more_than_allowed(shop: Shop) -> None:
    active = most = 0
    together = asyncio.Event()

    async def before(tool: str, real: Real) -> ToolResult:
        nonlocal active, most
        if tool != "metric_window":
            return await real()
        active += 1
        most = max(most, active)
        if active == 3:
            together.set()
        await together.wait()  # the first three wait for each other, however slow the machine is
        await asyncio.sleep(0.02)  # and leave time for a fourth, which must not come
        active -= 1
        return await real()

    shop.tools.before = before
    incidents: list[UUID] = [await shop.alert(f"f{n}") for n in range(7)]

    async def all_ended() -> bool:
        return all([await shop.ended(i) for i in incidents])

    await shop.run(shop.worker(concurrency=3), all_ended)
    assert most == 3
    counts = await shop.one("SELECT count(*) AS n, count(DISTINCT incident_id) AS incidents FROM reports")
    assert counts == {"n": 7, "incidents": 7}


async def test_the_checkpoints_are_gone_once_the_report_is_saved(shop: Shop) -> None:
    incident = await shop.alert()

    async def ended_and_tidy() -> bool:
        return await shop.ended(incident) and await shop.tidy()

    await shop.run(shop.worker(), ended_and_tidy)


async def test_a_worker_waits_for_a_database_that_is_not_there_yet(shop: Shop) -> None:
    worker = shop.worker(database_url="postgresql://nobody@127.0.0.1:1/none")
    working = asyncio.create_task(worker.run())
    await asyncio.sleep(0.2)
    assert not working.done()
    worker.stop()
    await working
