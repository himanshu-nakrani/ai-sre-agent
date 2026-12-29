"""Normalised telemetry in, bounded summaries out. Pure, and shared by every adapter."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

import polars as pl

from sre_agent.telemetry.backend import ChangeData, LogData, MetricData, SpanData
from sre_agent.telemetry.records import UNITS
from sre_agent.tools.results import (
    AddressUse,
    CallPath,
    Change,
    ChangeList,
    Exemplar,
    ExemplarSpan,
    Failure,
    FailureKind,
    LogSearch,
    LogService,
    LogTemplate,
    MetricSeries,
    MetricWindow,
    MissingSeries,
    RouteUse,
    ServiceSpans,
    TraceSample,
    VersionUse,
)

US = 1_000_000
TOP = 5
MAX_ROUTES = 10
MAX_EXEMPLARS = 5
MAX_EXEMPLAR_SPANS = 100
MAX_TEXT = 300
MAX_INTERNAL_DEPTH = 12
ORPHAN_TOLERANCE = 0.01  # a few calls lose their parent at the edge of any window
MIN_ROUTE_SHARE = 0.005

_NOISE = r"(?i)grpc\.health\.v1|opentelemetry\.proto\.collector|/_?healthz?\b|/readyz?\b|/livez\b"
_CONNECTION_CODES = {"14", "UNAVAILABLE", "502", "503"}
_TIMEOUT_CODES = {"4", "DEADLINE_EXCEEDED", "504"}
_CONNECTION = re.compile(
    r"(?i)connection (refused|reset|closed|error)|no such host|dial tcp|error while dialing|unreachable|"
    r"econnrefused|enotfound|name resolution|name or service not known|no healthy upstream|failed to connect"
)
_FAILURE_WORDS = (
    r"(?i)\b(error|exception|failed|failure|fatal|panic|traceback|refused|unavailable|"
    r"timed ?out|timeout|unhandled|could not|cannot)\b"
)
_DEPENDENCY_WORDS = (
    r"(?i)rpc error|code = \w+|statuscode\.|unavailable|deadline.?exceeded|"
    r"connection (refused|reset|closed|error)|"
    r"no such host|dial tcp|error while dialing|no healthy upstream|econnrefused|enotfound|etimedout|"
    r"failed to connect|could not (reach|connect)|upstream|name or service not known"
)
_LEVELS = {
    "trace": "debug",
    "debug": "debug",
    "information": "info",
    "info": "info",
    "notice": "info",
    "warning": "warn",
    "warn": "warn",
    "err": "error",
    "error": "error",
    "severe": "error",
    "critical": "fatal",
    "fatal": "fatal",
    "panic": "fatal",
}


# --- shared helpers ----------------------------------------------------------


def _bucket(column: str, start: int, step: int, scale: int = 1) -> pl.Expr:
    return ((pl.col(column) - start * scale) // (step * scale)).cast(pl.Int32).alias("bucket")


def _p95(expr: pl.Expr) -> pl.Expr:
    """The ``ceil(0.95 n)``-th ordered value (SPEC §11.5), null when there is nothing to order."""
    values = expr.drop_nulls().sort()
    return values.get((values.len() * 95 + 99) // 100 - 1, null_on_oob=True)


def _ms(value: float | None) -> float | None:
    return None if value is None else round(value / 1000, 3)


def _spread[T](rows: Iterable[tuple[int, T]], buckets: int, default: T) -> list[T]:
    out = [default] * buckets
    for bucket, value in rows:
        out[bucket] = value
    return out


def mask(text: str) -> str:
    """Collapse the parts of a message that change from line to line."""
    text = re.sub(r"[\w.+-]+@[\w-]+\.[\w.-]+", "<email>", text)
    text = re.sub(r"\b[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\b", "#", text)
    text = re.sub(r"\b(?:0x)?[0-9a-fA-F]{8,}\b", "#", text)
    text = re.sub(r"\d+(?:\.\d+)?", "#", text)
    return " ".join(text.split())[:MAX_TEXT]


def failure_kind(code: str | None, message: str | None) -> FailureKind:
    if (code or "") in _TIMEOUT_CODES:
        return "timeout"
    if (code or "") in _CONNECTION_CODES or _CONNECTION.search(message or ""):
        return "connection"
    return "application"


# --- metrics -----------------------------------------------------------------


def summarise_metrics(
    data: MetricData, *, services: Sequence[str], signals: Sequence[str], start: int, end: int, step: int
) -> MetricWindow:
    buckets = (end - start) // step
    grouped = (
        data.frame.filter(
            pl.col("ts").is_between(start, end, closed="left")
            & pl.col("service").is_in(list(services))
            & pl.col("signal").is_in(list(signals))
            & pl.col("value").is_not_null()
            & pl.col("value").is_finite()
        )
        .group_by("service", "signal", _bucket("ts", start, step))
        .agg(pl.col("value").median(), pl.len().alias("n"))
    )
    found: dict[tuple[str, str], list[tuple[int, float, int]]] = {}
    for service, signal, bucket, value, n in grouped.iter_rows():
        found.setdefault((service, signal), []).append((bucket, value, n))

    series: list[MetricSeries] = []
    missing: list[MissingSeries] = []
    for service in services:
        for signal in signals:
            rows = found.get((service, signal))
            if rows is None:
                missing.append(MissingSeries(service=service, signal=signal))
                continue
            series.append(
                MetricSeries(
                    service=service,
                    signal=signal,
                    stat=data.latency_stat if signal == "latency" else "median",
                    unit=UNITS[signal],
                    values=_spread(((b, v) for b, v, _ in rows), buckets, None),
                    samples=_spread(((b, n) for b, _, n in rows), buckets, 0),
                )
            )
    return MetricWindow(
        start=start,
        end=end,
        step=step,
        data_until=data.data_until,
        resolution_s=data.resolution_s,
        series=series,
        missing=missing,
    )


# --- traces ------------------------------------------------------------------


def summarise_spans(
    data: SpanData, *, known_addresses: Mapping[str, Sequence[str]], start: int, end: int, step: int
) -> TraceSample:
    buckets = (end - start) // step
    frame = data.frame.filter(
        pl.col("start_us").is_between(start * US, end * US, closed="left")
        & ~pl.col("operation").fill_null("").str.contains(_NOISE)
    ).with_columns(_bucket("start_us", start, step, US), (pl.col("start_us") // US).alias("at"))

    servers = frame.filter(pl.col("kind") == "server")
    owned = _with_owner(frame)
    calls = _calls(owned, servers)
    handled = _handled(servers, owned)
    traced = set(servers["service"].unique())

    return TraceSample(
        start=start,
        end=end,
        step=step,
        data_until=data.data_until,
        traces=frame["trace_id"].n_unique(),
        spans=frame.height,
        sampled=data.sampled,
        paths=_paths(calls, traced, known_addresses, buckets),
        services=_services(handled, owned, buckets),
        routes=_routes(servers, frame, buckets),
        exemplars=_exemplars(frame),
    )


def _with_owner(frame: pl.DataFrame) -> pl.DataFrame:
    """Client and internal spans with ``owner``: the server span whose request they belong to, or null."""
    parents = frame.select(
        "trace_id",
        pl.col("span_id").alias("owner"),
        pl.col("parent_id").alias("up"),
        pl.col("kind").alias("owner_kind"),
    )
    rows = frame.filter(pl.col("kind") != "server").with_columns(pl.col("parent_id").alias("owner"))
    for _ in range(MAX_INTERNAL_DEPTH):
        rows = rows.join(parents, on=["trace_id", "owner"], how="left")
        climbing = pl.col("owner_kind").is_in(["internal", "client"])
        if not rows.select(climbing.any()).item():
            break
        rows = rows.with_columns(pl.when(climbing).then("up").otherwise("owner").alias("owner")).drop(
            "up", "owner_kind"
        )
    if "owner_kind" not in rows.columns:
        rows = rows.join(parents, on=["trace_id", "owner"], how="left")
    owner = pl.when(pl.col("owner_kind") == "server").then("owner").otherwise(None).alias("owner")
    return rows.with_columns(owner).drop("up", "owner_kind")


def _calls(owned: pl.DataFrame, servers: pl.DataFrame) -> pl.DataFrame:
    """One row per outgoing call, joined to the server span that answered it."""
    answers = servers.group_by("trace_id", pl.col("parent_id").alias("span_id")).agg(
        pl.col("duration_us").max().alias("served_us"), pl.col("error").any().alias("served_error")
    )
    failed = pl.col("error").fill_null(False)
    passed_up = failed & pl.col("served_error").fill_null(False)
    return (
        owned.filter((pl.col("kind") == "client") & pl.col("peer_service").is_not_null())
        .join(answers, on=["trace_id", "span_id"], how="left")
        .with_columns(
            (pl.col("duration_us") - pl.col("served_us")).clip(0).alias("gap_us"),
            passed_up.alias("passed_up"),
            (failed & ~passed_up).alias("started_here"),
        )
    )


def _handled(servers: pl.DataFrame, owned: pl.DataFrame) -> pl.DataFrame:
    """One row per served request, with its own time and whether its error started in this service."""
    waits = (
        owned.filter((pl.col("kind") == "client") & pl.col("owner").is_not_null())
        .sort("trace_id", "owner", "start_us")
        .with_columns((pl.col("start_us") + pl.col("duration_us")).alias("end_us"))
        .with_columns(pl.col("end_us").cum_max().shift(1).over("trace_id", "owner").alias("covered_to"))
        .with_columns(
            (pl.col("end_us") - pl.max_horizontal("start_us", "covered_to")).clip(0).alias("waited_us")
        )
        .group_by("trace_id", pl.col("owner").alias("span_id"))
        .agg(pl.col("waited_us").sum(), pl.col("error").fill_null(False).any().alias("call_failed"))
    )
    inner = (
        owned.filter((pl.col("kind") == "internal") & pl.col("error").fill_null(False))
        .group_by("trace_id", pl.col("owner").alias("span_id"))
        .agg(pl.col("status_message").drop_nulls().first().alias("inner_message"))
    )
    return (
        servers.join(waits, on=["trace_id", "span_id"], how="left")
        .join(inner, on=["trace_id", "span_id"], how="left")
        .with_columns(
            (pl.col("duration_us") - pl.col("waited_us").fill_null(0)).clip(0).alias("own_us"),
            (pl.col("error").fill_null(False) & ~pl.col("call_failed").fill_null(False)).alias(
                "started_here"
            ),
            pl.coalesce("status_message", "inner_message").alias("status_message"),
        )
    )


def _paths(
    calls: pl.DataFrame, traced: set[str], known: Mapping[str, Sequence[str]], buckets: int
) -> list[CallPath]:
    grouped = calls.group_by("service", "peer_service", "bucket").agg(
        pl.len().alias("calls"),
        pl.col("started_here").sum().alias("errors"),
        pl.col("passed_up").sum(),
        pl.col("served_us").is_null().sum().alias("unmatched"),
        _p95(pl.col("duration_us")).alias("latency"),
        _p95(pl.col("gap_us")).alias("gap"),
        pl.col("gap_us").count().alias("gap_n"),
    )
    edges: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in grouped.iter_rows(named=True):
        edges.setdefault((row["service"], row["peer_service"]), []).append(row)

    failures = _failures(calls, ["service", "peer_service"])
    strangers = _unknown_addresses(calls, known)
    return [
        CallPath(
            caller=caller,
            callee=callee,
            callee_traced=callee in traced,
            calls=_spread(((r["bucket"], r["calls"]) for r in rows), buckets, 0),
            errors=_spread(((r["bucket"], r["errors"]) for r in rows), buckets, 0),
            passed_up=_spread(((r["bucket"], r["passed_up"]) for r in rows), buckets, 0),
            unmatched=_spread(((r["bucket"], r["unmatched"]) for r in rows), buckets, 0),
            latency_p95_ms=_spread(((r["bucket"], _ms(r["latency"])) for r in rows), buckets, None),
            gap_p95_ms=_spread(((r["bucket"], _ms(r["gap"])) for r in rows), buckets, None),
            gap_samples=_spread(((r["bucket"], r["gap_n"]) for r in rows), buckets, 0),
            failures=failures.get((caller, callee), []),
            unknown_addresses=strangers.get((caller, callee), []),
        )
        for (caller, callee), rows in sorted(edges.items())
    ]


def _services(handled: pl.DataFrame, owned: pl.DataFrame, buckets: int) -> list[ServiceSpans]:
    orphans = {
        service: (lost, total)
        for service, lost, total in owned.filter(pl.col("kind") == "client")
        .group_by("service")
        .agg(pl.col("owner").is_null().sum().alias("lost"), pl.len().alias("total"))
        .iter_rows()
    }
    grouped = handled.group_by("service", "bucket").agg(
        pl.len().alias("requests"),
        pl.col("started_here").sum().alias("errors"),
        _p95(pl.col("own_us")).alias("own"),
    )
    rows_by: dict[str, list[dict[str, Any]]] = {}
    for row in grouped.iter_rows(named=True):
        rows_by.setdefault(row["service"], []).append(row)

    versions: dict[str, list[VersionUse]] = {}
    for row in (
        handled.filter(pl.col("version").is_not_null())
        .group_by("service", "version")
        .agg(
            pl.len().alias("requests"),
            pl.col("started_here").sum().alias("errors"),
            pl.col("at").min().alias("first"),
            pl.col("at").max().alias("last"),
        )
        .sort("service", "first", "version")
        .iter_rows(named=True)
    ):
        versions.setdefault(row.pop("service"), []).append(VersionUse(**row))

    failures = _failures(handled, ["service"])
    out: list[ServiceSpans] = []
    for service, rows in sorted(rows_by.items()):
        lost, total = orphans.get(service, (0, 0))
        known = lost <= ORPHAN_TOLERANCE * total
        own = _spread(((r["bucket"], _ms(r["own"])) for r in rows), buckets, None)
        out.append(
            ServiceSpans(
                service=service,
                requests=_spread(((r["bucket"], r["requests"]) for r in rows), buckets, 0),
                own_errors=_spread(((r["bucket"], r["errors"]) for r in rows), buckets, 0),
                own_p95_ms=own if known else [None] * buckets,
                own_time_known=known,
                failures=failures.get((service,), []),
                versions=versions.get(service, [])[-TOP:],
            )
        )
    return out


def _failures(rows: pl.DataFrame, keys: list[str]) -> dict[tuple[str, ...], list[Failure]]:
    """The most common failures that started at each key, with ids and numbers masked for grouping."""
    seen: dict[tuple[str, ...], dict[tuple[str | None, str | None], dict[str, Any]]] = {}
    grouped = (
        rows.filter(pl.col("started_here"))
        .group_by(*keys, "status_code", "status_message")
        .agg(pl.len().alias("count"), pl.col("at").min().alias("first"), pl.col("at").max().alias("last"))
        .sort(*keys, "first", "status_message", nulls_last=True)
    )
    for row in grouped.iter_rows(named=True):
        message = row["status_message"]
        group = seen.setdefault(tuple(row[k] for k in keys), {})
        slot = group.setdefault(
            (row["status_code"], mask(message) if message else None),
            {
                "kind": failure_kind(row["status_code"], message),
                "code": row["status_code"],
                "message": message[:MAX_TEXT] if message else None,
                "count": 0,
                "first": row["first"],
                "last": row["last"],
            },
        )
        slot["count"] += row["count"]
        slot["first"] = min(slot["first"], row["first"])
        slot["last"] = max(slot["last"], row["last"])
    return {
        key: [Failure(**f) for f in sorted(group.values(), key=lambda f: -f["count"])[:TOP]]
        for key, group in seen.items()
    }


def _unknown_addresses(
    calls: pl.DataFrame, known: Mapping[str, Sequence[str]]
) -> dict[tuple[str, str], list[AddressUse]]:
    """Addresses a caller dialled that are not among the callee's registered ones."""
    out: dict[tuple[str, str], list[AddressUse]] = {}
    grouped = (
        calls.filter(pl.col("peer_address").is_not_null())
        .group_by("service", "peer_service", "peer_address")
        .agg(pl.len().alias("calls"), pl.col("at").min().alias("first"), pl.col("at").max().alias("last"))
        .sort("calls", "peer_address", descending=[True, False])
    )
    for caller, callee, address, n, first, last in grouped.iter_rows():
        registered = known.get(callee, ())
        if registered and address not in registered:
            out.setdefault((caller, callee), []).append(
                AddressUse(address=address, calls=n, first=first, last=last)
            )
    return {key: uses[:TOP] for key, uses in out.items()}


