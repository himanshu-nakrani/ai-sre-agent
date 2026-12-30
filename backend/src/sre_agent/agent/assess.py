"""What the evidence supports (SPEC §8.2, SRE-03): who is named, or why nobody is, and what to check next.

All of it is decided here, in code. A model may put the result into words. It cannot change it.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from sre_agent.domain.alert import Alert
from sre_agent.domain.inventory import Inventory
from sre_agent.domain.observation import OWN_WORK, SYMPTOM, Observation, Source
from sre_agent.domain.ranking import SCORING_SOURCES, WEIGHTS, Candidate, rank, reachable
from sre_agent.domain.report import Band, NextCheck
from sre_agent.domain.steps import SOURCE_OF, TOOL_OF, Evidence
from sre_agent.domain.windows import MARGINS, WindowSpec
from sre_agent.evidence.words import clock, duration, named, signal_name

Doubt = Literal["nothing_deviates", "cause_or_victim", "unseen_suspect", "missing_source", "too_close"]

ONE_VOTE = WEIGHTS.corroboration / len(SCORING_SOURCES)  # what a score gains when one more source agrees
DAY = 24 * 3600
NAMED = 3  # names in one part of a warning; the evidence lists them all
MAX_QUERY = 200  # what search_logs accepts


@dataclass(frozen=True, slots=True)
class Assessment:
    ranked: tuple[Candidate, ...]
    contenders: tuple[Candidate, ...]  # the first one, and whoever it could be instead
    doubt: Doubt | None  # why no service is named
    band: Band
    interval: tuple[int | None, int | None]  # of the top candidate's fault; no end while it is going on
    first_abnormal: int | None  # on the path the alert is about
    beyond: tuple[Observation, ...]  # calls out of the inventory that went wrong with the leader's own work
    linked: tuple[Observation, ...]  # changes and version splits that an observation ties to the leader
    unlinked: tuple[Observation, ...]  # changes with nothing but their timing against them
    context: tuple[Observation, ...]  # what was seen but is not evidence for or against anyone
    silent: Mapping[str, str]  # tools that gave no usable evidence, and why
    next_check: NextCheck
    warnings: tuple[str, ...]
    data_as_of: int | None

    @property
    def leader(self) -> Candidate | None:
        return self.ranked[0] if self.doubt is None else None


def assess(alert: Alert, inventory: Inventory, evidence: Evidence, *, now: int) -> Assessment:
    spec, seen = alert.window, evidence.observations
    silent = silent_tools(evidence)
    unheard = frozenset(SOURCE_OF[tool] for tool in silent) & SCORING_SOURCES
    ranked = tuple(rank(seen, spec, failed_sources=unheard))
    contenders = _contenders(ranked, spec, unheard)
    doubt = _doubt(contenders, spec, unheard)
    first_abnormal = _first_abnormal(seen, alert.service)
    changes = [o for o in seen if o.source == "change" and o.service is not None]
    linked = _linked(ranked[0], seen, spec) if doubt is None else ()
    beyond = _beyond(ranked[0], seen, spec) if doubt is None else ()
    return Assessment(
        ranked=ranked,
        contenders=contenders,
        doubt=doubt,
        band=_band(contenders, doubt, unheard),
        interval=_interval(ranked[0], first_abnormal) if ranked else (None, None),
        first_abnormal=first_abnormal,
        beyond=beyond,
        linked=linked,
        unlinked=tuple(o for o in changes if o not in linked),
        context=tuple(o for o in seen if o.verdict == "context" and o.source != "change"),
        silent=silent,
        next_check=_next_check(contenders, doubt, beyond, linked, silent, seen, spec, inventory),
        warnings=_warnings(evidence, spec, now),
        data_as_of=min((c.data_until for c in evidence.calls if c.data_until is not None), default=None),
    )


# --- which sources were heard ------------------------------------------------


def silent_tools(evidence: Evidence) -> dict[str, str]:
    """Tools that never answered, or answered with nothing a conclusion can rest on."""
    heard = {o.source for o in evidence.observations if o.verdict in ("deviating", "healthy")}
    silent: dict[str, str] = {}
    for tool, source in SOURCE_OF.items():
        calls = [c for c in evidence.calls if c.tool == tool]
        if not any(c.status == "ok" for c in calls):
            silent[tool] = (calls[-1].error_code or calls[-1].status) if calls else "not_asked"
        elif source in SCORING_SOURCES and source not in heard:
            silent[tool] = "no_data"
    return silent


# --- naming a service, or not (SRE-03) ---------------------------------------


def _contenders(
    ranked: Sequence[Candidate], spec: WindowSpec, unheard: Collection[Source]
) -> tuple[Candidate, ...]:
    """The leader and its rival. A service that another one explains is nobody's rival."""
    if not ranked:
        return ()
    leader, others = ranked[0], [c for c in ranked[1:] if c.propagated_from is None]
    if leader.perhaps_from is not None:
        return (leader, *(c for c in ranked[1:] if c.service == leader.perhaps_from))
    unseen = [c for c in others if "trace" not in unheard and _could_hide_behind(leader, c, spec)]
    return (leader, *(unseen or others)[:1])


