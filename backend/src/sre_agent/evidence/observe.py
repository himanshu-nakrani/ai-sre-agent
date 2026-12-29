"""Tool results become observations (SPEC §5.3 step 4). Pure: the same result always gives the same rows."""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any

from sre_agent.domain.observation import Observation, ObservationVerdict, Source
from sre_agent.domain.windows import MARGINS, MIN_BASELINE_BUCKETS, Comparison, WindowSpec, compare
from sre_agent.telemetry.records import UNITS
from sre_agent.tools.results import (
    CallPath,
    ChangeList,
    Failure,
    LogSearch,
    LogService,
    MetricWindow,
    RouteUse,
    ServiceSpans,
    ToolResult,
    TraceSample,
)

MIN_CALLS = 10  # below this many calls in a bucket, a rate or a p95 says nothing
MAX_EXAMPLE = 160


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
        label = _label(series.signal, series.stat)
        if series.signal == "request_rate":
            out.append(_request_rate(series.service, series.values, series.samples, spec))
            continue
        found = compare(series.values, series.samples, spec, MARGINS[series.signal], min_samples=enough)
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
                f"{gap.service} {_label(gap.signal)}: no data in this window. Missing does not mean zero.",
                spec,
                partial=True,
            )
        )
    return out


def _request_rate(
    service: str, values: Sequence[float | None], samples: Sequence[int], spec: WindowSpec
) -> Observation:
    before = _mean([v for v in values[: spec.baseline] if v is not None])
    during = _mean([v for v in values[spec.baseline :] if v is not None])
    unit = UNITS["request_rate"]
    return _claim(
        "metric",
        "request_rate",
        service,
        "context",
        f"{service} traffic: {_quantity(before, unit)} before the alert, {_quantity(during, unit)} after.",
        spec,
        sample_size=sum(samples),
        partial=before is None or during is None,
        data={"baseline": before, "incident": during, "unit": unit, "values": _rounded(values)},
    )


# --- traces ------------------------------------------------------------------


def _traces(result: TraceSample, spec: WindowSpec) -> list[Observation]:
    out: list[Observation] = []
    for path in result.paths:
        out += _path(path, spec)
    for service in result.services:
        out += _service(service, spec)
    out += [_route(route, spec) for route in result.routes]
    if result.sampled:
        note = "the trace source returned a sample, not every trace"
        out = [
            o.model_copy(
                update={"partial": True, "data": {**o.data, "notes": [*o.data.get("notes", []), note]}}
            )
            for o in out
        ]
    return out


def _path(path: CallPath, spec: WindowSpec) -> list[Observation]:
    edge = f"{path.caller} → {path.callee}"
    out = [
        _error_rate(
            "call_errors",
            path.callee,
            path.caller,
            f"{edge} calls failing on this edge",
            path.errors,
            path.calls,
            path.failures,
            spec,
        )
    ]

    if path.callee_traced:
        values, samples, what = path.gap_p95_ms, path.gap_samples, "time between caller and callee, p95"
    else:
        values, samples, what = path.latency_p95_ms, path.calls, "call time, p95"
    found = compare(values, samples, spec, MARGINS["latency"], min_samples=MIN_CALLS)
    out.append(
        _compared(
            "trace", "call_latency", path.callee, f"{edge} {what}", "ms", found, spec, peer=path.caller
        ).model_copy(
            update={"data": _data(found, "ms", values, measures="gap" if path.callee_traced else "call")}
        )
    )

    returned = compare(
        _rates(path.passed_up, path.calls), path.calls, spec, MARGINS["error_rate"], min_samples=MIN_CALLS
    )
    if returned.verdict == "deviating":
        out.append(
            _claim(
                "trace",
                "returned_errors",
                path.callee,
                "context",
                f"{path.callee} returned errors on {_percent(returned.incident)} of calls from "
                f"{path.caller}. They began in {path.callee} or further down, not on this edge.",
                spec,
                peer=path.caller,
                first=returned.first,
                last=returned.last,
                sample_size=returned.samples,
                data=_data(returned, "fraction of calls", _rates(path.passed_up, path.calls)),
            )
        )
    out += _addresses(path, spec)
    out += _unmatched(path, spec)
    return out


def _addresses(path: CallPath, spec: WindowSpec) -> list[Observation]:
    """A caller dialling an address its callee does not own. Only a new one is evidence."""
    if not path.unknown_addresses:
        return []
    uses = path.unknown_addresses
    first, last, calls = min(u.first for u in uses), max(u.last for u in uses), sum(u.calls for u in uses)
    earlier = sum(1 for i, n in enumerate(path.calls) if n and spec.start + (i + 1) * spec.step <= first)
    is_new = earlier >= MIN_BASELINE_BUCKETS and last >= spec.onset
    dialled = ", ".join(u.address for u in uses)
    history = (
        f"first seen at {clock(first)}"
        if is_new
        else "but it was already in use before the incident, so the registered list may be out of date"
    )
    return [
        _claim(
            "trace",
            "address_mismatch",
            path.callee,
            "deviating" if is_new else "context",
            f"{path.caller} dialled {dialled} for {path.callee}, which is not a registered address of "
            f"{path.callee}; {history} ({calls} calls).",
            spec,
            peer=path.caller,
            first=first if is_new else None,
            sample_size=calls,
            data={"addresses": [u.model_dump() for u in uses]},
        )
    ]


