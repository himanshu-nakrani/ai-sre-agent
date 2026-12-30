"""Tool results become observations (SPEC §5.3 step 4). Pure: the same result always gives the same rows."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import replace
from hashlib import sha256
from statistics import median
from typing import Any

from sre_agent.domain.observation import Observation, ObservationVerdict, Source
from sre_agent.domain.windows import (
    MARGINS,
    MIN_BASELINE_BUCKETS,
    MIN_RUN,
    Comparison,
    WindowSpec,
    compare,
    gaps,
)
from sre_agent.evidence.words import clock, duration, named, percent, quantity, quoted, relative, signal_name
from sre_agent.telemetry.records import UNITS
from sre_agent.tools.results import (
    AddressUse,
    CallPath,
    ChangeList,
    Failure,
    LogSearch,
    LogService,
    MetricWindow,
    OutsideCalls,
    RouteUse,
    ServiceSpans,
    ToolResult,
    TraceSample,
    UntracedService,
    VersionUse,
)

MIN_CALLS = 10  # below this many calls in a bucket, a rate or a p95 says nothing
TALKATIVE = 10  # lines a minute: whoever writes that many does not fall silent by chance


def observe(result: ToolResult, spec: WindowSpec) -> list[Observation]:
    """Turn one tool result into claims. A result with buckets must be on the comparison's own grid."""
    if isinstance(result, ChangeList):
        return _changes(result, spec)  # changes are points in time, so any look-back will do
    if (result.start, result.end, result.step) != (spec.start, spec.end, spec.step):
        raise ValueError("the result covers a different window than the comparison")
    match result:
        case MetricWindow():
            return _metrics(result, spec)
        case TraceSample():
            return _traces(result, spec)
        case LogSearch():
            return _logs(result, spec)
        case _:
            raise TypeError(f"no observations are defined for {type(result).__name__}")


# --- metrics -----------------------------------------------------------------


def _metrics(result: MetricWindow, spec: WindowSpec) -> list[Observation]:
    enough = max(1, math.ceil(result.step / result.resolution_s / 2))
    out: list[Observation] = []
    for series in result.series:
        label = signal_name(series.signal, series.stat)
        if series.signal == "request_rate":
            out.append(_request_rate(series.service, series.values, series.samples, enough, spec))
            continue
        found = compare(
            series.values,
            series.samples,
            spec,
            MARGINS[series.signal],
            min_samples=enough,
            until=result.data_until,
        )
        out.append(
            _compared(
                "metric", series.signal, series.service, f"{series.service} {label}", series.unit, found, spec
            ).model_copy(update={"data": _data(found, series.unit, series.values, stat=series.stat)})
        )
    for gap in result.missing:
        out.append(
            _claim(
                "metric",
                gap.signal,
                gap.service,
                "insufficient",
                f"{gap.service} {signal_name(gap.signal)}: no data in this window. Missing is not zero.",
                spec,
                partial=True,
            )
        )
    return out


def _request_rate(
    service: str, values: Sequence[float | None], samples: Sequence[int], enough: int, spec: WindowSpec
) -> Observation:
    values = [v if n >= enough else None for v, n in zip(values, samples, strict=True)]
    before = _mean([v for v in values[: spec.baseline] if v is not None])
    during = _mean([v for v in values[spec.baseline :] if v is not None])
    unit, notes = UNITS["request_rate"], list(gaps(samples, spec, enough))
    return _claim(
        "metric",
        "request_rate",
        service,
        "context",
        f"{service} traffic: {quantity(before, unit)} before the alert, {quantity(during, unit)} after.",
        spec,
        sample_size=sum(samples),
        partial=bool(notes),
        data={
            "baseline": before,
            "incident": during,
            "unit": unit,
            "notes": notes,
            "values": _rounded(values),
        },
    )


# --- traces ------------------------------------------------------------------


def _traces(result: TraceSample, spec: WindowSpec) -> list[Observation]:
    out: list[Observation] = []
    for path in result.paths:
        out += _path(path, spec, result.data_until)
    for service in result.services:
        out += _service(service, spec, result.data_until)
    out += [_untraced(service, spec) for service in result.untraced]
    out += [_route(route, spec, result.data_until) for route in result.routes]
    out += [_outside(calls, spec, result.data_until) for calls in result.outside]
    if result.sampled:
        note = "the trace source returned a sample, not every trace"
        out = [
            o.model_copy(
                update={"partial": True, "data": {**o.data, "notes": [*o.data.get("notes", []), note]}}
            )
            for o in out
        ]
    return out


