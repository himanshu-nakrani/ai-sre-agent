"""A worker process that kills itself at a chosen point: ``python -m tests.worker.crashing_worker DSN POINT``.

SIGKILL cannot be caught, so nothing gets a chance to tidy up. That is what a crashed machine looks like.
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any

from sre_agent.agent.collect import ToolClient
from sre_agent.db import investigations
from sre_agent.db.investigations import StoredLedger
from sre_agent.db.tenants import Environment
from sre_agent.domain.report import Report
from sre_agent.domain.steps import Outcome
from sre_agent.settings import Settings
from sre_agent.tools.results import ToolResult
from sre_agent.worker.main import Worker, open_tools

LEASE_S = 1.0
POINTS = (
    "before_the_plan",
    "after_the_plan",
    "during_a_call",
    "after_one_result",
    "after_all_results",
    "inside_the_report_transaction",
    "after_the_report",
)


def die() -> None:
    os.kill(os.getpid(), signal.SIGKILL)


def arm(point: str) -> Any:
    """Patch the ledger so that this process dies at ``point``. Returns how to open the tools."""
    plan, save, conclude = StoredLedger.plan, StoredLedger.save, StoredLedger.conclude

    async def dying_plan(self: StoredLedger, steps: Any, round: int) -> None:
        if point == "before_the_plan":
            die()
        await plan(self, steps, round)
        if point == "after_the_plan":
            die()

    async def dying_save(self: StoredLedger, step: int, round: int, outcome: Outcome) -> None:
        await save(self, step, round, outcome)
        if point == "after_one_result":
            die()

    async def dying_conclude(self: StoredLedger, report: Report, first_abnormal: int | None) -> None:
        if point == "after_all_results":
            die()
        await conclude(self, report, first_abnormal)
        if point == "after_the_report":
            die()

    async def dying_state(*_: Any) -> None:
        die()  # the report row is written, and nothing is committed

    StoredLedger.plan = dying_plan  # type: ignore[method-assign]
    StoredLedger.save = dying_save  # type: ignore[method-assign]
    StoredLedger.conclude = dying_conclude  # type: ignore[method-assign]
    if point == "inside_the_report_transaction":
        investigations.jobs.finish = dying_state  # type: ignore[assignment]

    @asynccontextmanager
    async def dying_tools(environment: Environment) -> AsyncIterator[ToolClient]:
        async with open_tools(environment) as real:

            class Client:
                async def call(self, tool: str, args: Mapping[str, Any]) -> ToolResult:
                    if point == "during_a_call" and tool == "search_logs":
                        die()
                    return await real.call(tool, args)

            yield Client()

    return dying_tools


if __name__ == "__main__":
    dsn, point = sys.argv[1:]
    assert point in POINTS
    settings = Settings(database_url=dsn, poll_seconds=0.05, lease_seconds=LEASE_S)
    asyncio.run(Worker(settings, open_tools=arm(point), name="doomed").run())
