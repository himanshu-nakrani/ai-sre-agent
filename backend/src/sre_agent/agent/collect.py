"""Deterministic evidence collection (SPEC §8.4). A plan is data; this is the only code that acts on it."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from typing import Any, Literal, Protocol

from sre_agent.domain.inventory import Inventory
from sre_agent.domain.steps import SOURCE_OF, Outcome, Step
from sre_agent.domain.windows import WindowSpec
from sre_agent.evidence.observe import observe
from sre_agent.tools.results import ToolResult
from sre_agent.tools.service import ToolError

log = logging.getLogger(__name__)

TOOL_TIMEOUT_S = 10.0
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


async def run_step(client: ToolClient, step: Step, spec: WindowSpec, *, timeout_s: float) -> Outcome:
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

    try:
        async with asyncio.timeout(timeout_s):
            result = await client.call(step.tool, step.args)
        observations = await asyncio.to_thread(observe, result, spec)
    except TimeoutError:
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
        observations=observations,
        data_until=result.data_until,
    )


def _since(began: float) -> int:
    return round((time.monotonic() - began) * 1000)
