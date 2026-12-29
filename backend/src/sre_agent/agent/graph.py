"""The investigation as a graph (SPEC §5.3): plan, collect, conclude.

The graph decides what comes next and where a restart resumes. What the tools show goes to the ledger at once.
A checkpoint therefore holds only the plan, and a killed worker loses no more than the calls still running.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.runtime import Runtime

from sre_agent.agent.assess import assess
from sre_agent.agent.collect import OUT_OF_TIME, ToolClient, default_steps, run_step
from sre_agent.agent.wording import compose
from sre_agent.domain.alert import Alert
from sre_agent.domain.inventory import Inventory
from sre_agent.domain.report import CutShort, Provenance, Report, ToolFailure
from sre_agent.domain.steps import Evidence, Outcome, Step


class Ledger(Protocol):
    """Where an investigation keeps its record. Writes are refused once it belongs to another worker."""

    async def plan(self, steps: Sequence[Step], round: int) -> None: ...

    async def stored_steps(self) -> set[int]: ...

    async def save(self, step: int, round: int, outcome: Outcome) -> None: ...

    async def evidence(self) -> Evidence: ...

    async def conclude(self, report: Report, first_abnormal: int | None) -> None: ...


@dataclass(frozen=True, slots=True)
class Investigation:
    """What one attempt works with. None of it is checkpointed."""

    alert: Alert
    inventory: Inventory
    tools: ToolClient
    ledger: Ledger
    started: float  # epoch seconds of the first attempt
    deadline: float  # on the monotonic clock, for this attempt
    tool_timeout_s: float


class State(TypedDict):
    rounds: list[list[dict[str, Any]]]  # the steps of each round, as JSON


Graph = CompiledStateGraph[State, Investigation, State, State]


def build_graph(saver: BaseCheckpointSaver[Any] | None = None) -> Graph:
    graph = StateGraph(State, context_schema=Investigation)
    graph.add_node("plan", _plan)
    graph.add_node("collect", _collect)
    graph.add_node("conclude", _conclude)
    graph.add_edge(START, "plan")
    graph.add_edge("plan", "collect")
    graph.add_edge("collect", "conclude")
    graph.add_edge("conclude", END)
    return graph.compile(checkpointer=saver)


async def investigate(graph: Graph, work: Investigation, thread: str) -> None:
    """Start the investigation, or go on from the last checkpoint of the same thread."""
    config: Any = {"configurable": {"thread_id": thread}}
    begun = await graph.aget_state(config)
    fresh: State | None = None if begun.next else {"rounds": []}
    await graph.ainvoke(fresh, config, context=work, durability="sync")


async def _plan(state: State, runtime: Runtime[Investigation]) -> State:
    work = runtime.context
    steps = default_steps(work.alert.window, work.inventory)
    await work.ledger.plan(steps, 1)
    return {"rounds": [[step.model_dump(mode="json") for step in steps]]}


async def _collect(state: State, runtime: Runtime[Investigation]) -> None:
    *earlier, latest = state["rounds"]
    first = sum(len(steps) for steps in earlier)
    steps = {n: Step.model_validate(step) for n, step in enumerate(latest, first)}
    await collect(runtime.context, steps, round=len(state["rounds"]))


async def _conclude(state: State, runtime: Runtime[Investigation]) -> None:
    await conclude(runtime.context)


async def collect(work: Investigation, steps: Mapping[int, Step], *, round: int) -> None:
    """Run every step that is not stored yet, all at once, and store the answers in the order of the plan.

    That order gives each observation the same evidence id on every run, interrupted or not.
    """
    stored = await work.ledger.stored_steps()
    left = work.deadline - time.monotonic()
    running = {
        n: asyncio.create_task(
            run_step(work.tools, step, work.alert.window, timeout_s=work.tool_timeout_s, time_left_s=left)
        )
        for n, step in steps.items()
        if n not in stored
    }
    try:
        for n, call in running.items():
            await work.ledger.save(n, round, await call)
    finally:
        for call in running.values():
            call.cancel()
        await asyncio.gather(*running.values(), return_exceptions=True)


async def conclude(work: Investigation, *, cut_short: CutShort | None = None) -> None:
    """Write the report from what the ledger holds. Also the way out when the graph cannot finish."""
    evidence = await work.ledger.evidence()
    failures = tuple(
        ToolFailure(tool=c.tool, code=c.error_code or c.status) for c in evidence.calls if c.status != "ok"
    )
    if any(f.code == OUT_OF_TIME for f in failures):
        cut_short = cut_short or "time_budget"
    now = time.time()
    found = assess(work.alert, work.inventory, evidence, now=int(now))
    made = Provenance(wall_time_ms=max(0, round((now - work.started) * 1000)), tool_failures=failures)
    await work.ledger.conclude(compose(found, provenance=made, cut_short=cut_short), found.first_abnormal)
