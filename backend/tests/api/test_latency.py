"""The latency gate uses real API intake and worker reports, not arm-local timing."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from sre_agent.db.tenants import Environment, add_environment
from sre_agent.evals.latency import CaseAlert, measure_latency
from sre_agent.telemetry.replay import load_case
from sre_agent.tools.results import ToolResult
from sre_agent.worker.main import Worker, open_tools
from tests.api.conftest import Api
from tests.shop import write_shop


async def test_five_concurrent_alerts_are_measured_end_to_end(api: Api, tmp_path: Path) -> None:
    case = load_case(write_shop(tmp_path / "case"))
    async with api.pool.connection() as conn, conn.transaction():
        await add_environment(
            conn,
            api.acme.id,
            "replay",
            adapter="replay",
            config={"folder": str(tmp_path / "case")},
            inventory=case.inventory,
        )

    barrier = asyncio.Barrier(5)

    @asynccontextmanager
    async def gated_tools(environment: Environment) -> AsyncIterator[Any]:
        async with open_tools(environment) as real:

            class Client:
                async def call(self, tool: str, args: Mapping[str, Any]) -> ToolResult:
                    if tool == "metric_window":
                        await barrier.wait()
                    return await real.call(tool, args)

            yield Client()

    settings = api.settings.model_copy(update={"poll_seconds": 0.02, "lease_seconds": 5})
    worker = Worker(settings, open_tools=gated_tools, name="latency")
    working = asyncio.create_task(worker.run())
    try:
        report = await asyncio.wait_for(
            measure_latency(
                api.client,
                environment="replay",
                alerts=[CaseAlert(f"case-{number}", case.alert) for number in range(5)],
                api_key=api.acme.keys["commander"],
                concurrency=5,
                timeout_seconds=20,
                poll_seconds=0.02,
                run_id="five-way",
            ),
            timeout=30,
        )
    finally:
        worker.stop()
        await working

    assert (report.submitted, report.accepted, report.succeeded, report.failed) == (5, 5, 5, 0)
    assert report.concurrency == 5
    assert report.p95_ms > 0
    assert report.gate_status == "pass"
    assert report.not_attempted == 0
    assert len({result.incident_id for result in report.results}) == 5
    assert all(result.report_saved for result in report.results)
    assert "not real-world MTTR" in report.render()
    async with api.pool.connection() as conn:
        row = await (await conn.execute("SELECT count(*) AS n FROM reports")).fetchone()
        assert row == {"n": 5}


async def test_intake_failures_stay_in_the_latency_denominator(api: Api, tmp_path: Path) -> None:
    case = load_case(write_shop(tmp_path / "case"))
    invalid = case.alert.model_copy(update={"service": "not-in-inventory"})
    report = await measure_latency(
        api.client,
        environment="lab-shop-1",
        alerts=[CaseAlert("bad", invalid)],
        api_key=api.acme.keys["commander"],
        concurrency=5,
        run_id="bad-intake",
    )
    assert (report.submitted, report.accepted, report.succeeded, report.failed) == (1, 0, 0, 1)
    assert report.results[0].error == "intake_422"
    assert report.intake_failed == 1
    assert report.p95_ms is None
    assert report.gate_status == "fail"
