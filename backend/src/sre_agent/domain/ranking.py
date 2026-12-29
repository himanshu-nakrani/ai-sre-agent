"""Which service failed first (SPEC §8.2). Four terms, computed in code, each traceable to observations.

The unit of trace evidence is a *path*: a caller-to-callee edge, or a service's own work. The service that
every failing path shares, and whose other paths are not healthy, is the likely origin. Counting traces
instead would blame a healthy callee for its caller's slow network (docs/DECISIONS.md §4).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from sre_agent.domain.observation import (
    CALL,
    OWN_LOGS,
    OWN_WORK,
    RESOURCE,
    SYMPTOM,
    Observation,
    Source,
)
from sre_agent.domain.windows import WindowSpec

FailureMode = Literal["connectivity", "saturation", "application_error", "latency", "unknown"]
Path = tuple[str, str]

SCORING_SOURCES: frozenset[Source] = frozenset({"metric", "trace", "log"})
UNBOUNDED_RATIO = 1e9  # a rise from zero, for ordering only
MAJORITY = 0.5


@dataclass(frozen=True, slots=True)
class Weights:
    earliness: float
    path_coverage: float
    corroboration: float
    counter_evidence: float


# Chosen on the dev split and frozen before any locked run (docs/DECISIONS.md §4).
WEIGHTS = Weights(earliness=0.2, path_coverage=0.3, corroboration=0.3, counter_evidence=0.2)


@dataclass(frozen=True, slots=True)
class Terms:
    earliness: float
    path_coverage: float
    corroboration: float
    counter_evidence: float


@dataclass(frozen=True, slots=True)
class Candidate:
    service: str
    score: float
    terms: Terms
    first: int | None  # earliest deviation that is the service's own
    failure_mode: FailureMode
    propagated_from: str | None  # set when another service explains everything seen here
    supporting: tuple[Observation, ...]
    counter: tuple[Observation, ...]
    sources: tuple[Source, ...]  # sources that point at this service


@dataclass(slots=True)
class _Evidence:
    """Everything conclusive that was observed about one service."""

    metrics: dict[str, Observation] = field(default_factory=dict)
    logs: Observation | None = None
    failing: set[Path] = field(default_factory=set)
    healthy: set[Path] = field(default_factory=set)

    @property
    def path_health(self) -> float:
        measured = len(self.failing) + len(self.healthy)
        return len(self.healthy) / measured if measured else 0.0

    @property
    def anything_wrong(self) -> bool:
        return (
            bool(self.failing)
            or any(o.verdict == "deviating" for o in self.metrics.values())
            or (self.logs is not None and self.logs.verdict == "deviating")
        )


def rank(
    observations: Iterable[Observation],
    spec: WindowSpec,
    *,
    failed_sources: frozenset[Source] = frozenset(),
    weights: Weights = WEIGHTS,
) -> list[Candidate]:
    """Score every service with something wrong, best explanation first. Empty when nothing deviates."""
    current = _latest(observations)
    paths = _by_path(current)
    failing = {path for path, seen in paths.items() if any(o.verdict == "deviating" for o in seen)}
    evidence = _by_service(current, paths, failing)
    reach = _reachable(current)
    explained = {
        name: _explained_by(name, evidence, failing, reach)
        for name, seen in evidence.items()
        if seen.anything_wrong
    }

    own = {name: _own_deviations(evidence[name], paths, source) for name, source in explained.items()}
    firsts = {
        name: min((o.first for o in seen if o.first is not None), default=None) for name, seen in own.items()
    }
    earliest = min((f for f in firsts.values() if f is not None), default=None)
    available = SCORING_SOURCES - failed_sources

    ranked: list[tuple[float, Candidate]] = []
    for name, source in explained.items():
        seen = evidence[name]
        pointing = _pointing_sources(seen, own[name], source is not None)
        terms = Terms(
            earliness=_earliness(firsts[name], earliest, spec),
            path_coverage=len(seen.failing) / len(failing) if failing else 0.0,
            corroboration=len(pointing & available) / len(available) if available else 0.0,
            counter_evidence=_counter_share(seen, source is not None),
        )
        supporting, counter = _citations(seen, paths, own[name], source is not None)
        candidate = Candidate(
            service=name,
            score=round(
                weights.earliness * terms.earliness
                + weights.path_coverage * terms.path_coverage
                + weights.corroboration * terms.corroboration
                - weights.counter_evidence * terms.counter_evidence,
                4,
            ),
            terms=terms,
            first=firsts[name],
            failure_mode=_failure_mode(name, own[name]),
            propagated_from=source,
            supporting=supporting,
            counter=counter,
            sources=tuple(sorted(pointing)),
        )
        ranked.append((_strength(own[name]), candidate))
    ranked.sort(key=lambda item: (-item[1].score, -item[0], item[1].service))
    return [candidate for _, candidate in ranked]


# --- reading the evidence ----------------------------------------------------


def _latest(observations: Iterable[Observation]) -> list[Observation]:
    """One observation per question. A later look wins unless it could not reach a conclusion."""
    kept: dict[tuple[str, str, str | None, str | None], Observation] = {}
    for obs in observations:
        key = (obs.source, obs.signal, obs.service, obs.peer)
        if key not in kept or obs.verdict in ("deviating", "healthy"):
            kept[key] = obs
    return sorted(kept.values(), key=lambda o: (o.source, o.signal, o.service or "", o.peer or ""))


def _path_of(obs: Observation) -> Path | None:
    if obs.service is None:
        return None
    if obs.signal in OWN_WORK:
        return (obs.service, obs.service)
    if obs.signal in CALL and obs.peer is not None:
        return (obs.peer, obs.service)
    return None


def _by_path(observations: Sequence[Observation]) -> dict[Path, list[Observation]]:
    paths: dict[Path, list[Observation]] = {}
    for obs in observations:
        path = _path_of(obs)
        if path is not None and obs.verdict in ("deviating", "healthy"):
            paths.setdefault(path, []).append(obs)
    return paths


def _by_service(
    observations: Sequence[Observation], paths: Mapping[Path, list[Observation]], failing: set[Path]
) -> dict[str, _Evidence]:
    evidence: dict[str, _Evidence] = {}
    for path in paths:
        for name in set(path):
            seen = evidence.setdefault(name, _Evidence())
            (seen.failing if path in failing else seen.healthy).add(path)
    for obs in observations:
        if obs.service is None or obs.verdict not in ("deviating", "healthy"):
            continue
        if obs.source == "metric" and obs.signal in RESOURCE | SYMPTOM:
            evidence.setdefault(obs.service, _Evidence()).metrics[obs.signal] = obs
        elif obs.signal in OWN_LOGS:
            evidence.setdefault(obs.service, _Evidence()).logs = obs
    return evidence


def _reachable(observations: Sequence[Observation]) -> dict[str, set[str]]:
    """Everything each service calls, directly or not, according to the traces."""
    calls: dict[str, set[str]] = {}
    for obs in observations:
        if obs.signal in CALL and obs.service and obs.peer:
            calls.setdefault(obs.peer, set()).add(obs.service)
    reach: dict[str, set[str]] = {}
    for origin in calls:
        found: set[str] = set()
        frontier = [origin]
        while frontier:
            for callee in calls.get(frontier.pop(), ()):
                if callee not in found:
                    found.add(callee)
                    frontier.append(callee)
        reach[origin] = found
    return reach


# --- cause or victim ---------------------------------------------------------


def _explained_by(
    name: str, evidence: Mapping[str, _Evidence], failing: set[Path], reach: Mapping[str, set[str]]
) -> str | None:
    """The service that accounts for everything wrong with ``name``, or None when nothing else does."""
    touching = evidence[name].failing
    if not touching:
        # Its paths look fine, so a symptom here can only have been passed up from further down.
        downstream = reach.get(name, set()) - {name}
        culprits = {end for path in failing for end in path if path[1] in downstream and end in downstream}
        return min(culprits, key=lambda c: _suspicion(c, evidence), default=None)

    others = {caller if callee == name else callee for caller, callee in touching}
    if len(others) != 1 or name in others:
        return None  # several neighbours are affected, or its own work is: the common factor is this service
    [other] = others
    outgoing = all(caller == name for caller, _ in touching)
    theirs, ours = evidence[other].path_health, evidence[name].path_health
    # On a tie the callee is the suspect: it is the one that was asked to do the work.
    return other if theirs < ours or (outgoing and theirs == ours) else None


def _suspicion(name: str, evidence: Mapping[str, _Evidence]) -> tuple[int, float, str]:
    return (-len(evidence[name].failing), evidence[name].path_health, name)


def _own_deviations(
    seen: _Evidence, paths: Mapping[Path, list[Observation]], explained_by: str | None
) -> tuple[Observation, ...]:
    """Deviations that count for the service itself: symptoms and paths drop out once explained."""
    own = [
        o
        for o in seen.metrics.values()
        if o.verdict == "deviating" and (o.signal in RESOURCE or explained_by is None)
    ]
    if explained_by is None:
        own += [o for path in seen.failing for o in paths[path] if o.verdict == "deviating"]
    if seen.logs is not None and seen.logs.verdict == "deviating":
        own.append(seen.logs)
    return tuple(sorted(own, key=_citation_order))


# --- the four terms ----------------------------------------------------------


def _earliness(first: int | None, earliest: int | None, spec: WindowSpec) -> float:
    if first is None or earliest is None:
        return 0.0
    return max(0.0, 1 - (first - earliest) / (spec.incident * spec.step))


def _pointing_sources(seen: _Evidence, own: Sequence[Observation], explained: bool) -> set[Source]:
    pointing: set[Source] = {o.source for o in own if o.source != "trace"}
    # A failing edge implicates both ends, so traces point here only if most of its paths fail.
    if not explained and seen.failing and 1 - seen.path_health >= MAJORITY:
        pointing.add("trace")
    return pointing


def _counter_share(seen: _Evidence, explained: bool) -> float:
    """Average share of healthy signals per source, so ten healthy metrics cannot drown one failing path."""
    shares: list[float] = []
    if seen.metrics:
        healthy = sum(
            1 for o in seen.metrics.values() if o.verdict == "healthy" or (explained and o.signal in SYMPTOM)
        )
        shares.append(healthy / len(seen.metrics))
    if seen.failing or seen.healthy:
        shares.append(seen.path_health)
    if seen.logs is not None:
        shares.append(1.0 if seen.logs.verdict == "healthy" else 0.0)
    return sum(shares) / len(shares) if shares else 0.0


# --- describing a candidate --------------------------------------------------


def _citation_order(obs: Observation) -> tuple[int, str, str, str]:
    return (obs.first if obs.first is not None else 1 << 62, obs.source, obs.signal, obs.peer or "")


def _citations(
    seen: _Evidence, paths: Mapping[Path, list[Observation]], own: Sequence[Observation], explained: bool
) -> tuple[tuple[Observation, ...], tuple[Observation, ...]]:
    everything = [*seen.metrics.values(), *(o for p in seen.failing | seen.healthy for o in paths[p])]
    if seen.logs is not None:
        everything.append(seen.logs)
    supporting = own if not explained else [o for o in everything if o.verdict == "deviating"]
    counter = [o for o in everything if o.verdict == "healthy"]
    return tuple(sorted(supporting, key=_citation_order)), tuple(sorted(counter, key=_citation_order))


def _strength(own: Sequence[Observation]) -> float:
    """How far the worst metric moved. Only breaks ties between equal scores."""
    ratios = [o.data.get("ratio") or UNBOUNDED_RATIO for o in own if o.source == "metric"]
    return float(max(ratios, default=0.0))


def _failure_mode(name: str, own: Sequence[Observation]) -> FailureMode:
    signals = {o.signal for o in own}
    unreachable = any(
        o.service == name
        and (o.signal == "address_mismatch" or o.data.get("failure_kind") in ("connection", "timeout"))
        for o in own
        if o.signal in ("address_mismatch", "call_errors")
    )
    if unreachable and "own_errors" not in signals:
        return "connectivity"
    if signals & RESOURCE:
        return "saturation"
    if signals & {"own_errors", "error_logs", "error_rate", "call_errors"}:
        return "application_error"
    if signals & {"latency", "own_latency", "call_latency"}:
        return "latency"
    return "unknown"
