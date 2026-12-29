"""Runs an arm over the blind cases of a split. Never opens the sealed key."""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType

from sre_agent.agent.collect import TOOL_TIMEOUT_S, default_steps, run_step
from sre_agent.domain.observation import Observation
from sre_agent.domain.ranking import rank
from sre_agent.domain.windows import WindowSpec
from sre_agent.evals.guard import Guard
from sre_agent.evals.predictions import Prediction, RankedService, append_prediction
from sre_agent.evals.split import SplitName
from sre_agent.telemetry.replay import ReplayCase, load_case
from sre_agent.tools.service import ToolService

log = logging.getLogger(__name__)
Arm = Callable[[ReplayCase, str, str], Awaitable[Prediction]]


async def deviation(case: ReplayCase, case_id: str, run_id: str) -> Prediction:
    """Baseline 1 (SPEC §11.3): the default evidence and the ranking of §8.2, with no model."""
    began = time.monotonic()
    spec = WindowSpec(onset=case.alert.onset)
    tools = ToolService(case.inventory, case.backend)
    steps = default_steps(spec, case.inventory)
    evidence: list[Observation] = []
    failed: set[str] = set()
    lost = set()
    for step in steps:
        outcome = await run_step(tools, step, spec, timeout_s=TOOL_TIMEOUT_S)
        evidence += outcome.observations
        if outcome.status != "ok":
            failed.add(step.tool)
            lost.add(outcome.source)
    ranked = rank(evidence, spec, failed_sources=frozenset(lost))
    return Prediction(
        case_id=case_id,
        arm="deviation",
        run_id=run_id,
        state="complete" if ranked else "insufficient_evidence",
        suspected_service=ranked[0].service if ranked else None,
        failure_mode=ranked[0].failure_mode if ranked else None,
        candidates=[
            RankedService(
                service=c.service, score=c.score, terms=asdict(c.terms), propagated_from=c.propagated_from
            )
            for c in ranked
        ],
        failed_sources=sorted(failed),
        tool_calls=len(steps),
        wall_ms=round((time.monotonic() - began) * 1000),
    )


ARMS: Mapping[str, Arm] = MappingProxyType({"deviation": deviation})


async def run_split(
    arm: str, split: SplitName, data_dir: Path, *, guard: Guard, reason: str | None = None
) -> Path:
    """Predict every exported case and return the predictions file. A crash on one case is a miss."""
    predict = ARMS[arm]
    folders = sorted(p for p in (data_dir / "blind" / split).iterdir() if p.is_dir() and p.name[0] != ".")
    run_id = guard.open_run(split, arm, reason=reason)
    out = data_dir / "runs" / split / arm / f"{datetime.now(UTC):%Y%m%dT%H%M%S}-{run_id}.jsonl"
    for folder in folders:
        try:
            prediction = await predict(load_case(folder), folder.name, run_id)
        except Exception as e:
            log.exception("case %s failed", folder.name)
            prediction = Prediction(
                case_id=folder.name,
                arm=arm,
                run_id=run_id,
                state="failed",
                suspected_service=None,
                wall_ms=0,
                error=type(e).__name__,
            )
        append_prediction(out, prediction)
    guard.close_run(run_id, f"finished {len(folders)} cases")
    return out
