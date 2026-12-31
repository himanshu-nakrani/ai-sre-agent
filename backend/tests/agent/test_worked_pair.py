"""SPEC §3.2: two failures that look the same from the storefront, told apart from telemetry alone."""

from __future__ import annotations

from pathlib import Path

import pytest

from sre_agent.agent.assess import assess
from sre_agent.agent.collect import default_steps, run_step
from sre_agent.agent.wording import compose
from sre_agent.domain.alert import Alert
from sre_agent.domain.inventory import Inventory
from sre_agent.domain.report import Provenance, Report
from sre_agent.domain.steps import Call, Evidence
from sre_agent.telemetry.backend import TelemetryBackend
from sre_agent.telemetry.live import OtelDemoSettings, open_otel_demo
from sre_agent.telemetry.replay import load_case
from sre_agent.tools.service import ToolService
from tests.claims import numbered
from tests.shop import CARD_NETWORK, Fault, write_shop
from tests.telemetry.live import demo


async def investigate(
    alert: Alert, inventory: Inventory, backend: TelemetryBackend, *, now: int
) -> tuple[Report, Evidence]:
    tools, spec = ToolService(inventory, backend), alert.window
    outcomes = [await run_step(tools, s, spec, timeout_s=10) for s in default_steps(spec, inventory)]
    evidence = Evidence(
        calls=tuple(
            Call(o.step.tool, 1, o.step.args, o.status, o.error_code, o.data_until) for o in outcomes
        ),
        observations=numbered([o for outcome in outcomes for o in outcome.observations]),
    )
    found = assess(alert, inventory, evidence, now=now)
    return compose(found, provenance=Provenance(wall_time_ms=1)), evidence


async def replayed(folder: Path) -> tuple[Report, Evidence]:
    case = load_case(folder)
    return await investigate(case.alert, case.inventory, case.backend, now=case.alert.window.end + 3600)


@pytest.mark.parametrize(
    ("fault", "mode", "says"),
    [
        ("payment_errors", "application_error", "Invalid token"),
        ("payment_unreachable", "connectivity", "nowhere:50051"),
    ],
)
async def test_each_fault_gets_its_own_explanation(
    tmp_path: Path, fault: Fault, mode: str, says: str
) -> None:
    report, evidence = await replayed(write_shop(tmp_path / "case", fault))
    assert (report.state, report.suspected_service, report.failure_mode) == ("complete", "payment", mode)
    assert says in report.hypothesis
    signals = {o.signal for o in evidence.observations if o.evidence_id in report.evidence_ids}
    if fault == "payment_unreachable":
        assert "payment cannot be reached" in report.hypothesis
        assert "inconclusive" in report.hypothesis, "missing server spans are named, never used as proof"
        assert {"call_errors", "address_mismatch"} <= signals
    else:
        assert {"own_errors", "error_logs"} <= signals


async def test_a_host_outside_the_inventory_is_reported_and_never_the_suspect(tmp_path: Path) -> None:
    """SPEC §10: a hypothesis names approved services only. The reader still learns where to look."""
    folder = write_shop(tmp_path / "case", "card_network")
    report, evidence = await replayed(folder)
    assert (report.suspected_service, report.failure_mode) == ("payment", "application_error")
    case = load_case(folder)
    assert {c.service for c in report.candidates} <= set(case.inventory.names)
    assert f"payment calls to {CARD_NETWORK}, which is not in the inventory" in report.hypothesis
    cited = {o.signal for o in evidence.observations if o.evidence_id in report.evidence_ids}
    assert "outside_calls" in cited

    check = report.next_check
    assert check is not None
    assert (check.tool, check.args["services"], check.args["query"]) == (
        "search_logs",
        ["payment"],
        CARD_NETWORK,
    )
    await ToolService(case.inventory, case.backend).call(check.tool, check.args)


async def test_a_healthy_shop_blames_nobody(tmp_path: Path) -> None:
    report, _ = await replayed(write_shop(tmp_path / "case", None))
    assert (report.state, report.suspected_service) == ("insufficient_evidence", None)


@pytest.mark.parametrize("cluster", [False, True])
@pytest.mark.parametrize("late", [90, 3600])
@pytest.mark.parametrize(
    ("fault", "mode", "says"),
    [
        ("paymentFailure", "application_error", "Invalid token"),
        ("paymentUnreachable", "connectivity", "payment cannot be reached"),
    ],
)
async def test_the_live_shop_tells_the_two_apart(
    fault: demo.Fault, mode: str, says: str, late: int, cluster: bool
) -> None:
    """Straight after the alert, and an hour later."""
    now = demo.ALERT.onset + late
    shop = demo.Demo(fault, cluster=cluster)
    settings = OtelDemoSettings.model_validate(shop.config)
    async with open_otel_demo(settings, demo.INVENTORY, transport=shop.transport, clock=lambda: now) as live:
        report, _ = await investigate(demo.ALERT, demo.INVENTORY, live, now=now)

    assert (report.state, report.suspected_service, report.failure_mode) == ("complete", "payment", mode)
    assert says in report.hypothesis