def _path(path: CallPath, spec: WindowSpec, until: int | None) -> list[Observation]:
    """A call can fail or take long on its way, or because of what the callee does with it."""
    failing, rates = _failing(path.errors, path.judged, path.calls, "calls", spec, until)
    out = [
        _error_rate(
            "call_errors",
            path.callee,
            f"{path.caller} → {path.callee} calls failing on this edge",
            failing,
            rates,
            path.failures,
            path.judged,
            spec,
            peer=path.caller,
        )
    ]
    out += _call_time(path, spec, until)
    returned, rates = _failing(path.passed_up, path.judged, path.calls, "calls", spec, until)
    if returned.verdict == "deviating":
        out.append(
            _claim(
                "trace",
                "returned_errors",
                path.callee,
                "context",
                f"{path.callee} returned errors or answered too late on {percent(returned.incident)} of "
                f"calls from {path.caller}. That began in {path.callee} or further down, not on this edge.",
                spec,
                peer=path.caller,
                first=returned.first,
                last=returned.last,
                sample_size=returned.samples,
                partial=returned.partial,
                data=_data(returned, "fraction of calls", rates),
            )
        )
    out += _addresses(path, spec)
    out += _unmatched(path, spec)
    return out


def _call_time(path: CallPath, spec: WindowSpec, until: int | None) -> list[Observation]:
    """The time a call spends on its way, or all of its time where no server span tells the two apart."""
    way = _slow(path.gap_p95_ms, path.gap_samples, spec, until)
    alone = [*path.latency_p95_ms[: spec.baseline], *path.unmatched_p95_ms[spec.baseline :]]
    calls = [*path.calls[: spec.baseline], *path.unmatched[spec.baseline :]]
    unanswered = _slow(alone, calls, spec, until)

    edge = f"{path.caller} → {path.callee}"
    if not _judged_by_all_of_it(path, way, unanswered, spec):
        subject, found, values, measures = f"{edge} time between caller and callee, p95", way, None, "gap"
    else:
        subject, found, values, measures = f"{edge} call time, p95", unanswered, alone, "call"
    claim = _compared("trace", "call_latency", path.callee, subject, "ms", found, spec, peer=path.caller)
    if measures == "call" and path.callee_traced:
        what = f" Counted since the alert are calls with no {path.callee} server span, so nothing shows what "
        claim = claim.model_copy(update={"summary": f"{claim.summary}{what}{path.callee} did with them."})
    data = _data(found, "ms", path.gap_p95_ms if values is None else values, measures=measures)
    out = [claim.model_copy(update={"data": data})]

    waited = _slow(path.latency_p95_ms, path.calls, spec, until)
    if measures == "gap" and found.verdict == "healthy" and waited.verdict == "deviating":
        out.append(
            _claim(
                "trace",
                "returned_slowly",
                path.callee,
                "context",
                f"{path.callee} took {quantity(waited.incident, 'ms')} to answer {path.caller}, p95, instead "
                f"of {quantity(waited.baseline, 'ms')}. The time was spent in {path.callee} or further down, "
                "not on the way there.",
                spec,
                peer=path.caller,
                first=waited.first,
                last=waited.last,
                sample_size=waited.samples,
                partial=waited.partial,
                data=_data(waited, "ms", path.latency_p95_ms),
            )
        )
    return out


def _judged_by_all_of_it(path: CallPath, way: Comparison, unanswered: Comparison, spec: WindowSpec) -> bool:
    """Whether calls that nobody is known to have served say more than the time on the way of the others."""
    if not path.callee_traced:
        return True
    if way.verdict == "deviating":
        return False
    if unanswered.verdict == "deviating":
        return way.verdict == "insufficient" or _more_are_unmatched(path, spec)
    return way.verdict == "insufficient" and not way.abnormal and unanswered.verdict == "healthy"