def _unmatched(path: CallPath, spec: WindowSpec) -> list[Observation]:
    if not path.callee_traced:
        return []  # this service never emits server spans, so there is nothing to miss
    calls_before, calls_after = _split(path.calls, spec)
    lost_before, lost_after = _split(path.unmatched, spec)
    before, after = _share(lost_before, calls_before), _share(lost_after, calls_after)
    if after is None or not MARGINS["error_rate"].exceeded(after, before or 0.0):
        return []
    return [
        _claim(
            "trace",
            "unmatched_calls",
            path.callee,
            "context",
            f"{lost_after} of {calls_after} calls from {path.caller} have no {path.callee} server span "
            f"({_percent(before)} had none in the baseline). Missing spans alone are inconclusive: the call "
            "may not have arrived, or its span may have been lost.",
            spec,
            peer=path.caller,
            sample_size=calls_after,
            data={"baseline": before, "incident": after, "unit": "fraction of calls"},
        )
    ]


def _service(service: ServiceSpans, spec: WindowSpec) -> list[Observation]:
    name = service.service
    out = [
        _error_rate(
            "own_errors",
            name,
            None,
            f"{name} requests failing inside {name}",
            service.own_errors,
            service.requests,
            service.failures,
            spec,
        )
    ]
    if service.own_time_known:
        found = compare(service.own_p95_ms, service.requests, spec, MARGINS["latency"], min_samples=MIN_CALLS)
        out.append(
            _compared(
                "trace", "own_latency", name, f"{name} own processing time, p95", "ms", found, spec
            ).model_copy(update={"data": _data(found, "ms", service.own_p95_ms)})
        )
    if len(service.versions) > 1:
        seen = "; ".join(
            f"{v.version} from {clock(v.first)}: {v.errors} of {v.requests} requests failed"
            for v in service.versions
        )
        out.append(
            _claim(
                "trace",
                "version",
                name,
                "context",
                f"{name} ran more than one version. {seen}.",
                spec,
                first=service.versions[-1].first,
                sample_size=sum(v.requests for v in service.versions),
                data={"versions": [v.model_dump() for v in service.versions]},
            )
        )
    return out


