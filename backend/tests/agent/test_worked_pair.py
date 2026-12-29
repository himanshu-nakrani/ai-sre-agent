"""SPEC §3.2: two failures that look the same from the storefront, told apart from telemetry alone."""

from __future__ import annotations

from pathlib import Path

import pytest

from sre_agent.agent.assess import assess
from sre_agent.agent.collect import default_steps, run_step
from sre_agent.agent.wording import compose
from sre_agent.domain.report import Provenance, Report
from sre_agent.domain.steps import Call, Evidence
from sre_agent.telemetry.replay import load_case
from sre_agent.tools.service import ToolService
from tests.claims import numbered
from tests.shop import Fault, write_shop


async def investigate(folder: Path) -> tuple[Report, Evidence]:
    case = load_case(folder)
    tools, spec = ToolService(case.inventory, case.backend), case.alert.window
    outcomes = [await run_step(tools, s, spec, timeout_s=10) for s in default_steps(spec, case.inventory)]
    evidence = Evidence(
        calls=tuple(
            Call(o.step.tool, 1, o.step.args, o.status, o.error_code, o.data_until) for o in outcomes
        ),
        observations=numbered([o for outcome in outcomes for o in outcome.observations]),
    )
    found = assess(case.alert, case.inventory, evidence, now=spec.end + 3600)
    return compose(found, provenance=Provenance(wall_time_ms=1)), evidence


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
    report, evidence = await investigate(write_shop(tmp_path / "case", fault))
    assert (report.state, report.suspected_service, report.failure_mode) == ("complete", "payment", mode)
    assert says in report.hypothesis
    signals = {o.signal for o in evidence.observations if o.evidence_id in report.evidence_ids}
    if fault == "payment_unreachable":
        assert "payment cannot be reached" in report.hypothesis
        assert "inconclusive" in report.hypothesis, "missing server spans are named, never used as proof"
        assert {"call_errors", "address_mismatch"} <= signals
    else:
        assert {"own_errors", "error_logs"} <= signals


async def test_a_healthy_shop_blames_nobody(tmp_path: Path) -> None:
    report, _ = await investigate(write_shop(tmp_path / "case", None))
    assert (report.state, report.suspected_service) == ("insufficient_evidence", None)