def _addresses(path: CallPath, spec: WindowSpec) -> list[Observation]:
    """A caller dialling an address its callee is not registered at.

    Evidence only if it is new and does not work. One that works says that nobody updated the list.
    """
    if not path.unknown_addresses:
        return []
    wrong = [use for use in path.unknown_addresses if _leads_nowhere(use, path, spec)]
    shown = wrong or path.unknown_addresses
    dialled = "; ".join(f"{named(use.address)} ({_history(use, path, spec)})" for use in shown)
    notes = list(gaps(path.calls, spec))
    return [
        _claim(
            "trace",
            "address_mismatch",
            path.callee,
            "deviating" if wrong else "context",
            f"{path.caller} calls {path.callee} at an address that is not registered for it: {dialled}."
            f"{'' if wrong else ' The registered list may be out of date.'}",
            spec,
            peer=path.caller,
            first=min((use.first for use in wrong), default=None),
            sample_size=sum(use.calls for use in shown),
            partial=bool(notes),
            data={"addresses": [use.model_dump() for use in shown], "notes": notes},
        )
    ]


def _leads_nowhere(use: AddressUse, path: CallPath, spec: WindowSpec) -> bool:
    in_use = use.last >= spec.onset and _is_new(use, path, spec)
    return in_use and use.judged >= MIN_CALLS and 2 * use.failed >= use.judged


def _is_new(use: AddressUse, path: CallPath, spec: WindowSpec) -> bool:
    before = [n for i, n in enumerate(path.calls) if spec.start + (i + 1) * spec.step <= use.first]
    return sum(1 for n in before if n) >= MIN_BASELINE_BUCKETS


def _history(use: AddressUse, path: CallPath, spec: WindowSpec) -> str:
    if use.last < spec.onset:
        when = "not dialled since the alert"
    elif _is_new(use, path, spec):
        when = f"first dialled at {clock(use.first)}"
    elif use.first < spec.onset:
        when = "already in use before the alert"
    else:
        when = "too few earlier calls to tell whether it is new"
    if not use.judged:
        return f"{when}, not recorded whether its {use.calls} calls failed"
    return f"{when}, {use.failed} of {use.judged} calls to it failed"


def _unmatched(path: CallPath, spec: WindowSpec) -> list[Observation]:
    if not path.callee_traced or not _more_are_unmatched(path, spec):
        return []  # where no call has a server span, there is nothing to miss
    calls_before, calls_after = _split(path.calls, spec)
    lost_before, lost_after = _split(path.unmatched, spec)
    before, after = _share(lost_before, calls_before), _share(lost_after, calls_after)
    notes = list(gaps(path.calls, spec))
    return [
        _claim(
            "trace",
            "unmatched_calls",
            path.callee,
            "context",
            f"{lost_after} of {calls_after} calls from {path.caller} have no {path.callee} server span "
            f"({percent(before)} had none in the baseline). Missing spans alone are inconclusive: the call "
            "may not have arrived, or its span may have been lost.",
            spec,
            peer=path.caller,
            sample_size=calls_after,
            partial=bool(notes),
            data={"baseline": before, "incident": after, "unit": "fraction of calls", "notes": notes},
        )
    ]


def _more_are_unmatched(path: CallPath, spec: WindowSpec) -> bool:
    calls_before, calls_after = _split(path.calls, spec)
    lost_before, lost_after = _split(path.unmatched, spec)
    before, after = _share(lost_before, calls_before), _share(lost_after, calls_after)
    return after is not None and MARGINS["error_rate"].exceeded(after, before or 0.0)


def _service(service: ServiceSpans, spec: WindowSpec, until: int | None) -> list[Observation]:
    errors, time = _own_errors(service, spec, until), _own_time(service, spec, until)
    out = [errors, time, *_for_some(service, errors.verdict, time.verdict, spec, until)]
    if len(service.versions) > 1:
        notes = list(gaps(service.requests, spec))
        out.append(
            _claim(
                "trace",
                "version",
                service.service,
                "context",
                f"{service.service} ran more than one version. "
                f"{'; '.join(_version(v, service.service) for v in service.versions)}.",
                spec,
                first=service.versions[-1].first,
                sample_size=sum(v.requests for v in service.versions),
                partial=bool(notes),
                data={"versions": [v.model_dump() for v in service.versions], "notes": notes},
            )
        )
    return out


def _version(use: VersionUse, service: str) -> str:
    said = (
        f"{use.errors} of {use.judged} requests failed inside {service}"
        if use.judged
        else f"{use.requests} requests, and whether they failed was not recorded"
    )
    return f"{named(use.version)} from {clock(use.first)}: {said}"


