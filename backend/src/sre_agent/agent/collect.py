"""Deterministic evidence collection (SPEC §8.4). A plan is data; this is the only code that acts on it."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Mapping
from typing import Any, Literal, Protocol

from sre_agent.domain.inventory import Inventory
from sre_agent.domain.steps import SOURCE_OF, Outcome, Step
from sre_agent.domain.windows import WindowSpec
from sre_agent.evidence.observe import observe
from sre_agent.tools.redact import is_redacted
from sre_agent.tools.results import ToolResult, TraceSample
from sre_agent.tools.service import ToolError

log = logging.getLogger(__name__)

TOOL_TIMEOUT_S = 10.0
OUT_OF_TIME = "time_budget"  # the investigation's limit, not the tool's
_REFUSALS = frozenset({"unknown_tool", "invalid_arguments", "service_not_in_inventory"})


class ToolClient(Protocol):
    """Whatever carries a call to the tools. Raises ``ToolError`` when there is no answer."""

    async def call(self, tool: str, args: Mapping[str, Any]) -> ToolResult: ...


def default_steps(spec: WindowSpec, inventory: Inventory) -> list[Step]:
    """Every source, about every service, once. What an invalid plan falls back to."""
    args = {
        "services": list(inventory.names),
        "start": spec.start,
        "end": spec.end,
        "step_seconds": spec.step,
    }
    return [Step(tool=tool, args=args) for tool in SOURCE_OF]


async def run_step(
    client: ToolClient, step: Step, spec: WindowSpec, *, timeout_s: float, time_left_s: float = math.inf
) -> Outcome:
    """Run one call. Whatever goes wrong becomes part of the record instead of ending the investigation."""
    began = time.monotonic()

    def failed(
        status: Literal["error", "timeout", "rejected"], code: str, message: str, retry: bool
    ) -> Outcome:
        return Outcome(
            step=step,
            status=status,
            latency_ms=_since(began),
            error_code=code,
            message=message,
            retryable=retry,
        )

    if time_left_s <= 0:
        return failed("timeout", OUT_OF_TIME, "the investigation had no time left for this call", False)
    try:
        async with asyncio.timeout(min(timeout_s, time_left_s)):
            result = await client.call(step.tool, step.args)
        observations = await asyncio.to_thread(observe, result, spec)
    except TimeoutError:
        if time_left_s < timeout_s:
            return failed("timeout", OUT_OF_TIME, "the investigation ran out of time during this call", False)
        return failed("timeout", "timeout", f"no answer within {timeout_s:g} s", True)
    except ToolError as e:
        return failed("rejected" if e.code in _REFUSALS else "error", e.code, str(e), e.retryable)
    except Exception as e:
        log.exception("tool %s failed", step.tool)
        return failed("error", "internal_error", f"the tool failed ({type(e).__name__})", False)
    return Outcome(
        step=step,
        status="ok",
        latency_ms=_since(began),
        observations=[
            o.model_copy(update={"redacted": True}) if is_redacted((o.summary, o.data)) else o
            for o in observations
        ],
        data_until=result.data_until,
        sample=result.model_dump_json() if isinstance(result, TraceSample) else None,
    )


def _since(began: float) -> int:
    return round((time.monotonic() - began) * 1000)