def _routes(servers: pl.DataFrame, frame: pl.DataFrame, buckets: int) -> list[RouteUse]:
    """Requests that entered the system from outside: server spans whose parent we never saw."""
    known = frame.select("trace_id", pl.col("span_id").alias("parent_id"))
    entries = servers.join(known, on=["trace_id", "parent_id"], how="anti").with_columns(
        pl.coalesce("route", "operation").fill_null("unknown").alias("route")
    )
    volume = (
        entries.group_by("service", "route")
        .len()
        .sort("len", "service", "route", descending=[True, False, False])
    )
    keep = volume.filter(pl.col("len") >= MIN_ROUTE_SHARE * entries.height).head(MAX_ROUTES)
    grouped = entries.group_by("service", "route", "bucket").agg(
        pl.len().alias("requests"),
        pl.col("error").fill_null(False).sum().alias("errors"),
        _p95(pl.col("duration_us")).alias("latency"),
    )
    rows_by: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in grouped.iter_rows(named=True):
        rows_by.setdefault((row["service"], row["route"]), []).append(row)
    return [
        RouteUse(
            service=service,
            route=route,
            requests=_spread(((r["bucket"], r["requests"]) for r in rows_by[service, route]), buckets, 0),
            errors=_spread(((r["bucket"], r["errors"]) for r in rows_by[service, route]), buckets, 0),
            latency_p95_ms=_spread(
                ((r["bucket"], _ms(r["latency"])) for r in rows_by[service, route]), buckets, None
            ),
        )
        for service, route, _ in keep.iter_rows()
    ]


