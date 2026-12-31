"""The investigation as a durable graph: plan, collect, assess, and conclude.

The graph decides what comes next and where a restart resumes. Tool results and model provenance go to the
ledger at once. A checkpoint holds the planned rounds and the next executable check, never raw evidence.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, NotRequired, Protocol, TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.runtime import Runtime

from sre_agent.agent.assess import assess
from sre_agent.agent.collect import OUT_OF_TIME, ToolClient, default_steps, run_step
from sre_agent.agent.planning import focused_plan, step_from_next_check
from sre_agent.agent.synthesis import synthesize
from sre_agent.agent.wording import compose
from sre_agent.domain.alert import Alert
from sre_agent.domain.inventory import Inventory
from sre_agent.domain.model_call import ModelCallRecord
from sre_agent.domain.report import CutShort, Provenance, Report, ToolFailure
from sre_agent.domain.steps import MAX_CALLS, MAX_ROUNDS, Evidence, Outcome, Step
from sre_agent.model.types import ModelClient


class Ledger(Protocol):
    """Where an investigation keeps its record. Writes are refused once it belongs to another worker."""

    async def plan(self, steps: Sequence[Step], round: int) -> None: ...

    async def stored_steps(self) -> set[int]: ...

    async def save(self, step: int, round: int, outcome: Outcome) -> None: ...

    async def evidence(self) -> Evidence: ...

    async def record_model_call(self, entry: ModelCallRecord) -> None: ...

    async def model_calls(self) -> tuple[ModelCallRecord, ...]: ...

    async def conclude(self, report: Report, first_abnormal: int | None) -> None: ...


@dataclass(frozen=True, slots=True)
class Investigation:
    """What one attempt works with. The provider and ledger are context, not checkpoint state."""

    alert: Alert
    inventory: Inventory
    tools: ToolClient
    ledger: Ledger
    started: float  # epoch seconds of the first attempt
    deadline: float  # on the monotonic clock, for this attempt
    tool_timeout_s: float
    model: ModelClient | None = None


class State(TypedDict):
    rounds: list[list[dict[str, Any]]]  # the steps of each round, as JSON
    next_step: NotRequired[dict[str, Any] | None]  # an executable named check from the last assessment


Graph = CompiledStateGraph[State, Investigation, State, State]


def build_graph(saver: BaseCheckpointSaver[Any] | None = None) -> Graph:
    graph = StateGraph(State, context_schema=Investigation)
    graph.add_node("plan", _plan)
    graph.add_node("collect", _collect)
    graph.add_node("assess", _assess)
    graph.add_node("conclude", _conclude)
    graph.add_edge(START, "plan")
    graph.add_edge("plan", "collect")
    graph.add_edge("collect", "assess")
    graph.add_conditional_edges("assess", _next_node, {"plan": "plan", "conclude": "conclude"})
    graph.add_edge("conclude", END)
    return graph.compile(checkpointer=saver)


async def investigate(graph: Graph, work: Investigation, thread: str) -> None:
    """Start the investigation, or go on from the last checkpoint of the same thread."""
    config: Any = {"configurable": {"thread_id": thread}}
    begun = await graph.aget_state(config)
    fresh: State | None = None if begun.next else {"rounds": [], "next_step": None}
    await graph.ainvoke(fresh, config, context=work, durability="sync")


def _next_node(state: State) -> str:
    planned = sum(len(round_) for round_ in state["rounds"])
    if state.get("next_step") and len(state["rounds"]) < MAX_ROUNDS and planned < MAX_CALLS:
        return "plan"
    return "conclude"


async def _plan(state: State, runtime: Runtime[Investigation]) -> State:
    work = runtime.context
    round_number = len(state["rounds"]) + 1
    if round_number == 1:
        steps = default_steps(work.alert.window, work.inventory)
        if work.model is not None:
            history = await work.ledger.model_calls()
            focused = await focused_plan(
                work.model, work.alert, work.inventory, work.ledger.record_model_call, history=history
            )
            for candidate in focused:
                if len(steps) < MAX_CALLS and not _contains(steps, candidate):
                    steps.append(candidate)
    else:
        raw = state.get("next_step")
        steps = [Step.model_validate(raw)] if raw else []
    await work.ledger.plan(steps, round_number)
    return {
        "rounds": [*state["rounds"], [step.model_dump(mode="json") for step in steps]],
        "next_step": None,
    }


async def _collect(state: State, runtime: Runtime[Investigation]) -> None:
    *earlier, latest = state["rounds"]
    first = sum(len(steps) for steps in earlier)
    steps = {n: Step.model_validate(step) for n, step in enumerate(latest, first)}
    await collect(runtime.context, steps, round=len(state["rounds"]))


async def _assess(state: State, runtime: Runtime[Investigation]) -> State:
    """Choose only a named, executable next check; model wording happens after the final collection."""
    work = runtime.context
    next_step: dict[str, Any] | None = None
    planned = [Step.model_validate(step) for round_ in state["rounds"] for step in round_]
    if work.model is not None and len(state["rounds"]) < MAX_ROUNDS and len(planned) < MAX_CALLS:
        evidence = await work.ledger.evidence()
        found = assess(work.alert, work.inventory, evidence, now=int(time.time()))
        candidate = step_from_next_check(found.next_check, work.alert.window, work.inventory)
        if candidate is not None and not _contains(planned, candidate):
            next_step = candidate.model_dump(mode="json")
    return {"rounds": state["rounds"], "next_step": next_step}


async def _conclude(state: State, runtime: Runtime[Investigation]) -> None:
    await conclude(runtime.context)


def _contains(steps: Sequence[Step], candidate: Step) -> bool:
    return any(step.tool == candidate.tool and step.args == candidate.args for step in steps)


async def collect(work: Investigation, steps: Mapping[int, Step], *, round: int) -> None:
    """Run every step that is not stored yet, all at once, and store the answers in plan order.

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

    draft = None
    citation_failed = False
    if cut_short is None:
        history = await work.ledger.model_calls()
        outcome = await synthesize(
            found, evidence, work.model, work.ledger.record_model_call, history=history
        )
        draft = outcome.draft
        citation_failed = outcome.citation_failed
        if outcome.model_failed or citation_failed:
            cut_short = "model_unavailable"

    records = await work.ledger.model_calls()
    made = _provenance(records, work.started, now, failures)
    report = compose(
        found,
        provenance=made,
        cut_short=cut_short,
        draft=draft,
        citation_failed=citation_failed,
    )
    await work.ledger.conclude(report, found.first_abnormal)


def _provenance(
    records: tuple[ModelCallRecord, ...], started: float, now: float, failures: tuple[ToolFailure, ...]
) -> Provenance:
    primary = next(
        (record for record in reversed(records) if record.operation == "synthesis" and record.status == "ok"),
        records[-1] if records else None,
    )
    return Provenance(
        wall_time_ms=max(0, round((now - started) * 1000)),
        tool_failures=failures,
        model_id=primary.model_id if primary else None,
        model_revision=primary.model_revision if primary else None,
        served_model=primary.served_model if primary else None,
        prompt_revision=primary.prompt_revision if primary else None,
        token_usage={
            "input": sum(record.input_tokens for record in records),
            "output": sum(record.output_tokens for record in records),
        },
        cost_usd=sum((record.cost_usd for record in records), Decimal(0)),
        model_calls=records,
    )
