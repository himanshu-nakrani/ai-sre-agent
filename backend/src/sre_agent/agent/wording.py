"""An assessment in plain words: the report when no model is configured, or when one fails (SPEC §9)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from sre_agent.agent.assess import Assessment, Doubt
from sre_agent.domain.observation import Observation
from sre_agent.domain.ranking import WEIGHTS, Candidate, FailureMode
from sre_agent.domain.report import (
    CutShort,
    FaultInterval,
    Hypothesis,
    Provenance,
    Report,
    ReportState,
    ScoredService,
)
from sre_agent.evidence.words import clock, named, quoted

MAX_SERVICES = 3  # explanations offered, the leading one included
MAX_CHANGES = 2
MAX_OUTSIDE = 2

_SAYS: Mapping[FailureMode, str] = {
    "connectivity": "calls to it are not getting through",
    "saturation": "it is using far more resources than before",
    "application_error": "it is failing requests itself",
    "latency": "it, or the network next to it, has become slow",
    "unknown": "its own signals left their baseline",
}
_TELLING: Mapping[FailureMode, tuple[str, ...]] = {
    "connectivity": ("call_errors", "address_mismatch", "own_errors"),
    "saturation": ("cpu", "memory", "disk_io", "sockets"),
    "application_error": ("own_errors", "error_logs", "call_errors", "error_rate"),
    "latency": ("own_latency", "call_latency", "latency"),
    "unknown": (),
}
_UNDECIDED: Mapping[Doubt, str] = {
    "nothing_deviates": (
        "No service moved away from its own baseline around the alert, so the evidence points at nobody."
    ),
    "cause_or_victim": (
        "Services show symptoms, but nothing that was measured tells the one that failed from those that "
        "only passed the failure on."
    ),
    "unseen_suspect": (
        "The service that became slow may only be waiting for another one, which ran out of resources in "
        "time to cause it and appears in no trace."
    ),
    "missing_source": (
        "The two best explanations are close, and the missing evidence could reverse their order."
    ),
    "too_close": (
        "Two services fit the evidence about equally well, and nothing in it says which one failed first."
    ),
}


@dataclass(frozen=True, slots=True)
class Draft:
    """The parts of a report that are prose. Everything else comes from the assessment."""

    hypothesis: str
    hypotheses: tuple[Hypothesis, ...]
    alternatives: tuple[str, ...]


def compose(
    found: Assessment,
    *,
    provenance: Provenance,
    cut_short: CutShort | None = None,
    draft: Draft | None = None,
    citation_failed: bool = False,
) -> Report:
    """The report for an assessment, worded by ``draft`` or, without one, by the templates below."""
    words = draft or plain(found)
    leader = found.leader
    warnings = found.warnings
    if citation_failed:
        leader = None
        words = Draft(
            hypothesis="Citation review could not verify the explanation, so this report names no service.",
            hypotheses=(),
            alternatives=(found.next_check.query,),
        )
        warnings = (*warnings, "Citation review failed after one regeneration; the report abstains.")
        cut_short = cut_short or "model_unavailable"
    state: ReportState = "insufficient_evidence"
    cited_ids = _ids(o for c in found.contenders for o in c.supporting)
    counter_ids: tuple[str, ...] = ()
    if leader is not None:
        state = "partial" if cut_short else "complete"
        cited_ids = _ids(_supporting(found))
        counter_ids = _ids(leader.counter)
        first = (
            next((h for h in words.hypotheses if h.rank == 1), None) if draft is not None else None
        )
        if first is not None:
            cited_ids = first.evidence_ids
            counter_ids = first.counter_evidence_ids
    if citation_failed:
        cited_ids = ()
        counter_ids = ()
    return Report(
        state=state,
        suspected_service=leader.service if leader else None,
        failure_mode=leader.failure_mode if leader else None,
        hypothesis=words.hypothesis,
        fault_interval=_when(*found.interval) if leader else FaultInterval(),
        evidence_ids=cited_ids,
        counter_evidence_ids=counter_ids,
        alternatives=words.alternatives,
        next_check=found.next_check,
        failed_sources=tuple(found.silent),
        cut_short=cut_short,
        warnings=warnings,
        data_as_of=_time(found.data_as_of),
        hypotheses=words.hypotheses,
        candidates=tuple(_scored(c) for c in found.ranked),
        provenance=provenance,
    )


def plain(found: Assessment) -> Draft:
    missing = tuple(f"Not checked: {tool} {_reason(code)}." for tool, code in found.silent.items())
    timing_only = tuple(o.summary for o in found.unlinked[:MAX_CHANGES])
    leader = found.leader
    if leader is None:
        text = _UNDECIDED[found.doubt or "nothing_deviates"]
        if found.doubt == "nothing_deviates" and missing:
            text += " Some sources gave no usable answer, so a fault may have gone unseen."
        return Draft(hypothesis=text, hypotheses=(), alternatives=(*timing_only, *missing))

    rivals = [c for c in found.ranked[1:] if c.propagated_from is None][: MAX_SERVICES - 1]
    against = tuple(_why_lower(c, leader) for c in rivals)
    alternatives = (*against, *timing_only, *missing)
    text = _lead(found, leader)
    hypotheses = [
        Hypothesis(
            rank=1,
            service=leader.service,
            statement=text,
            confidence_band=found.band,
            fault_interval=_when(*found.interval),
            evidence_ids=_ids(_supporting(found)),
            counter_evidence_ids=_ids(leader.counter),
            alternative_or_missing_check=(alternatives or (found.next_check.query,))[0],
        )
    ]
    for rival, why in zip(rivals, against, strict=True):
        hypotheses.append(
            Hypothesis(
                rank=len(hypotheses) + 1,
                service=rival.service,
                statement=_states(rival, rival.first),
                confidence_band="low",
                fault_interval=_when(rival.first, None),
                evidence_ids=_ids(rival.supporting),
                counter_evidence_ids=_ids(rival.counter),
                alternative_or_missing_check=why,
            )
        )
    for change in found.unlinked[:MAX_CHANGES]:
        hypotheses.append(
            Hypothesis(
                rank=len(hypotheses) + 1,
                service=change.service or "",
                statement=change.summary,
                confidence_band="low",
                fault_interval=_when(change.first, None),
                evidence_ids=_ids([change]),
                counter_evidence_ids=(),
                alternative_or_missing_check="No observation ties this change to the fault.",
            )
        )
    return Draft(hypothesis=text, hypotheses=tuple(hypotheses), alternatives=alternatives)


# --- sentences ---------------------------------------------------------------


def _lead(found: Assessment, leader: Candidate) -> str:
    said = [_states(leader, found.interval[0], first=True)]
    if found.beyond:
        outside = " ".join(o.summary for o in found.beyond[:MAX_OUTSIDE])
        said.append(f"The cause may lie outside the inventory: {outside}")
    said += [_tied(o) for o in found.linked]
    if _missing_spans(leader, found) is not None:
        said.append(
            "Missing server spans alone would be inconclusive; the failed connection is the evidence."
        )
    victims = _victims(leader, found.ranked)
    if victims:
        said.append(f"What is wrong at {_listed(victims)} follows from it.")
    return " ".join(said)


def _victims(leader: Candidate, ranked: Sequence[Candidate]) -> list[str]:
    """Everyone the failure was passed on to, nearest first."""
    reached = [leader.service]
    for name in reached:  # grows while it is read
        reached += [c.service for c in ranked if c.propagated_from == name and c.service not in reached]
    return reached[1:]


def _listed(names: Sequence[str], limit: int = 3) -> str:
    shown = list(names[:limit])
    if len(names) > limit:
        shown.append(f"{len(names) - limit} more")
    return " and ".join([", ".join(shown[:-1]), shown[-1]] if len(shown) > 1 else shown)


def _states(candidate: Candidate, since: int | None, *, first: bool = False) -> str:
    claim = "is the first service to fail" if first else "could have failed on its own"
    if candidate.unreached_by:
        claim = "cannot be reached"  # which says nothing about the service itself
    elif candidate.failure_mode == "connectivity":
        claim = "cannot reach what it depends on"
    details = " ".join(o.summary for o in _most_telling(candidate))
    return f"{candidate.service} {claim}: {_symptom(candidate)}, from {clock(since)}. {details}"


def _symptom(candidate: Candidate) -> str:
    if candidate.failure_mode == "connectivity" and not candidate.unreached_by:
        return "its own connections fail"
    return _SAYS[candidate.failure_mode]


def _most_telling(candidate: Candidate) -> list[Observation]:
    order = _TELLING[candidate.failure_mode]
    fitting = [o for o in candidate.supporting if o.signal in order] or list(candidate.supporting)
    if candidate.failure_mode == "saturation":
        return sorted(fitting, key=lambda o: -(o.data.get("ratio") or float("inf")))[:2]
    return sorted(fitting, key=lambda o: order.index(o.signal) if o.signal in order else 0)[:2]


def _tied(o: Observation) -> str:
    if o.signal == "version":
        newest = o.data["versions"][-1]
        return (
            f"Only its newest version fails: {newest['errors']} of {newest['requests']} requests to "
            f"{named(newest['version'])}."
        )
    return f"It began after a {o.signal} at {o.service} at {clock(o.first)}: {quoted(o.data['summary'])}."


def _why_lower(rival: Candidate, leader: Candidate) -> str:
    ours, theirs = leader.terms, rival.terms
    lost = {
        "it deviated later": WEIGHTS.earliness * (ours.earliness - theirs.earliness),
        "fewer of the failing calls touch it": WEIGHTS.path_coverage
        * (ours.path_coverage - theirs.path_coverage),
        "fewer sources point at it": WEIGHTS.corroboration * (ours.corroboration - theirs.corroboration),
        "more of its signals are healthy": WEIGHTS.counter_evidence
        * (theirs.counter_evidence - ours.counter_evidence),
    }
    reason = max(lost, key=lambda k: lost[k])
    return (
        f"{rival.service} may have failed on its own ({_symptom(rival)}). It scores "
        f"{rival.score:.2f} against {leader.score:.2f}, mainly because {reason}."
    )


def _reason(code: str) -> str:
    known = {
        "timeout": "did not answer in time",
        "no_data": "returned nothing that could be judged",
        "not_asked": "was not asked before the investigation stopped",
    }
    return known.get(code, f"did not answer ({code})")


# --- what is cited -----------------------------------------------------------


def _supporting(found: Assessment) -> tuple[Observation, ...]:
    leader = found.ranked[0]
    caveat = _missing_spans(leader, found)
    return (*leader.supporting, *found.beyond[:MAX_OUTSIDE], *found.linked, *([caveat] if caveat else []))


def _missing_spans(leader: Candidate, found: Assessment) -> Observation | None:
    """SPEC §3.2: calls without a server span are shown next to the evidence, never as the evidence."""
    if leader.failure_mode != "connectivity":
        return None
    return next(
        (o for o in found.context if o.signal == "unmatched_calls" and o.service == leader.service), None
    )


def _ids(observations: Iterable[Observation]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(o.evidence_id for o in observations if o.evidence_id is not None))


def _scored(c: Candidate) -> ScoredService:
    return ScoredService(
        service=c.service,
        score=c.score,
        earliness=round(c.terms.earliness, 4),
        path_coverage=round(c.terms.path_coverage, 4),
        corroboration=round(c.terms.corroboration, 4),
        counter_evidence=round(c.terms.counter_evidence, 4),
        first=_time(c.first),
        failure_mode=c.failure_mode,
        propagated_from=c.propagated_from,
        sources=c.sources,
    )


def _when(start: int | None, end: int | None) -> FaultInterval:
    return FaultInterval(start=_time(start), end=_time(end))


def _time(ts: int | None) -> datetime | None:
    return None if ts is None else datetime.fromtimestamp(ts, UTC)