def _exemplars(frame: pl.DataFrame) -> list[Exemplar]:
    """A few whole traces to look at: failed ones first, then the slowest."""
    traces = (
        frame.group_by("trace_id")
        .agg(
            pl.col("error").fill_null(False).any().alias("failed"),
            pl.col("duration_us").max().alias("longest"),
            pl.col("start_us").min().alias("began"),
        )
        .sort("failed", "longest", "trace_id", descending=[True, True, False])
        .head(MAX_EXEMPLARS)
    )
    out: list[Exemplar] = []
    for trace_id, failed, longest, began in traces.iter_rows():
        rows = (
            frame.filter(pl.col("trace_id") == trace_id).sort("start_us", "span_id").head(MAX_EXEMPLAR_SPANS)
        )
        out.append(
            Exemplar(
                trace_id=trace_id,
                start=began // US,
                duration_ms=round(longest / 1000, 3),
                error=failed,
                spans=[
                    ExemplarSpan(
                        span_id=r["span_id"],
                        parent_id=r["parent_id"],
                        service=r["service"],
                        kind=r["kind"],
                        operation=(r["operation"] or "")[:MAX_TEXT],
                        peer=r["peer_service"],
                        offset_ms=round((r["start_us"] - began) / 1000, 3),
                        duration_ms=round(r["duration_us"] / 1000, 3),
                        error=bool(r["error"]),
                        code=r["status_code"],
                        message=r["status_message"][:MAX_TEXT] if r["status_message"] else None,
                    )
                    for r in rows.iter_rows(named=True)
                ],
            )
        )
    return out