def _route(route: RouteUse, spec: WindowSpec) -> Observation:
    """What users saw. It says that something is wrong, never where, so it is context."""
    errors = compare(
        _rates(route.errors, route.requests),
        route.requests,
        spec,
        MARGINS["error_rate"],
        min_samples=MIN_CALLS,
    )
    slow = compare(route.latency_p95_ms, route.requests, spec, MARGINS["latency"], min_samples=MIN_CALLS)
    firsts = [c.first for c in (errors, slow) if c.verdict == "deviating" and c.first is not None]
    return _claim(
        "trace",
        "route",
        route.service,
        "context",
        f"{route.route} at {route.service}: {_percent(errors.baseline)} → {_percent(errors.incident)} of "
        f"requests failing, p95 {_quantity(slow.baseline, 'ms')} → {_quantity(slow.incident, 'ms')}.",
        spec,
        first=min(firsts, default=None),
        sample_size=sum(route.requests),
        partial=errors.partial,
        data={
            "route": route.route,
            "errors": _data(errors, "fraction of requests", _rates(route.errors, route.requests)),
            "latency": _data(slow, "ms", route.latency_p95_ms),
        },
        detail=route.route,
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
    """1 for each bucket the log source covers. Silence from one service inside that range is a real zero."""
    written = [i for service in result.services for i, n in enumerate(service.lines) if n]
    if not written:
        return [0] * spec.buckets
    until = result.data_until if result.data_until is not None else spec.end
    last = max(max(written), min(spec.buckets - 1, (until - spec.start) // spec.step))
    return [1 if min(written) <= i <= last else 0 for i in range(spec.buckets)]


def _log_service(
    service: LogService, result: LogSearch, covered: Sequence[int], spec: WindowSpec
) -> list[Observation]:
    name, lines = service.service, sum(service.lines)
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
        values = [float(n) if covered[i] else None for i, n in enumerate(counts)]
        found = compare(values, covered, spec, MARGINS["error_logs"], min_samples=1)
        examples = [t for t in service.templates if t.kind == kind]
        obs = _compared("log", signal, name, f"{name} {what}", "lines per minute", found, spec)
        example = f' Most common: "{_clip(examples[0].example)}" (×{examples[0].count}).' if examples else ""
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
        example = f' For example: "{_clip(matched[0].example)}".' if matched else ""
        out.append(
            _claim(
                "log",
                "log_matches",
                name,
                "context",
                f'{total} of {lines} {name} lines match "{_clip(result.query)}".{example}',
                spec,
                sample_size=lines,
                data={"query": result.query, "values": service.matches},
                detail=result.query,
            )
        )
    return out


# --- changes -----------------------------------------------------------------


def _changes(result: ChangeList, spec: WindowSpec) -> list[Observation]:
    window = {"window_start": result.start, "window_end": result.end}
    if not result.changes:
        recorded = result.coverage == "recorded"
        looked = f"in the {_duration(result.end - result.start)} up to {clock(result.end)}"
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
            f"{change.service} {change.kind}: {change.summary}, {_relative(change.at, spec.onset)} the alert. "
            "Timing alone is not evidence that it is the cause.",
            spec,
            first=change.at,
            sample_size=1,
            data={"change_id": change.change_id, "version": change.version, "at": change.at},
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
    before, during = _quantity(found.baseline, unit), _quantity(found.incident, unit)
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
        text = f"{subject} cannot be judged"
    partial = f" (partial: {'; '.join(found.notes)})" if found.notes else ""
    return _claim(
        source,
        signal,
        service,
        found.verdict,
        f"{text}{partial}.",
        spec,
        peer=peer,
        first=found.first,
        last=found.last,
        sample_size=found.samples,
        partial=found.partial,
    )


def _error_rate(
    signal: str,
    service: str,
    peer: str | None,
    subject: str,
    errors: Sequence[int],
    totals: Sequence[int],
    failures: Sequence[Failure],
    spec: WindowSpec,
) -> Observation:
    rates = _rates(errors, totals)
    found = compare(rates, totals, spec, MARGINS["error_rate"], min_samples=MIN_CALLS)
    obs = _compared("trace", signal, service, subject, "fraction of calls", found, spec, peer=peer)
    extra: dict[str, Any] = {"failures": [f.model_dump() for f in failures], "failure_kind": None}
    summary = obs.summary
    if found.verdict == "deviating" and (cause := _cause(failures, found.first)):
        extra["failure_kind"] = cause.kind
        said = ": ".join(part for part in (cause.code, _clip(cause.message)) if part)
        summary += f" Most common failure ({cause.kind}): {said or 'no message recorded'}."
    return obs.model_copy(
        update={"summary": summary, "data": _data(found, "fraction of calls", rates, **extra)}
    )


def _cause(failures: Sequence[Failure], since: int | None) -> Failure | None:
    """The failure behind a rise: one that began with it, not a trickle that was always there."""
    if since is None:
        return None
    return max(failures, key=lambda f: (f.last >= since, f.first >= since, f.count), default=None)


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


def _label(signal: str, stat: str = "") -> str:
    words = {
        "error_rate": "error rate",
        "latency": f"latency {stat}".strip(),
        "cpu": "CPU",
        "memory": "memory",
        "disk_io": "disk I/O",
        "sockets": "open sockets",
        "request_rate": "traffic",
    }
    return words.get(signal, signal)


def clock(ts: int | None) -> str:
    return "an unknown time" if ts is None else datetime.fromtimestamp(ts, UTC).strftime("%H:%M:%SZ")


def _duration(seconds: int) -> str:
    minutes = round(seconds / 60)
    return f"{minutes} min" if minutes < 100 else f"{seconds / 3600:.3g} h"


def _relative(at: int, onset: int) -> str:
    if abs(onset - at) < 30:
        return "at the time of"
    return f"{_duration(abs(onset - at))} {'before' if at < onset else 'after'}"


def _digest(text: str) -> str:
    return sha256(text.encode()).hexdigest()[:12]


def _percent(value: float | None) -> str:
    return "unknown" if value is None else f"{value * 100:.3g}%"


def _quantity(value: float | None, unit: str) -> str:
    if value is None:
        return "unknown"
    if unit.startswith("fraction of"):
        return _percent(value)
    if unit.startswith("%"):
        return f"{value:.3g}{unit}"
    if unit.startswith("bytes"):
        rate = unit.removeprefix("bytes")
        for size, name in ((1e9, "GB"), (1e6, "MB"), (1e3, "kB")):
            if value >= size:
                return f"{value / size:.3g} {name}{rate}"
        return f"{value:.3g} B{rate}"
    return f"{value:.3g} {unit}" if value < 1000 else f"{value:,.0f} {unit}"


def _clip(text: str | None) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= MAX_EXAMPLE else text[: MAX_EXAMPLE - 1] + "…"
