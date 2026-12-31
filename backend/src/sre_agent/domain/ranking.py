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
    perhaps_from: str | None  # set when it would, if this service's own work had been measured and was fine
    supporting: tuple[Observation, ...]  # nothing, when another service explains it all
    counter: tuple[Observation, ...]  # what is healthy, and what another service explains
    sources: tuple[Source, ...]  # sources that point at this service

    @property
    def unreached_by(self) -> tuple[str, ...]:
        """For a connectivity fault, the callers that do not get through. Empty if it is the one cut off."""
        if self.failure_mode != "connectivity":
            return ()
        return tuple(sorted(caller for caller, callee in _broken(self.supporting) if callee == self.service))


@dataclass(slots=True)
class _Evidence:
    """Everything conclusive that was observed about one service."""

    metrics: dict[str, Observation] = field(default_factory=dict)
    logs: Observation | None = None
    failing: set[Path] = field(default_factory=set)
    healthy: set[Path] = field(default_factory=set)
    working: set[str] = field(default_factory=set)  # the parts of its own work that were seen to be healthy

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

    @property
    def strained(self) -> bool:
        """Short of a resource, or logging failures of its own. A slow callee can cause that, or it can."""
        short = any(o.verdict == "deviating" for s, o in self.metrics.items() if s in RESOURCE)
        return short or (self.logs is not None and self.logs.verdict == "deviating")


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
    reach = reachable(current)
    explained: dict[str, str | None] = {}
    perhaps: dict[str, str | None] = {}
    for name, seen in evidence.items():
        if seen.anything_wrong:
            source = _explained_by(name, evidence, failing, reach)
            # Strain can be what does the harm, unless its own part of the work is seen to be as good as ever.
            settled = not seen.strained or seen.working == OWN_WORK
            explained[name], perhaps[name] = (source, None) if settled else (None, source)

    own = {name: _own_deviations(evidence[name], paths, bool(source)) for name, source in explained.items()}
    firsts = {
        name: min((o.first for o in seen if o.first is not None), default=None) for name, seen in own.items()
    }
    earliest = min((f for f in firsts.values() if f is not None), default=None)
    available = SCORING_SOURCES - failed_sources

    ranked: list[tuple[float, Candidate]] = []
    for name, source in explained.items():
        seen = evidence[name]
        pointing = _pointing_sources(name, seen, own[name], source is not None)
        terms = Terms(
            earliness=_earliness(firsts[name], earliest, spec),
            path_coverage=len(seen.failing) / len(failing) if failing else 0.0,
            corroboration=len(pointing & available) / len(available) if available else 0.0,
            counter_evidence=_counter_share(seen, source is not None),
        )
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
            failure_mode=_failure_mode(name, seen, own[name]),
            propagated_from=source,
            perhaps_from=perhaps[name],
            supporting=own[name],
            counter=tuple(o for o in _everything(seen, paths) if o not in own[name]),
            sources=tuple(sorted(pointing)),
        )
        ranked.append((_strength(own[name]), candidate))
    # Whoever is explained by somebody else did not fail first, whatever the terms add up to.
    ranked.sort(
        key=lambda item: (item[1].propagated_from is not None, -item[1].score, -item[0], item[1].service)
    )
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
        elif obs.signal in OWN_WORK and obs.verdict == "healthy":
            evidence.setdefault(obs.service, _Evidence()).working.add(obs.signal)
        elif obs.signal in OWN_LOGS:
            evidence.setdefault(obs.service, _Evidence()).logs = obs
    return evidence


def reachable(observations: Sequence[Observation]) -> dict[str, set[str]]:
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
    seen = evidence[name]
    callers = {caller for caller, callee in seen.failing if callee == name}
    callees = {callee for caller, callee in seen.failing if caller == name}
    if name in callers | callees:
        return None  # its own work fails

    if not seen.failing:
        # Its paths look fine, so a symptom here can only have been passed up from further down.
        downstream = reach.get(name, set()) - {name}
        culprits = {end for path in failing for end in path if path[1] in downstream and end in downstream}
        return min(culprits, key=lambda c: _suspicion(c, evidence), default=None)

    def worse(other: str) -> bool:
        return evidence[other].path_health < seen.path_health

    if len(callers | callees) == 1:
        [other] = callers | callees
        # On a tie the callee is the suspect: it is the one that was asked to do the work.
        tied = evidence[other].path_health == seen.path_health and not callers and not seen.strained
        return other if worse(other) or tied else None
    if len(callees) == 1 and not callees & callers:
        [callee] = callees  # whoever calls it fails because it waits for the one thing it calls in vain
        return callee if worse(callee) else None
    return None  # several neighbours are affected: the common factor is this service