# --- logs --------------------------------------------------------------------


def summarise_logs(
    data: LogData, *, services: Sequence[str], query: str | None, start: int, end: int, step: int
) -> LogSearch:
    buckets = (end - start) // step
    terms = query.split() if query else []
    message = pl.col("message").fill_null("")
    level = pl.col("level").str.to_lowercase().replace_strict(_LEVELS, default="unknown")
    failure = level.is_in(["error", "fatal"]) | (
        level.is_in(["warn", "unknown"]) & message.str.contains(_FAILURE_WORDS)
    )
    # Terms are literals: a caller cannot smuggle in a pattern.
    match = pl.lit(bool(terms))
    for term in terms:
        match = match & message.str.to_lowercase().str.contains(term.lower(), literal=True)
    frame = (
        data.frame.filter(
            pl.col("ts_us").is_between(start * US, end * US, closed="left")
            & pl.col("service").is_in(list(services))
        )
        .with_columns(_bucket("ts_us", start, step, US), (pl.col("ts_us") // US).alias("at"), message)
        .with_columns(failure.alias("failure"), match.alias("match"))
        .with_columns((pl.col("failure") & message.str.contains(_DEPENDENCY_WORDS)).alias("dependency"))
    )
    counts: dict[str, list[dict[str, Any]]] = {}
    for row in (
        frame.group_by("service", "bucket")
        .agg(
            pl.len().alias("lines"),
            (pl.col("failure") & ~pl.col("dependency")).sum().alias("own"),
            pl.col("dependency").sum(),
            pl.col("match").sum(),
        )
        .iter_rows(named=True)
    ):
        counts.setdefault(row["service"], []).append(row)

    templates = _templates(frame.filter(pl.col("failure") | pl.col("match")), services)
    return LogSearch(
        start=start,
        end=end,
        step=step,
        data_until=data.data_until,
        query=query,
        truncated=data.truncated,
        services=[
            LogService(
                service=service,
                lines=_spread(((r["bucket"], r["lines"]) for r in counts.get(service, [])), buckets, 0),
                own_failures=_spread(((r["bucket"], r["own"]) for r in counts.get(service, [])), buckets, 0),
                dependency_failures=_spread(
                    ((r["bucket"], r["dependency"]) for r in counts.get(service, [])), buckets, 0
                ),
                matches=_spread(((r["bucket"], r["match"]) for r in counts.get(service, [])), buckets, 0)
                if terms
                else None,
                templates=templates.get(service, []),
            )
            for service in services
        ],
    )


def _templates(lines: pl.DataFrame, services: Sequence[str]) -> dict[str, list[LogTemplate]]:
    names = {s: re.compile(rf"(?i)\b{re.escape(s)}\b") for s in services}
    groups: dict[tuple[str, str, str], dict[str, Any]] = {}
    unique = (
        lines.group_by("service", "message", "failure", "dependency")
        .agg(pl.len().alias("count"), pl.col("at").min().alias("first"), pl.col("at").max().alias("last"))
        .sort("service", "first", "message")
    )
    for row in unique.iter_rows(named=True):
        kind = "dependency" if row["dependency"] else "own" if row["failure"] else "match"
        template = mask(row["message"])
        slot = groups.setdefault(
            (row["service"], kind, template),
            {
                "kind": kind,
                "template": template,
                "example": row["message"][:MAX_TEXT],
                "count": 0,
                "first": row["first"],
                "last": row["last"],
                "mentions": sorted(
                    n for n, p in names.items() if n != row["service"] and p.search(row["message"])
                ),
            },
        )
        slot["count"] += row["count"]
        slot["first"] = min(slot["first"], row["first"])
        slot["last"] = max(slot["last"], row["last"])
    out: dict[str, list[LogTemplate]] = {}
    for (service, _, _), slot in sorted(groups.items(), key=lambda kv: (-kv[1]["count"], kv[0])):
        if len(out.setdefault(service, [])) < TOP:
            out[service].append(LogTemplate(**slot))
    return out


# --- changes -----------------------------------------------------------------


def summarise_changes(
    data: ChangeData, *, services: Sequence[str], start: int, end: int, step: int
) -> ChangeList:
    rows = data.frame.filter(
        pl.col("at").is_between(start, end, closed="left") & pl.col("service").is_in(list(services))
    ).sort("at", "change_id", descending=[True, False])
    return ChangeList(
        start=start,
        end=end,
        step=step,
        data_until=None,
        coverage=data.coverage,
        changes=[
            Change(
                change_id=r["change_id"],
                at=r["at"],
                service=r["service"],
                kind=r["kind"],
                summary=(r["summary"] or "")[:MAX_TEXT],
                version=r["version"],
            )
            for r in rows.head(50).iter_rows(named=True)
        ],
    )
