"""Structured, code-validated model plans within the deterministic collection grid."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from sre_agent.domain.alert import Alert
from sre_agent.domain.inventory import Inventory
from sre_agent.domain.model_call import ModelCallRecord
from sre_agent.domain.report import NextCheck
from sre_agent.domain.steps import Step
from sre_agent.domain.windows import WindowSpec
from sre_agent.model.execute import RecordCall, execute
from sre_agent.model.types import ModelClient, ModelRequest
from sre_agent.tools.arguments import Signal
from sre_agent.tools.redact import redact
from sre_agent.tools.service import TOOLS

PlanTool = Literal["metric_window", "trace_sample", "search_logs", "list_changes"]
_PRINTABLE = r"^[^\x00-\x1f\x7f]+$"

PLAN_SYSTEM = """You plan read-only incident evidence collection.
The four default collectors always run.
Suggest at most two additional focused checks. Use only approved services and the exact comparison
window supplied. Metric, trace, and log calls must use that grid exactly; change calls may look back
up to seven days.
Use signals only for metric_window and literal query words only for search_logs. Never request remediation.
Return only the structured plan."""
PLAN_REVISION = "plan-v1-" + hashlib.sha256(PLAN_SYSTEM.encode()).hexdigest()[:12]


class PlannedCheck(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tool: PlanTool
    services: tuple[str, ...] = Field(min_length=1, max_length=50)
    start: int = Field(ge=0)
    end: int = Field(ge=0)
    step_seconds: int = Field(default=60, ge=10, le=600)
    signals: tuple[Signal, ...] | None = None
    query: str | None = Field(default=None, min_length=1, max_length=200, pattern=_PRINTABLE)
    reason: str = Field(min_length=1, max_length=200, pattern=_PRINTABLE)


class InvestigationPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    checks: tuple[PlannedCheck, ...] = Field(default=(), max_length=2)


async def focused_plan(
    model: ModelClient,
    alert: Alert,
    inventory: Inventory,
    record: RecordCall,
    *,
    history: Sequence[ModelCallRecord] = (),
) -> list[Step]:
    """Return semantic-valid focused steps, or none when the model plan is unusable."""
    if any(entry.operation == "plan" for entry in history):
        return []
    spec = alert.window
    context = {
        "alert": {
            "fingerprint": redact(alert.fingerprint),
            "service": alert.service,
            "onset": alert.onset,
            "severity": alert.severity,
            "affected_route": None if alert.affected_route is None else redact(alert.affected_route),
            "window_seconds": alert.window_seconds,
        },
        "comparison_window": {"start": spec.start, "end": spec.end, "step_seconds": spec.step},
        "approved_services": list(inventory.names),
        "default_tools": list(TOOLS),
        "maximum_focused_checks": 2,
    }
    request = ModelRequest(
        operation="plan",
        system=PLAN_SYSTEM,
        prompt=json.dumps(context, separators=(",", ":")),
        prompt_revision=PLAN_REVISION,
        response_format=InvestigationPlan,
        max_tokens=1_024,
    )
    result = await execute(model, request, history=history)
    if result.duplicate:
        return []
    provenance = result.record
    steps: list[Step] = []
    if result.value is not None:
        try:
            steps = validate_plan(result.value, spec, inventory)
        except (ValueError, ValidationError):
            provenance = provenance.model_copy(update={"status": "invalid", "error_code": "invalid_plan"})
    await record(provenance)
    return steps


def validate_plan(plan: InvestigationPlan, spec: WindowSpec, inventory: Inventory) -> list[Step]:
    """Bind every model-supplied argument in code before it can reach a tool."""
    steps = []
    for check in plan.checks:
        services = tuple(_service(inventory, name) for name in check.services)
        args: dict[str, object] = {
            "services": services,
            "start": check.start,
            "end": check.end,
            "step_seconds": check.step_seconds,
        }
        if check.tool == "metric_window" and check.signals is not None:
            args["signals"] = check.signals
        elif check.signals is not None:
            raise ValueError("signals are only valid for metric_window")
        if check.tool == "search_logs" and check.query is not None:
            args["query"] = check.query
        elif check.query is not None:
            raise ValueError("query is only valid for search_logs")
        parsed = TOOLS[check.tool].arguments.model_validate(args)
        if check.tool != "list_changes" and (check.start, check.end, check.step_seconds) != (
            spec.start,
            spec.end,
            spec.step,
        ):
            raise ValueError("focused observations must use the comparison grid")
        if check.tool == "list_changes" and (check.end != spec.end or check.start < spec.start - 7 * 86400):
            raise ValueError("change lookback is outside the permitted incident window")
        steps.append(
            Step(
                tool=check.tool,
                args=parsed.model_dump(mode="json"),
                reason=check.reason,
            )
        )
    return steps


def step_from_next_check(check: NextCheck, spec: WindowSpec, inventory: Inventory) -> Step | None:
    """Execute a named next check only when it can produce valid observations on the registered grid."""
    try:
        args = dict(check.args)
        args["services"] = tuple(_service(inventory, name) for name in args["services"])
        parsed = TOOLS[check.tool].arguments.model_validate(args)
        if check.tool != "list_changes" and (
            parsed.start,
            parsed.end,
            parsed.step_seconds,
        ) != (spec.start, spec.end, spec.step):
            return None
        return Step(tool=check.tool, args=parsed.model_dump(mode="json"), reason=check.query[:500])
    except (KeyError, TypeError, ValueError, ValidationError):
        return None


def _service(inventory: Inventory, name: str) -> str:
    resolved = inventory.resolve(name)
    if resolved is None:
        raise ValueError("model named a service outside the inventory")
    return resolved
