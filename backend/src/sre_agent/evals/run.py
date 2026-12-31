"""Runs an arm over the blind cases of a split. Never opens the sealed key."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Collection, Mapping
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from pathlib import Path

from sre_agent.evals.arms import (
    ARMS,
    AgentAttemptError,
    AgentResources,
    Arm,
    ArmContext,
    EvalConfigError,
    agent,
    deviation,
    open_agent_resources,
    single_model,
)
from sre_agent.evals.guard import Guard, LockedSplitError
from sre_agent.evals.predictions import Prediction, append_prediction
from sre_agent.evals.split import SplitName
from sre_agent.model.factory import model_map, model_map_for_client
from sre_agent.model.types import ModelClient
from sre_agent.settings import ModelSettings
from sre_agent.telemetry.replay import load_case

__all__ = [
    "ARMS",
    "ArmContext",
    "EvalConfigError",
    "agent",
    "blind_folders",
    "deviation",
    "run_split",
    "single_model",
]

log = logging.getLogger(__name__)


def blind_folders(
    split: SplitName, data_dir: Path, *, guard: Guard, models: Mapping[str, str]
) -> list[Path]:
    """Check the freeze and complete export, then return label-free blind folders in input order."""
    guard.require(split, models=models)
    folders = sorted(p for p in (data_dir / "blind" / split).glob("*") if p.is_dir() and p.name[0] != ".")
    if split == "locked":
        _check_export(data_dir / "blind" / "locked.json", {p.name for p in folders}, guard.fingerprint())
    if not folders:
        raise FileNotFoundError(f"no exported {split} cases: run `sre-agent eval export` first")
    return folders


async def run_split(
    arm: str,
    split: SplitName,
    data_dir: Path,
    *,
    guard: Guard,
    reason: str | None = None,
    model: ModelClient | None = None,
    model_settings: ModelSettings | None = None,
    database_url: str | None = None,
    concurrency: int = 1,
) -> Path:
    """Predict every exported case and return the predictions file. A crash on one case is a miss."""
    predict: Arm = ARMS[arm]
    _check_config(arm, split, model, model_settings, database_url, concurrency)
    models = {} if arm == "deviation" or model_settings is None else model_map(model_settings)
    folders = blind_folders(split, data_dir, guard=guard, models=models)
    run_id = guard.open_run(split, arm, models=models, reason=reason)
    out = data_dir / "runs" / split / arm / f"{datetime.now(UTC):%Y%m%dT%H%M%S}-{run_id}.jsonl"
    completed = 0
    try:
        async with AsyncExitStack() as stack:
            resources: AgentResources | None = None
            if arm == "agent":
                assert database_url is not None  # checked before the run ledger was opened
                resources = await stack.enter_async_context(open_agent_resources(database_url, concurrency))
            semaphore = asyncio.Semaphore(concurrency)

            async def run_case(folder: Path) -> Prediction:
                began = time.monotonic()  # includes semaphore queue wait and case loading
                try:
                    async with semaphore:
                        context = ArmContext(
                            case=load_case(folder),
                            case_id=folder.name,
                            run_id=run_id,
                            model=model,
                            database_url=database_url,
                            concurrency=concurrency,
                            resources=resources,
                        )
                        prediction = await predict(context)
                except AgentAttemptError as error:
                    log.exception("case %s failed", folder.name)
                    prediction = error.prediction
                except Exception as error:
                    log.exception("case %s failed", folder.name)
                    prediction = Prediction(
                        case_id=folder.name,
                        arm=arm,
                        run_id=run_id,
                        state="failed",
                        suspected_service=None,
                        concurrency=concurrency,
                        wall_ms=0,
                        error=type(error).__name__,
                    )
                return prediction.model_copy(
                    update={"wall_ms": _elapsed(began), "concurrency": concurrency}
                )

            predictions = await asyncio.gather(*(run_case(folder) for folder in folders))
            for prediction in predictions:  # gather retains input order even when calls finish out of order
                append_prediction(out, prediction)
                completed += 1
        return out
    finally:
        outcome = (
            f"finished {completed} cases"
            if completed == len(folders)
            else f"stopped after {completed} of {len(folders)} cases"
        )
        guard.close_run(run_id, outcome)


def _check_config(
    arm: str,
    split: SplitName,
    model: ModelClient | None,
    model_settings: ModelSettings | None,
    database_url: str | None,
    concurrency: int,
) -> None:
    if not 1 <= concurrency <= 20:
        raise EvalConfigError("concurrency must be between 1 and 20")
    if arm in ("single_model", "agent") and model is None:
        raise EvalConfigError(f"{arm} requires a configured model")
    if arm == "agent" and not database_url:
        raise EvalConfigError("agent requires database_url or SRE_DATABASE_URL")
    if arm not in ("single_model", "agent"):
        return
    if split == "locked" and model_settings is None:
        raise EvalConfigError(f"locked {arm} runs require model_settings for freeze identity")
    if (
        model is not None
        and model_settings is not None
        and model_map(model_settings) != model_map_for_client(model)
    ):
        raise EvalConfigError("model_settings do not match the opened model identity")


def _elapsed(began: float) -> int:
    return max(0, round((time.monotonic() - began) * 1000))


def _check_export(record: Path, found: Collection[str], fingerprint: str) -> None:
    """The locked split is run once, so not on the leftovers of an export that failed or of older code."""
    made = json.loads(record.read_text()) if record.exists() else {"cases": [], "fingerprint": None}
    if set(found) != set(made["cases"]) or made["fingerprint"] != fingerprint:
        raise LockedSplitError("the export is incomplete or older than the freeze: export the split again")
