"""Baseline versus incident window comparison (SPEC §8.1). Pure, and the only place margins live."""

from __future__ import annotations

from collections.abc import Container, Mapping, Sequence
from dataclasses import dataclass
from statistics import median
from types import MappingProxyType
from typing import Literal

MIN_RUN = 3
MIN_BASELINE_BUCKETS = 5
MIN_INCIDENT_BUCKETS = 3

Verdict = Literal["deviating", "healthy", "insufficient"]


@dataclass(frozen=True, slots=True)
class WindowSpec:
    """A grid of equal buckets anchored at the alert onset. Bucket 0 starts at the onset."""

    onset: int
    step: int = 60
    baseline: int = 30
    incident: int = 10

    @property
    def start(self) -> int:
        return self.onset - self.baseline * self.step

    @property
    def end(self) -> int:
        return self.onset + self.incident * self.step

    @property
    def buckets(self) -> int:
        return self.baseline + self.incident

    def index(self, ts: float) -> int:
        return int((ts - self.onset) // self.step)


@dataclass(frozen=True, slots=True)
class Margin:
    """A bucket exceeds the baseline only when it clears the relative margin and the absolute floor."""

    relative: float
    absolute: float

    def exceeded(self, value: float, baseline: float) -> bool:
        return value > baseline * (1 + self.relative) and value - baseline > self.absolute


# Registered before any scoring (docs/DECISIONS.md §3). Changing one changes the freeze hash.
MARGINS: Mapping[str, Margin] = MappingProxyType(
    {
        "error_rate": Margin(1.0, 0.01),
        "latency": Margin(0.5, 10.0),
        "cpu": Margin(0.5, 5.0),
        "memory": Margin(0.5, 5e6),
        "disk_io": Margin(1.0, 1e6),
        "sockets": Margin(0.5, 5.0),
        "error_logs": Margin(1.0, 2.0),
    }
)


@dataclass(frozen=True, slots=True)
class Comparison:
    verdict: Verdict
    baseline: float | None  # median of the usable baseline buckets
    incident: float | None  # median while abnormal, or of the incident window when it is not
    peak: float | None
    first: int | None  # start of the first abnormal bucket
    last: int | None  # end of its last abnormal bucket; None while the deviation is still running
    run: int  # consecutive abnormal buckets in the first sustained run
    abnormal: int  # abnormal buckets inside the incident window, sustained or not
    baseline_buckets: int
    incident_buckets: int
    samples: int
    notes: tuple[str, ...]

    @property
    def partial(self) -> bool:
        return bool(self.notes)

    @property
    def ratio(self) -> float | None:
        if not self.baseline or self.incident is None:
            return None
        return self.incident / self.baseline


def compare(
    values: Sequence[float | None],
    samples: Sequence[int],
    spec: WindowSpec,
    margin: Margin,
    *,
    min_samples: int,
    until: int | None,
) -> Comparison:
    """Compare one bucketed series, oldest first, against its own baseline.

    Only increases count. A bucket with too few samples is unusable: it breaks a run and supports nothing.
    Either verdict takes three buckets. Anything in between is insufficient, and not healthy.
    ``until`` is the time of the newest data the source has for anybody, if it says.
    """
    if len(values) != spec.buckets or len(samples) != spec.buckets:
        raise ValueError(
            f"expected {spec.buckets} buckets, got {len(values)} values and {len(samples)} counts"
        )

    usable = {
        i - spec.baseline: v
        for i, (v, n) in enumerate(zip(values, samples, strict=True))
        if v is not None and n >= max(1, min_samples)
    }
    before = [v for i, v in usable.items() if i < 0]
    during = [v for i, v in usable.items() if i >= 0]
    notes = gaps([0 if v is None else n for v, n in zip(values, samples, strict=True)], spec, min_samples)
    level = median(before) if before else 0.0
    abnormal = sorted(i for i, v in usable.items() if margin.exceeded(v, level)) if before else []

    def result(verdict: Verdict, **found: float | int | None) -> Comparison:
        return Comparison(
            verdict=verdict,
            baseline=level if before else None,
            incident=found.get("incident", median(during) if during else None),
            peak=max(during, default=None),
            first=_as_int(found.get("first")),
            last=_as_int(found.get("last")),
            run=int(found.get("run") or 0),
            abnormal=sum(1 for i in abnormal if i >= 0),
            baseline_buckets=len(before),
            incident_buckets=len(during),
            samples=sum(samples),
            notes=notes,
        )

    if len(before) < MIN_BASELINE_BUCKETS:
        return result("insufficient")

    # A fresh alert may have no full bucket after it yet. Then the newest ones are the place to look, unless
    # they are so old that they say nothing about the alert. A series that fell silent while its source went
    # on is another matter: nobody knows how it is now.
    fresh = until is None or until < spec.onset + MIN_INCIDENT_BUCKETS * spec.step
    newest = max(usable)
    if newest < -MIN_RUN:
        return result("insufficient")
    must_reach = 0 if during else newest
    runs = _runs(abnormal)
    at = next((n for n, r in enumerate(runs) if len(r) >= MIN_RUN and r[-1] >= must_reach), None)
    if at is None:
        latest = [usable[i] for i in range(newest - MIN_RUN + 1, newest + 1) if i in usable]
        seen = latest if fresh and len(during) < MIN_INCIDENT_BUCKETS else during
        if len(seen) < MIN_RUN or newest in abnormal or margin.exceeded(median(seen), level):
            return result("insufficient")
        return result("healthy", incident=median(seen))

    bad = _episode(runs[at:], usable)
    return result(
        "deviating",
        incident=median(usable[i] for i in bad),
        first=spec.onset + bad[0] * spec.step,
        last=spec.onset + (bad[-1] + 1) * spec.step if newest > bad[-1] else None,
        run=len(runs[at]),
    )


def _episode(runs: Sequence[Sequence[int]], usable: Container[int]) -> list[int]:
    """The abnormal buckets of one deviation, which begins with the first of these runs.

    It is over after as many normal buckets as it takes to call something healthy. A later rise belongs to it
    only if it is sustained too: one late spike does not show that the deviation is still running.
    """
    bad = list(runs[0])
    for run in runs[1:]:
        normal = sum(1 for i in range(bad[-1] + 1, run[0]) if i in usable)
        if normal < MIN_RUN or len(run) >= MIN_RUN:
            bad += run
    return bad


def _as_int(value: float | int | None) -> int | None:
    return None if value is None else int(value)


def _runs(indexes: Sequence[int]) -> list[list[int]]:
    runs: list[list[int]] = []
    for i in indexes:
        if runs and runs[-1][-1] == i - 1:
            runs[-1].append(i)
        else:
            runs.append([i])
    return runs


def gaps(samples: Sequence[int], spec: WindowSpec, min_samples: int = 1) -> tuple[str, ...]:
    """What is missing from both windows, in words. Nothing at all when every bucket has enough samples."""
    notes: list[str] = []
    for name, part in (("baseline", samples[: spec.baseline]), ("incident", samples[spec.baseline :])):
        measured = sum(1 for n in part if n > 0)
        if measured < len(part):
            covers = "baseline" if name == "baseline" else "incident window"
            notes.append(f"{covers} covers {measured} of {len(part)} buckets")
        if thin := sum(1 for n in part if 0 < n < min_samples):
            notes.append(f"{thin} of {len(part)} {name} buckets had too few samples")
    return tuple(notes)