def _own_errors(service: ServiceSpans, spec: WindowSpec, until: int | None) -> Observation:
    judged, requests = service.judged, service.requests
    found, rates = _failing(service.own_errors, judged, requests, "requests", spec, until)
    if strays := sum(service.unlinked_failures):
        # Nobody knows which requests these failed calls belong to. Each may be why one of them failed.
        rest = [max(0, n - s) for n, s in zip(service.own_errors, service.unlinked_failures, strict=True)]
        surely, _ = _failing(rest, judged, requests, "requests", spec, until)
        why = f"{strays:,} of its failed calls lost their parent span and may be the reason"
        if surely.verdict != found.verdict:
            found = _undecided(found, why)
        elif found.verdict == "deviating":
            found = replace(found, notes=(f"{why} for some of them", *found.notes))
    subject = f"{service.service} requests failing inside {service.service}"
    return _error_rate("own_errors", service.service, subject, found, rates, service.failures, judged, spec)


def _own_time(service: ServiceSpans, spec: WindowSpec, until: int | None) -> Observation:
    name = service.service
    if service.own_time_known:
        found = _slow(service.own_p95_ms, service.requests, spec, until)
        subject = f"{name} own processing time, p95"
        claim = _compared("trace", "own_latency", name, subject, "ms", found, spec)
        return claim.model_copy(update={"data": _data(found, "ms", service.own_p95_ms)})
    why = f"{service.calls_unlinked:,} of {service.calls_made:,} of its calls lost their parent span"
    return _claim(
        "trace",
        "own_latency",
        name,
        "insufficient",
        f"{name} own processing time cannot be judged: {why}. Nobody knows which requests waited for them.",
        spec,
        partial=True,
        data={"notes": [why]},
    )


def _for_some(
    service: ServiceSpans,
    errors: ObservationVerdict,
    time: ObservationVerdict,
    spec: WindowSpec,
    until: int | None,
) -> list[Observation]:
    """What a service does badly for a single caller, where its work as a whole looks as good as ever.

    A few slow requests among many do not move a p95, and a few failed ones not the rate.
    """
    name, out = service.service, []
    for use in service.callers:
        who = use.caller
        if errors == "healthy" and not any(service.unlinked_failures):
            found, rates = _failing(use.own_errors, use.judged, use.requests, "requests", spec, until)
            if found.verdict == "deviating":
                subject, judged = f"requests from {who} failing inside {name}", service.judged
                claim = _error_rate(
                    "own_errors", name, subject, found, rates, service.failures, judged, spec, peer=who
                )
                out.append(claim)
        if time == "healthy":
            found = _slow(use.own_p95_ms, use.requests, spec, until)
            if found.verdict == "deviating":
                subject = f"{name} own processing time for requests from {who}, p95"
                claim = _compared("trace", "own_latency", name, subject, "ms", found, spec, peer=who)
                out.append(claim.model_copy(update={"data": _data(found, "ms", use.own_p95_ms)}))
    return out


def _untraced(service: UntracedService, spec: WindowSpec) -> Observation:
    name = service.service
    if service.spans:
        said = f"recorded {service.spans:,} spans and no request that it handled"
    elif service.calls:
        said = f"recorded no spans, and its callers recorded {service.calls:,} calls to it"
    else:
        said = "appears in no trace in this window"
    return _claim(
        "trace",
        "own_spans",
        name,
        "insufficient",
        f"{name} {said}. Whether it fails or is slow by itself cannot be judged from traces.",
        spec,
        partial=True,
        data={"notes": ["it recorded no request that it handled"]},
    )


def _route(route: RouteUse, spec: WindowSpec, until: int | None) -> Observation:
    """What users saw. It says that something is wrong, never where, so it is context."""
    subject = f"{named(route.route)} at {route.service}"
    return _traffic("route", subject, "requests", route, {"route": route.route}, spec, until)


def _outside(calls: OutsideCalls, spec: WindowSpec, until: int | None) -> Observation:
    """Calls that leave the inventory. What goes wrong there counts for the service that makes them."""
    where = (
        f"{named(calls.address)}, which is not in the inventory"
        if calls.address
        else f"an unnamed peer ({named(calls.operation) if calls.operation else 'unknown operation'})"
    )
    subject = f"{calls.service} calls to {where}"
    about = {"address": calls.address, "operation": calls.operation}
    return _traffic("outside_calls", subject, "calls", calls, about, spec, until)