def _could_hide_behind(leader: Candidate, other: Candidate, spec: WindowSpec) -> bool:
    """The leader is slow and nothing else, and a service without any spans ran short in time to cause it."""
    return (
        leader.failure_mode == "latency"
        and other.failure_mode == "saturation"
        and not any(o.source == "trace" for o in (*other.supporting, *other.counter))
        and leader.first is not None
        and other.first is not None
        and other.first <= leader.first + spec.step
    )


def _doubt(contenders: Sequence[Candidate], spec: WindowSpec, unheard: Collection[Source]) -> Doubt | None:
    if not contenders:
        return "nothing_deviates"
    leader, *rivals = contenders
    if leader.perhaps_from or ("trace" in unheard and not _in_its_own_right(leader)):
        return "cause_or_victim"
    if not rivals:
        return None
    [rival] = rivals
    if "trace" in unheard and not _in_its_own_right(rival):
        return None  # the rival's symptoms may be inherited, the leader's are not
    if "trace" not in unheard and _could_hide_behind(leader, rival, spec):
        return "unseen_suspect"
    gap = leader.score - rival.score
    if gap < ONE_VOTE / 2:
        return "too_close"
    return "missing_source" if unheard and gap < ONE_VOTE else None


def _in_its_own_right(candidate: Candidate) -> bool:
    """Latency and errors can come from something it calls. Its own memory, spans and log lines cannot."""
    return any(o.signal not in SYMPTOM for o in candidate.supporting)


def _band(contenders: Sequence[Candidate], doubt: Doubt | None, unheard: Collection[Source]) -> Band:
    if doubt is not None or unheard or len(contenders[0].sources) < 2:
        return "low"
    gap = contenders[0].score - contenders[1].score if len(contenders) > 1 else 1.0
    if gap < ONE_VOTE:
        return "low"
    return "high" if gap >= 2 * ONE_VOTE else "medium"


# --- when (SPEC §8.1, SRE-02 AC3) --------------------------------------------


_SEEN_FROM_OUTSIDE = ("route", "returned_errors", "returned_slowly")


def _first_abnormal(seen: Sequence[Observation], entry: str) -> int | None:
    """The earliest sustained deviation at the alerting service or anything it reaches."""
    began = [
        (o.service, o.first)
        for o in seen
        if o.first is not None and (o.verdict == "deviating" or o.signal in _SEEN_FROM_OUTSIDE)
    ]
    path = reachable(seen).get(entry, set()) | {entry}
    traced = any(o.source == "trace" for o in seen)
    on_path = [first for service, first in began if service in path or not traced]
    return min(on_path or [first for _, first in began], default=None)


def _interval(top: Candidate, first_abnormal: int | None) -> tuple[int | None, int | None]:
    """A cause starts no later than the first thing it caused."""
    start = min((t for t in (top.first, first_abnormal) if t is not None), default=None)
    ends = [o.last for o in top.supporting]
    return start, None if None in ends else max((e for e in ends if e is not None), default=None)


# --- calls that leave the inventory ------------------------------------------


def _beyond(leader: Candidate, seen: Sequence[Observation], spec: WindowSpec) -> tuple[Observation, ...]:
    """What the leader may only be waiting for, or failing with. No later than its own work went wrong."""
    own = [o.first for o in leader.supporting if o.signal in OWN_WORK and o.first is not None]
    if not own:
        return ()
    wrong = [
        (o.first, o)
        for o in seen
        if o.signal == "outside_calls"
        and o.service == leader.service
        and o.first is not None
        and o.first <= min(own) + spec.step
    ]
    return tuple(o for _, o in sorted(wrong, key=lambda pair: pair[0]))


# --- changes (SRE-02 AC4) ----------------------------------------------------


def _linked(leader: Candidate, seen: Sequence[Observation], spec: WindowSpec) -> tuple[Observation, ...]:
    """Changes that an observation ties to the leader. Being recent is not enough."""
    suspects = {leader.service, *leader.unreached_by}  # either end of a broken edge can be at fault
    began = leader.first
    linked = []
    for o in seen:
        if o.source == "change" and o.service in suspects and o.first is not None and began is not None:
            # In the comparison window, and before the bucket in which the fault began was over.
            if spec.start <= o.first < began + spec.step:
                linked.append(o)
        elif o.signal == "version" and o.service == leader.service and _only_the_newest_fails(o):
            linked.append(o)
    return tuple(linked)


def _only_the_newest_fails(split: Observation) -> bool:
    *older, newest = split.data["versions"]
    before = sum(v["judged"] for v in older)
    rate = sum(v["errors"] for v in older) / before if before else 0.0
    return MARGINS["error_rate"].exceeded(newest["errors"] / max(1, newest["judged"]), rate)


# --- the next check ----------------------------------------------------------

_ASK_AGAIN: Mapping[Source, str] = {
    "trace": "Which of these services fails on its own, and which only passes on what it calls?",
    "metric": "Which service left its own baseline, and when?",
    "log": "Which service reports errors of its own?",
}