def _suspicion(name: str, evidence: Mapping[str, _Evidence]) -> tuple[int, float, str]:
    return (-len(evidence[name].failing), evidence[name].path_health, name)


def _own_deviations(
    seen: _Evidence, paths: Mapping[Path, list[Observation]], explained: bool
) -> tuple[Observation, ...]:
    """What counts for the service itself: nothing, once another service accounts for all of it."""
    if explained:
        return ()
    return tuple(o for o in _everything(seen, paths) if o.verdict == "deviating")


def _everything(seen: _Evidence, paths: Mapping[Path, list[Observation]]) -> list[Observation]:
    found = [*seen.metrics.values(), *(o for path in seen.failing | seen.healthy for o in paths[path])]
    if seen.logs is not None:
        found.append(seen.logs)
    return sorted(found, key=_citation_order)


# --- the four terms ----------------------------------------------------------


def _earliness(first: int | None, earliest: int | None, spec: WindowSpec) -> float:
    if first is None or earliest is None:
        return 0.0
    return max(0.0, 1 - (first - earliest) / (spec.incident * spec.step))


def _pointing_sources(name: str, seen: _Evidence, own: Sequence[Observation], explained: bool) -> set[Source]:
    pointing: set[Source] = {o.source for o in own if o.source != "trace"}
    # A failing edge implicates both ends, so it takes most of the paths to point at one of them. Work that a
    # service does by itself implicates nobody else.
    itself = (name, name) in seen.failing
    if not explained and seen.failing and (itself or 1 - seen.path_health >= MAJORITY):
        pointing.add("trace")
    return pointing


def _counter_share(seen: _Evidence, explained: bool) -> float:
    """Average share of healthy signals per source, so ten healthy metrics cannot drown one failing path.

    What another service explains speaks against this one, like a healthy signal does.
    """

    def clears(o: Observation) -> bool:
        return explained or o.verdict == "healthy"

    shares: list[float] = []
    if seen.metrics:
        shares.append(sum(1 for o in seen.metrics.values() if clears(o)) / len(seen.metrics))
    if seen.failing or seen.healthy:
        shares.append(seen.path_health)
    if seen.logs is not None:
        shares.append(1.0 if clears(seen.logs) else 0.0)
    return sum(shares) / len(shares) if shares else 0.0


# --- describing a candidate --------------------------------------------------


def _citation_order(obs: Observation) -> tuple[int, str, str, str]:
    return (obs.first if obs.first is not None else 1 << 62, obs.source, obs.signal, obs.peer or "")


def _strength(own: Sequence[Observation]) -> float:
    """How far the worst metric moved. Only breaks ties between equal scores."""
    ratios = [o.data.get("ratio") or UNBOUNDED_RATIO for o in own if o.source == "metric"]
    return float(max(ratios, default=0.0))


def _broken(deviating: Iterable[Observation]) -> set[Path]:
    """Edges on which the connection itself failed."""
    return {
        (o.peer, o.service)
        for o in deviating
        if o.peer is not None
        and o.service is not None
        and (
            o.signal == "address_mismatch"
            or (o.signal == "call_errors" and o.data.get("failure_kind") == "connection")
        )
    }


def _failure_mode(name: str, seen: _Evidence, own: Sequence[Observation]) -> FailureMode:
    signals = {o.signal for o in own}
    outgoing = {path for path in seen.failing | seen.healthy if path[0] == name and path[1] != name}
    # Its own requests fail as well: because it cannot connect to something without a name, or by itself.
    cut_off = any(o.signal == "own_errors" and o.data.get("failure_kind") == "connection" for o in own)
    broken = _broken(own) if cut_off or "own_errors" not in signals else set()
    if any(callee == name for _, callee in broken) or (outgoing and outgoing <= broken):
        return "connectivity"  # somebody does not get through to it, or it gets through to nobody
    if signals & RESOURCE:
        return "saturation"
    if broken or cut_off:
        return "connectivity"
    refused = any(o.signal == "call_errors" and o.data.get("failure_kind") != "timeout" for o in own)
    if refused or signals & {"own_errors", "error_logs", "error_rate"}:
        return "application_error"
    if signals & {"latency", "own_latency", "call_latency", "call_errors"}:
        return "latency"  # calls that ran out of time included
    return "unknown"