def _traffic(
    signal: str,
    subject: str,
    what: str,
    seen: RouteUse | OutsideCalls,
    about: dict[str, Any],
    spec: WindowSpec,
    until: int | None,
) -> Observation:
    """How often something failed and how long it took. It has a beginning only if one of them deviates."""
    errors, rates = _failing(seen.errors, seen.judged, seen.requests, what, spec, until)
    slow = _slow(seen.latency_p95_ms, seen.requests, spec, until)
    firsts = [c.first for c in (errors, slow) if c.verdict == "deviating" and c.first is not None]
    failing = (
        f"{percent(errors.baseline)} → {percent(errors.incident)} of {what} failing"
        if any(seen.judged)
        else f"whether {what} failed was not recorded"
    )
    return _claim(
        "trace",
        signal,
        seen.service,
        "context",
        f"{subject}: {failing}, p95 {quantity(slow.baseline, 'ms')} → {quantity(slow.incident, 'ms')}.",
        spec,
        first=min(firsts, default=None),
        sample_size=sum(seen.requests),
        partial=errors.partial or slow.partial,
        data={
            **about,
            "errors": _data(errors, f"fraction of {what}", rates),
            "latency": _data(slow, "ms", seen.latency_p95_ms),
        },
        detail="|".join(str(value) for value in about.values()),
    )


# --- logs --------------------------------------------------------------------


def _logs(result: LogSearch, spec: WindowSpec) -> list[Observation]:
    covered = _log_coverage(result, spec)
    out: list[Observation] = []
    for service in result.services:
        out += _log_service(service, result, covered, spec)
    if result.truncated:
        note = "the log source returned only part of the matching lines"
        out = [
            o.model_copy(
                update={"partial": True, "data": {**o.data, "notes": [*o.data.get("notes", []), note]}}
            )
            for o in out
        ]
    return out