def _next_check(
    contenders: Sequence[Candidate],
    doubt: Doubt | None,
    beyond: Sequence[Observation],
    linked: Sequence[Observation],
    silent: Mapping[str, str],
    seen: Sequence[Observation],
    spec: WindowSpec,
    inventory: Inventory,
) -> NextCheck:
    """The one query that would most reduce the uncertainty, narrowed to the services it is about."""
    names = [c.service for c in contenders] or list(inventory.names)
    later = spec.end + spec.incident * spec.step

    def ask(tool: str, services: Iterable[str], question: str, /, **changed: Any) -> NextCheck:
        about = list(services)
        args = {"services": about, "start": spec.start, "end": spec.end, "step_seconds": spec.step}
        return NextCheck(
            tool=tool, service=about[0] if len(about) == 1 else None, query=question, args=args | changed
        )

    order: tuple[Source, ...] = ("trace", "metric", "log") if contenders else ("metric", "trace", "log")
    for source in order:
        if TOOL_OF[source] in silent:
            return ask(TOOL_OF[source], names, _ASK_AGAIN[source])
    if doubt == "nothing_deviates":
        question = f"Has any service left its baseline by {clock(later)}?"
        return ask("metric_window", names, question, end=later)
    if doubt == "unseen_suspect":
        slow, unseen = names
        return ask("search_logs", [slow], f"Does {slow} depend on {unseen} and wait for it?", query=unseen)
    if doubt is not None:
        question = f"Does one of the two keep failing by {clock(later)} while the other recovers?"
        return ask("trace_sample", names, question, end=later)

    leader = contenders[0]
    name, callers = leader.service, leader.unreached_by
    if hosts := [_host(o.data["address"]) for o in beyond if o.data["address"]]:
        return ask("search_logs", [name], f"What does {name} log about {named(hosts[0])}?", query=hosts[0])
    recorded = not any(o.source == "change" and o.data.get("coverage") == "not_recorded" for o in seen)
    if recorded and not linked:
        about = [name, *callers]
        question = f"What was deployed or reconfigured at {' or '.join(about)} in the last 24 h?"
        return ask("list_changes", about, question, start=spec.end - DAY)
    if callers:
        return ask("search_logs", callers, f"What do the callers log about reaching {name}?", query=name)
    if leader.failure_mode == "connectivity":
        return ask("search_logs", [name], f"What does {name} log about its connections?", query="connection")
    if leader.failure_mode == "application_error":
        return ask("search_logs", [name], "What do the failing requests have in common?", query="error")
    question = f"Is {name} still outside its baseline by {clock(later)}, or has it recovered?"
    return ask("metric_window", [name], question, end=later)


def _host(address: str) -> str:
    """An address as a log line would mention it, short enough to search for."""
    host, _, port = address.rpartition(":")
    return (host if port.isdigit() else address)[:MAX_QUERY]


# --- how good the data is (SRE-03 AC3) ---------------------------------------


def _warnings(evidence: Evidence, spec: WindowSpec, now: int) -> tuple[str, ...]:
    out = []
    if now < spec.end:
        passed = max(0, now - spec.onset) // spec.step
        out.append(
            f"The incident window is still open: {passed} of {spec.incident} minutes had passed. "
            "Investigating again later will see more."
        )
    covered = min(spec.end, now)
    for tool, source in SOURCE_OF.items():
        if source not in SCORING_SOURCES:
            continue
        newest = max((c.data_until for c in evidence.calls if c.tool == tool and c.data_until), default=None)
        if newest is not None and covered - newest >= 2 * spec.step:
            out.append(
                f"{tool} data is stale: it ends at {clock(newest)}, {duration(covered - newest)} before the "
                "window does."
            )
        judged = [
            o for o in evidence.observations if o.source == source and o.verdict in ("deviating", "healthy")
        ]
        unknown = [o for o in evidence.observations if o.source == source and o.verdict == "insufficient"]
        if unknown:
            out.append(
                f"{tool} could not judge {len(unknown)} of {len(judged) + len(unknown)} comparisons: "
                f"{_by_signal(unknown)}."
            )
        thin = [o for o in judged if o.partial]
        if thin:
            [(note, _)] = Counter(n for o in thin for n in o.data.get("notes", ())).most_common(1) or [
                ("", 0)
            ]
            samples = sum(o.sample_size for o in judged)
            out.append(
                f"{tool} data is partial for {len(thin)} of {len(judged)} comparisons"
                f"{f', most often because {note}' if note else ''} ({samples:,} samples in all)."
            )
    out += [o.summary for o in evidence.observations if o.data.get("coverage") == "not_recorded"]
    return tuple(out)


def _by_signal(claims: Iterable[Observation]) -> str:
    about: dict[str, list[str]] = {}
    for o in claims:
        names = about.setdefault(signal_name(o.signal), [])
        names.append(f"{o.peer} → {o.service}" if o.peer else str(o.service))
    return "; ".join(
        f"{signal} of {', '.join(names[:NAMED])}{f' and {len(names) - NAMED} more' if names[NAMED:] else ''}"
        for signal, names in about.items()
    )
