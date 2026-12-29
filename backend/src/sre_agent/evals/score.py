"""Joins predictions to the sealed key (SPEC §11.4). Label match only: no model judges anything here."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sre_agent.evals.predictions import Prediction
from sre_agent.evals.stats import cost_per_success, p95, wilson

Key = Mapping[str, Mapping[str, Any]]


class ScoringError(ValueError):
    """The predictions do not cover the key exactly once each."""


@dataclass(frozen=True, slots=True)
class GroupScore:
    fault: str
    correct: int
    submitted: int


@dataclass(frozen=True, slots=True)
class CaseScore:
    case_id: str
    group: str  # service_fault: repeats of one failure are one cluster
    expected: str
    predicted: str | None
    correct: bool
    state: str


@dataclass(frozen=True, slots=True)
class Scorecard:
    arm: str
    submitted: int
    correct: int
    interval: tuple[float, float]
    top3: int
    abstained: int
    failed: int
    invalid_citations: int
    p95_ms: float
    total_cost_usd: float
    cost_per_correct: float
    by_fault: tuple[GroupScore, ...]
    cases: tuple[CaseScore, ...]


def load_key(data_dir: Path, split: str) -> dict[str, dict[str, Any]]:
    cases: dict[str, dict[str, Any]] = json.loads((data_dir / "sealed" / f"{split}.json").read_text())[
        "cases"
    ]
    return cases


def score(predictions: Sequence[Prediction], key: Key) -> Scorecard:
    _check_coverage(predictions, key)
    cases = tuple(
        CaseScore(
            case_id=p.case_id,
            group=f"{key[p.case_id]['service']}_{key[p.case_id]['fault']}",
            expected=key[p.case_id]["service"],
            predicted=p.suspected_service,
            correct=p.suspected_service == key[p.case_id]["service"],
            state=p.state,
        )
        for p in sorted(predictions, key=lambda p: p.case_id)
    )
    correct = sum(c.correct for c in cases)
    faults = sorted({entry["fault"] for entry in key.values()})
    cost = float(sum(p.cost_usd for p in predictions))
    return Scorecard(
        arm=predictions[0].arm,
        submitted=len(cases),
        correct=correct,
        interval=wilson(correct, len(cases)),
        top3=sum(
            p.suspected_service is not None
            and key[p.case_id]["service"] in [c.service for c in p.candidates[:3]]
            for p in predictions
        ),
        abstained=sum(p.state == "insufficient_evidence" for p in predictions),
        failed=sum(p.state == "failed" for p in predictions),
        invalid_citations=sum(p.invalid_citations for p in predictions),
        p95_ms=p95([p.wall_ms for p in predictions]),
        total_cost_usd=cost,
        cost_per_correct=cost_per_success(cost, correct),
        by_fault=tuple(
            GroupScore(
                fault,
                sum(c.correct for c in cases if key[c.case_id]["fault"] == fault),
                sum(1 for c in cases if key[c.case_id]["fault"] == fault),
            )
            for fault in faults
        ),
        cases=cases,
    )


def _check_coverage(predictions: Sequence[Prediction], key: Key) -> None:
    ids = [p.case_id for p in predictions]
    if doubled := sorted({i for i in ids if ids.count(i) > 1}):
        raise ScoringError(f"predicted twice: {', '.join(doubled)}")
    if missing := sorted(set(key) - set(ids)):
        raise ScoringError(f"no prediction for: {', '.join(missing)}")
    if unknown := sorted(set(ids) - set(key)):
        raise ScoringError(f"not in the key: {', '.join(unknown)}")


def render(cards: Sequence[Scorecard]) -> str:
    """Markdown tables. Every rate carries its denominator, and every headline rate its interval."""
    lines = [
        "| Arm | Top-1 | 95% CI (Wilson) | Top-3 | Abstained | Failed | p95 time | Cost per correct |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for c in cards:
        low, high = c.interval
        cost = "n/a" if math.isinf(c.cost_per_correct) else f"${c.cost_per_correct:.4f}"
        cells = [
            c.arm,
            f"{c.correct}/{c.submitted} ({c.correct / c.submitted:.0%})",
            f"{low:.0%} to {high:.0%}",
            *(f"{n}/{c.submitted}" for n in (c.top3, c.abstained, c.failed)),
            f"{c.p95_ms / 1000:.1f} s",
            cost,
        ]
        lines.append(f"| {' | '.join(cells)} |")
    faults = [g.fault for g in cards[0].by_fault]
    lines += [
        "",
        "Top-1 by fault class. These groups are small: read them as anecdotes, not a ranking.",
        "",
        f"| Arm | {' | '.join(faults)} |",
        f"|---|{'---|' * len(faults)}",
    ]
    lines += [f"| {c.arm} | {' | '.join(f'{g.correct}/{g.submitted}' for g in c.by_fault)} |" for c in cards]
    return "\n".join(lines) + "\n"