def _log_coverage(result: LogSearch, spec: WindowSpec) -> list[int]:
    """1 for each bucket the log source covers from end to end, 0 for the others."""
    lines = [sum(n) for n in zip(*(s.lines for s in result.services), strict=True)]
    first = next((i for i, n in enumerate(lines) if n), spec.buckets)
    until = result.data_until if result.data_until is not None else spec.end
    # Few minutes have a line in their last second. One in the last quarter shows that they were covered.
    over = (until + spec.step // 4 - spec.start) // spec.step
    return _heard(lines, [1 if first <= i < over else 0 for i in range(spec.buckets)], spec)


def _usual_lines(lines: Sequence[int], covered: Sequence[int], spec: WindowSpec) -> float:
    before = [n for i, n in enumerate(lines[: spec.baseline]) if covered[i]]
    return median(before) if before else 0.0


def _heard(lines: Sequence[int], covered: Sequence[int], spec: WindowSpec) -> list[int]:
    """The covered buckets without those in which a talkative writer is silent: there, lines are missing.

    Silence from anybody else is a real zero.
    """
    talkative = _usual_lines(lines, covered, spec) >= TALKATIVE
    return [0 if talkative and not n else c for n, c in zip(lines, covered, strict=True)]


def _log_service(
    service: LogService, result: LogSearch, covered: Sequence[int], spec: WindowSpec
) -> list[Observation]:
    name, lines = service.service, sum(service.lines)
    heard = _heard(service.lines, covered, spec)
    since = sum(covered[spec.baseline :])
    silent = since - sum(heard[spec.baseline :])
    usual = _usual_lines(service.lines, covered, spec)
    why = f"it wrote nothing in {silent} of {since} minutes since the alert, and usually writes {usual:.0f}"
    fell_silent = (f"{why} lines a minute",) if silent else ()
    out: list[Observation] = []
    for signal, kind, counts, what in (
        ("error_logs", "own", service.own_failures, "own error lines"),
        ("dependency_logs", "dependency", service.dependency_failures, "lines reporting a failed dependency"),
    ):
        if not lines:
            out.append(
                _claim(
                    "log",
                    signal,
                    name,
                    "insufficient",
                    f"{name} wrote no log lines in this window.",
                    spec,
                    partial=True,
                )
            )
            continue
        margin, normal = MARGINS["error_logs"], _usual_lines(counts, heard, spec)
        # The newest minute may have only begun. It can still get more lines, so too many are too many.
        values = [
            float(n) if known or margin.exceeded(n, normal) else None
            for n, known in zip(counts, heard, strict=True)
        ]
        counted = [int(v is not None) for v in values]
        found = compare(values, counted, spec, margin, min_samples=1, until=result.data_until)
        found = replace(found, notes=(*fell_silent, *found.notes))
        examples = [t for t in service.templates if t.kind == kind]
        obs = _compared("log", signal, name, f"{name} {what}", "lines per minute", found, spec)
        example = f" Most common: {quoted(examples[0].example)} (×{examples[0].count})." if examples else ""
        out.append(
            obs.model_copy(
                update={
                    "summary": obs.summary + example,
                    "sample_size": lines,
                    "data": _data(
                        found,
                        "lines per minute",
                        values,
                        templates=[t.model_dump() for t in examples],
                        mentions=sorted({m for t in examples for m in t.mentions}),
                    ),
                }
            )
        )
    if service.matches is not None and result.query:
        total = sum(service.matches)
        matched = [t for t in service.templates if t.kind == "match"]
        example = f" For example: {quoted(matched[0].example)}." if matched else ""
        notes = [*fell_silent, *gaps(heard, spec)]
        out.append(
            _claim(
                "log",
                "log_matches",
                name,
                "context",
                f"{total} of {lines} {name} lines match {quoted(result.query)}.{example}",
                spec,
                sample_size=lines,
                partial=bool(notes),
                data={"query": result.query, "values": service.matches, "notes": notes},
                detail=result.query,
            )
        )
    return out


# --- changes -----------------------------------------------------------------


def _changes(result: ChangeList, spec: WindowSpec) -> list[Observation]:
    window = {"window_start": result.start, "window_end": result.end}
    if not result.changes:
        recorded = result.coverage == "recorded"
        looked = f"in the {duration(result.end - result.start)} up to {clock(result.end)}"
        text = (
            f"No deploys or config changes were recorded {looked}."
            if recorded
            else "Deploys and config changes are not recorded for this environment, so none can be ruled out."
        )
        data = {"coverage": result.coverage}
        claim = _claim("change", "changes", None, "context", text, spec, partial=not recorded, data=data)
        identity = f"changes:{result.start}-{result.end}"
        return [claim.model_copy(update={**window, "source_event_id": identity})]
    out = []
    for change in result.changes:
        claim = _claim(
            "change",
            change.kind,
            change.service,
            "context",
            f"{change.service} {change.kind}: {quoted(change.summary)}, {relative(change.at, spec.onset)} "
            "the alert. Timing alone is not evidence that it is the cause.",
            spec,
            first=change.at,
            sample_size=1,
            data=change.model_dump(include={"change_id", "version", "at", "summary"}),
        )
        # Its own id, not the window: a longer look-back finds the same change, not another one.
        identity = f"{change.kind}:>{change.service}#{_digest(change.change_id)}"
        out.append(claim.model_copy(update={**window, "source_event_id": identity}))
    return out


# --- building one observation ------------------------------------------------


def _claim(
    source: Source,
    signal: str,
    service: str | None,
    verdict: ObservationVerdict,
    summary: str,
    spec: WindowSpec,
    *,
    peer: str | None = None,
    first: int | None = None,
    last: int | None = None,
    sample_size: int = 0,
    partial: bool = False,
    data: dict[str, Any] | None = None,
    detail: str | None = None,
) -> Observation:
    identity = f"{signal}:{peer or ''}>{service or '*'}:{spec.start}-{spec.end}/{spec.step}"
    if detail is not None:
        identity += f"#{_digest(detail)}"
    return Observation(
        source=source,
        source_event_id=identity,
        service=service,
        peer=peer,
        signal=signal,
        verdict=verdict,
        window_start=spec.start,
        window_end=spec.end,
        first=first,
        last=last,
        summary=summary,
        sample_size=sample_size,
        partial=partial,
        data=data or {},
    )


def _compared(
    source: Source,
    signal: str,
    service: str,
    subject: str,
    unit: str,
    found: Comparison,
    spec: WindowSpec,
    *,
    peer: str | None = None,
) -> Observation:
    before, during = quantity(found.baseline, unit), quantity(found.incident, unit)
    if found.verdict == "deviating":
        ratio = f" ({found.ratio:.1f}×)" if found.ratio is not None else ""
        ended = f" until {clock(found.last)}" if found.last is not None else ""
        text = (
            f"{subject} rose from {before} to {during}{ratio} at {clock(found.first)}{ended}, "
            f"abnormal in {found.abnormal} of {found.incident_buckets} incident buckets"
        )
    elif found.verdict == "healthy":
        text = f"{subject} stayed normal: {during}, baseline {before}"
    else:
        text = f"{subject} cannot be judged: {_why_not(found)}"
    return _claim(
        source,
        signal,
        service,
        found.verdict,
        f"{text}.",
        spec,
        peer=peer,
        first=found.first,
        last=found.last,
        sample_size=found.samples,
        partial=found.partial,
    )


def _why_not(found: Comparison) -> str:
    why = list(found.notes)
    if found.abnormal:
        seen = f"abnormal in {found.abnormal} of {found.incident_buckets} incident buckets"
        why.append(f"{seen}, but not in {MIN_RUN} in a row")
    return "; ".join(why) or "too little data"


def _undecided(found: Comparison, why: str) -> Comparison:
    return replace(
        found, verdict="insufficient", first=None, last=None, run=0, abnormal=0, notes=(why, *found.notes)
    )


def _slow(
    values: Sequence[float | None], samples: Sequence[int], spec: WindowSpec, until: int | None
) -> Comparison:
    return compare(values, samples, spec, MARGINS["latency"], min_samples=MIN_CALLS, until=until)


def _failing(
    part: Sequence[int],
    judged: Sequence[int],
    total: Sequence[int],
    what: str,
    spec: WindowSpec,
    until: int | None,
) -> tuple[Comparison, list[float | None]]:
    """How often something failed, among those that recorded whether they did."""
    rates = _rates(part, judged)
    found = compare(rates, judged, spec, MARGINS["error_rate"], min_samples=MIN_CALLS, until=until)
    if unknown := sum(total) - sum(judged):
        note = f"{unknown:,} of {sum(total):,} {what} recorded no status"
        found = replace(found, notes=(note, *found.notes) if any(judged) else (note,))
    return found, rates


def _error_rate(
    signal: str,
    service: str,
    subject: str,
    found: Comparison,
    rates: Sequence[float | None],
    failures: Sequence[Failure],
    judged: Sequence[int],
    spec: WindowSpec,
    *,
    peer: str | None = None,
) -> Observation:
    obs = _compared("trace", signal, service, subject, "fraction of calls", found, spec, peer=peer)
    extra: dict[str, Any] = {"failures": [f.model_dump() for f in failures], "failure_kind": None}
    summary = obs.summary
    if found.verdict == "deviating" and (cause := _cause(failures, judged, found.first, spec)):
        extra["failure_kind"] = cause.kind
        kind = f"{cause.kind}, code {named(cause.code)}" if cause.code else cause.kind
        said = f"{quoted(cause.message)} ({kind})" if cause.message else f"{kind}, without a message"
        summary += f" Behind the rise: {said}."
    return obs.model_copy(
        update={"summary": summary, "data": _data(found, "fraction of calls", rates, **extra)}
    )


def _cause(
    failures: Sequence[Failure], judged: Sequence[int], since: int | None, spec: WindowSpec
) -> Failure | None:
    """The failure behind a rise: the one that grew, and not one that was always there."""
    if since is None:
        return None
    at = spec.baseline + spec.index(since)
    before, after = sum(judged[:at]), sum(judged[at:])

    def grew(failure: Failure) -> tuple[float, int]:
        usual = sum(failure.per_bucket[:at]) / before if before else 0.0
        return sum(failure.per_bucket[at:]) - usual * after, failure.count

    return max(failures, key=grew, default=None)


# --- numbers and words -------------------------------------------------------


def _data(found: Comparison, unit: str, values: Sequence[float | None], **extra: Any) -> dict[str, Any]:
    return {
        "baseline": found.baseline,
        "incident": found.incident,
        "peak": found.peak,
        "ratio": found.ratio,
        "unit": unit,
        "run": found.run,
        "baseline_buckets": found.baseline_buckets,
        "incident_buckets": found.incident_buckets,
        "notes": list(found.notes),
        "values": _rounded(values),
        **extra,
    }


def _rates(part: Sequence[int], whole: Sequence[int]) -> list[float | None]:
    return [p / w if w else None for p, w in zip(part, whole, strict=True)]


def _rounded(values: Sequence[float | None]) -> list[float | None]:
    return [None if v is None else float(f"{v:.4g}") for v in values]


def _split(counts: Sequence[int], spec: WindowSpec) -> tuple[int, int]:
    return sum(counts[: spec.baseline]), sum(counts[spec.baseline :])


def _share(part: int, whole: int) -> float | None:
    return part / whole if whole else None


def _mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _digest(text: str) -> str:
    return sha256(text.encode()).hexdigest()[:12]
