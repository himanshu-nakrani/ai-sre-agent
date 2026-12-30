"""Normalised telemetry in, bounded summaries out. Pure, and shared by every adapter."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

import polars as pl

from sre_agent.telemetry.backend import ChangeData, LogData, MetricData, SpanData
from sre_agent.telemetry.records import UNITS
from sre_agent.tools.results import (
    AddressUse,
    CallerWork,
    CallPath,
    Change,
    ChangeList,
    Exemplar,
    ExemplarSpan,
    Failure,
    LogSearch,
    LogService,
    LogTemplate,
    MetricSeries,
    MetricWindow,
    MissingSeries,
    OutsideCalls,
    RouteUse,
    ServiceSpans,
    TraceSample,
    UntracedService,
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
LATE = 0.9  # a callee still busy after this much of its caller's patience is why the call ran out of time
MOSTLY = 0.5

_NOISE = r"(?i)grpc\.health\.v1|opentelemetry\.proto\.collector|/_?healthz?\b|/readyz?\b|/livez\b"
_CONNECTION_CODES = {"14", "UNAVAILABLE", "502", "503"}
_TIMEOUT_CODES = {"4", "DEADLINE_EXCEEDED", "504"}
_GAVE_UP = _TIMEOUT_CODES | {"1", "CANCELLED", "408", "499"}
# Why something failed, the most telling reason first.
_KINDS = pl.Enum(["connection", "timeout", "application"])
# How the usual runtimes say that a connection could not be made, or broke.
_NO_CONNECTION = (
    r"connection ?(refused|reset|closed|aborted|terminated|error)|(closed|lost) (the )?connection|"
    r"connection .*could not be established|no connection (could be made|established)|"
    r"connect(ion)? ?time[ds]? ?out|connect etimedout|failed to connect|not possible to connect|"
    r"(un|not |n't )able to connect|(can|could)( ?not|n't) connect|econn(refused|reset|aborted)|"
    r"e(host|net)unreach|(host|network|destination|server|service|peer) (is )?unreachable|no route to host|"
    r"no such host|unknown ?host|resolve host|(name|dns) (resolution|resolver|lookup)|"
    r"name or service not known|enotfound|eai_again|nxdomain|socket hang up|broken pipe|"
    r"dial tcp|error while dialing|no healthy upstream"
)
_OUT_OF_TIME = r"deadline.?exceeded|time[ds]?[ -]?out|etimedout"
_FAILURE_WORDS = (
    r"(?i)\b(error|exception|failed|failure|fatal|panic|traceback|refused|unavailable|unable|"
    r"timed ?out|timeout|unhandled|could not|couldn't|cannot|can't)\b"
)
# How the runtimes say that a call to somebody else failed. An exit code or a status that the writer returns
# itself is not such a call.
_DEPENDENCY_WORDS = (
    r"(?i)rpc error|unavailable|deadline.?exceeded|status ?= ?statuscode\.|"
    r"code = (cancell?ed|unknown|invalidargument|notfound|alreadyexists|permissiondenied|resourceexhausted|"
    r"failedprecondition|aborted|outofrange|unimplemented|internal|dataloss|unauthenticated)\b|"
    rf"i/o timeout|etimedout|could not reach|\bupstream\b|{_NO_CONNECTION}"
)
_LEVELS = {
    spelling: level
    for level, spellings in {
        "debug": "trace trce verbose debug dbug fine finer finest t v d",
        "info": "information info notice config i",
        "warn": "warning warn w",
        "error": "error err severe fail e",
        "fatal": "critical crit fatal panic alert emergency emerg f",
    }.items()
    for spelling in spellings.split()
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


def _kind(code: pl.Expr, message: pl.Expr) -> pl.Expr:
    """Why something failed, by its code if that says it, and by its words otherwise."""
    return (
        pl.when(code.is_in(_TIMEOUT_CODES))
        .then(pl.lit("timeout"))
        .when(code.is_in(_CONNECTION_CODES) | message.str.contains(f"(?i){_NO_CONNECTION}"))
        .then(pl.lit("connection"))
        .when(message.str.contains(f"(?i){_OUT_OF_TIME}"))
        .then(pl.lit("timeout"))
        .otherwise(pl.lit("application"))
        .cast(_KINDS)
    )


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
    data: SpanData,
    *,
    services: Sequence[str],
    known_addresses: Mapping[str, Sequence[str]],
    start: int,
    end: int,
    step: int,
) -> TraceSample:
    """What the traces through some services say about those services and the calls from and to them.

    Anybody else in these traces is left out: what is here of their traffic is not a fair selection of it.
    """
    buckets = (end - start) // step
    frame = (
        data.frame.filter(
            pl.col("start_us").is_between(start * US, end * US, closed="left")
            & ~pl.col("operation").fill_null("").str.contains(_NOISE)
        )
        .unique(subset=["trace_id", "span_id"], keep="first", maintain_order=True)
        .with_columns(_bucket("start_us", start, step, US), (pl.col("start_us") // US).alias("at"))
    )
    asked = pl.col("service").is_in(list(services))
    owned = _with_owner(frame)
    servers = _without_strays(frame.filter(pl.col("kind") == "server"), owned, known_addresses)

    return TraceSample(
        start=start,
        end=end,
        step=step,
        data_until=data.data_until,
        traces=frame["trace_id"].n_unique(),
        spans=frame.height,
        sampled=data.sampled,
        paths=_paths(
            _calls(owned, servers).filter(asked | pl.col("peer_service").is_in(list(services))),
            known_addresses,
            buckets,
        ),
        services=_services(_handled(servers, owned).filter(asked), owned.filter(asked), buckets),
        untraced=_untraced(frame, services),
        routes=_routes(servers.filter(asked), frame, buckets),
        outside=_outside(owned.filter(asked), buckets),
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


def _without_strays(
    servers: pl.DataFrame, owned: pl.DataFrame, known: Mapping[str, Sequence[str]]
) -> pl.DataFrame:
    """Served requests without those that a wrong address brought here instead of to somebody else.

    They fail because of the caller, and not because of the service that has never heard of them. A proxy is
    not such a service: it passes them on.
    """
    lists = [(service, address) for service, addresses in known.items() for address in addresses]
    registered = pl.DataFrame(
        lists, schema={"peer_service": pl.String, "peer_address": pl.String}, orient="row"
    )
    calls = owned.filter(pl.col("kind") == "client").select(
        "trace_id", "span_id", "owner", "peer_service", "peer_address"
    )
    astray = (
        calls.filter(
            pl.col("peer_address").is_not_null()
            & pl.col("peer_service").is_in([service for service, addresses in known.items() if addresses])
        )
        .join(registered, on=["peer_service", "peer_address"], how="anti")
        .select("trace_id", pl.col("span_id").alias("parent_id"), "peer_service")
        .join(servers.select("trace_id", "parent_id", "span_id", "service"), on=["trace_id", "parent_id"])
        .filter(pl.col("service") != pl.col("peer_service"))
        .join(
            calls.select("trace_id", pl.col("owner").alias("span_id"), "peer_service"),
            on=["trace_id", "span_id", "peer_service"],
            how="anti",
        )
    )
    return servers.join(astray, on=["trace_id", "span_id"], how="anti")


def _calls(owned: pl.DataFrame, servers: pl.DataFrame) -> pl.DataFrame:
    """One row per outgoing call, joined to the server span that answered it.

    A status that nobody recorded stays null all the way: it is neither a failure nor a success.
    """
    answers = servers.group_by("trace_id", pl.col("parent_id").alias("span_id")).agg(
        pl.col("duration_us").max().alias("served_us"), pl.col("error").any().alias("served_error")
    )
    code, waited, served = pl.col("status_code"), pl.col("duration_us"), pl.col("served_us")
    # A deadline that was passed on stops the callee a little earlier than its caller. Where no code says that
    # time ran out, a callee that was at it for longer than its caller waited says the same.
    too_late = (code.is_in(_GAVE_UP) & (served >= LATE * waited)) | (code.is_null() & (served >= waited))
    passed_up = pl.col("error") & (pl.col("served_error") | too_late).fill_null(False)
    return (
        owned.filter((pl.col("kind") == "client") & pl.col("peer_service").is_not_null())
        .join(answers, on=["trace_id", "span_id"], how="left")
        .with_columns(
            (waited - served).clip(0).alias("gap_us"),
            passed_up.alias("passed_up"),
            (pl.col("error") & ~passed_up).alias("started_here"),
            _kind(code, pl.col("status_message")).alias("failure"),
        )
    )


def _handled(servers: pl.DataFrame, owned: pl.DataFrame) -> pl.DataFrame:
    """One row per served request: who made it, its own time, and the reason if it failed in this service."""
    requests = servers.select(
        "trace_id",
        pl.col("span_id").alias("owner"),
        pl.col("start_us").alias("began_us"),
        (pl.col("start_us") + pl.col("duration_us")).alias("answered_us"),
        pl.col("error").alias("request_failed"),
    )
    # Some steps fail and nothing comes of it: they are retried, or nobody needs the answer. A failed step is
    # the reason for a failed request only if requests mostly fail along with it, or at least far more often
    # than when the same step works.
    same = ("service", "kind", "target", "operation")
    with_it = pl.col("request_failed").filter(pl.col("error")).mean().over(same)
    without = pl.col("request_failed").filter(~pl.col("error")).mean().over(same)
    matters = ((with_it >= MOSTLY) | (with_it >= 2 * without)).fill_null(False)
    steps = (
        owned.with_columns(pl.coalesce("peer_service", "peer_address").alias("target"))
        .join(requests, on=["trace_id", "owner"], how="inner")
        .with_columns((pl.col("error").fill_null(False) & matters).alias("harmful"))
    )
    # Waiting for nobody in particular is the service's own time: there is no other service to look at.
    waits = (
        steps.filter((pl.col("kind") == "client") & pl.col("peer_service").is_not_null())
        .with_columns(
            # Nobody waits for what goes on after the answer.
            pl.max_horizontal("start_us", "began_us").alias("from_us"),
            pl.min_horizontal(pl.col("start_us") + pl.col("duration_us"), "answered_us").alias("to_us"),
        )
        .sort("trace_id", "owner", "from_us")
        .with_columns(pl.col("to_us").cum_max().shift(1).over("trace_id", "owner").alias("covered_to"))
        .with_columns(
            (pl.col("to_us") - pl.max_horizontal("from_us", "covered_to")).clip(0).alias("waited_us")
        )
        .group_by("trace_id", pl.col("owner").alias("span_id"))
        .agg(pl.col("waited_us").sum(), pl.col("harmful").any().alias("excuse"))
    )
    # The step that says most about why the request failed: by its reason, and then by having words for it.
    inner = (
        steps.filter("harmful")
        .with_columns(_kind(pl.col("status_code"), pl.col("status_message")).alias("inner_failure"))
        .sort("inner_failure", pl.col("status_message").is_null(), "start_us", "span_id")
        .group_by("trace_id", pl.col("owner").alias("span_id"), maintain_order=True)
        .agg(pl.col("inner_failure").first(), pl.col("status_message").first().alias("inner_message"))
    )
    callers = owned.select(
        "trace_id", pl.col("span_id").alias("parent_id"), pl.col("service").alias("caller")
    )
    # That a service calls itself unavailable does not say why. That its time ran out does.
    code = pl.when(pl.col("status_code").is_in(_TIMEOUT_CODES)).then("status_code")
    says_more = pl.col("inner_failure") < pl.col("failure")
    says_the_same = pl.col("inner_failure") == pl.col("failure")
    return (
        servers.join(waits, on=["trace_id", "span_id"], how="left")
        .join(inner, on=["trace_id", "span_id"], how="left")
        .join(callers, on=["trace_id", "parent_id"], how="left")
        .with_columns(
            (pl.col("duration_us") - pl.col("waited_us").fill_null(0)).clip(0).alias("own_us"),
            (pl.col("error") & ~pl.col("excuse").fill_null(False)).alias("started_here"),
            _kind(code, pl.col("status_message")).alias("failure"),
        )
        .with_columns(
            pl.when(says_more).then("inner_failure").otherwise("failure").alias("failure"),
            pl.coalesce(
                pl.when(says_more).then("inner_message"),
                "status_message",
                pl.when(says_the_same).then("inner_message"),
            ).alias("status_message"),
        )
    )


def _paths(calls: pl.DataFrame, known: Mapping[str, Sequence[str]], buckets: int) -> list[CallPath]:
    alone = pl.col("served_us").is_null()
    grouped = calls.group_by("service", "peer_service", "bucket").agg(
        pl.len().alias("calls"),
        pl.col("error").count().alias("judged"),
        pl.col("started_here").sum().alias("errors"),
        pl.col("passed_up").sum(),
        alone.sum().alias("unmatched"),
        _p95(pl.col("duration_us")).alias("latency"),
        _p95(pl.col("duration_us").filter(alone)).alias("alone"),
        _p95(pl.col("gap_us")).alias("gap"),
        pl.col("gap_us").count().alias("gap_n"),
    )
    edges: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in grouped.iter_rows(named=True):
        edges.setdefault((row["service"], row["peer_service"]), []).append(row)

    failures = _failures(calls, ["service", "peer_service"], buckets)
    strangers = _unknown_addresses(calls, known)
    return [
        CallPath(
            caller=caller,
            callee=callee,
            callee_traced=any(r["gap_n"] for r in rows),
            calls=_counts(rows, "calls", buckets),
            judged=_counts(rows, "judged", buckets),
            errors=_counts(rows, "errors", buckets),
            passed_up=_counts(rows, "passed_up", buckets),
            unmatched=_counts(rows, "unmatched", buckets),
            latency_p95_ms=_times(rows, "latency", buckets),
            unmatched_p95_ms=_times(rows, "alone", buckets),
            gap_p95_ms=_times(rows, "gap", buckets),
            gap_samples=_counts(rows, "gap_n", buckets),
            failures=failures.get((caller, callee), []),
            unknown_addresses=strangers.get((caller, callee), []),
        )
        for (caller, callee), rows in sorted(edges.items())
    ]


def _services(handled: pl.DataFrame, owned: pl.DataFrame, buckets: int) -> list[ServiceSpans]:
    made = owned.filter(pl.col("kind") == "client")
    alone = pl.col("owner").is_null()
    linked = {
        service: (lost, total)
        for service, lost, total in made.group_by("service")
        .agg(alone.sum().alias("lost"), pl.len().alias("total"))
        .iter_rows()
    }
    strays: dict[str, list[dict[str, Any]]] = {}
    lost_failures = made.filter(
        alone & pl.col("error").fill_null(False) & pl.col("peer_service").is_not_null()
    )
    for row in lost_failures.group_by("service", "bucket").agg(pl.len().alias("n")).iter_rows(named=True):
        strays.setdefault(row["service"], []).append(row)

    counted = (
        pl.len().alias("requests"),
        pl.col("error").count().alias("judged"),
        pl.col("started_here").sum().alias("errors"),
    )
    own_time = _p95(pl.col("own_us")).alias("own")
    rows_by: dict[str, list[dict[str, Any]]] = {}
    for row in handled.group_by("service", "bucket").agg(*counted, own_time).iter_rows(named=True):
        rows_by.setdefault(row["service"], []).append(row)
    rows_for: dict[str, dict[str, list[dict[str, Any]]]] = {}
    called = handled.filter(pl.col("caller").is_not_null()).group_by("service", "caller", "bucket")
    for row in called.agg(*counted, own_time).iter_rows(named=True):
        rows_for.setdefault(row["service"], {}).setdefault(row["caller"], []).append(row)

    versions: dict[str, list[VersionUse]] = {}
    for row in (
        handled.filter(pl.col("version").is_not_null())
        .group_by("service", "version")
        .agg(*counted, pl.col("at").min().alias("first"), pl.col("at").max().alias("last"))
        .sort("service", "first", "version")
        .iter_rows(named=True)
    ):
        versions.setdefault(row.pop("service"), []).append(VersionUse(**row))

    failures = _failures(handled, ["service"], buckets)
    out: list[ServiceSpans] = []
    for service, rows in sorted(rows_by.items()):
        lost, total = linked.get(service, (0, 0))
        known = lost <= ORPHAN_TOLERANCE * total
        callers = [
            CallerWork(
                caller=caller,
                requests=_counts(some, "requests", buckets),
                judged=_counts(some, "judged", buckets),
                own_errors=_counts(some, "errors", buckets),
                own_p95_ms=_times(some, "own", buckets) if known else [None] * buckets,
            )
            for caller, some in sorted(rows_for.get(service, {}).items())
        ]
        out.append(
            ServiceSpans(
                service=service,
                requests=_counts(rows, "requests", buckets),
                judged=_counts(rows, "judged", buckets),
                own_errors=_counts(rows, "errors", buckets),
                unlinked_failures=_counts(strays.get(service, []), "n", buckets),
                own_p95_ms=_times(rows, "own", buckets) if known else [None] * buckets,
                own_time_known=known,
                calls_made=total,
                calls_unlinked=lost,
                callers=callers,
                failures=failures.get((service,), []),
                versions=versions.get(service, [])[-TOP:],
            )
        )
    return out


def _untraced(frame: pl.DataFrame, services: Sequence[str]) -> list[UntracedService]:
    """Services whose own work these traces do not show, with what is known of them instead."""
    traced = set(frame.filter(pl.col("kind") == "server")["service"].unique())
    return [
        UntracedService(
            service=service,
            spans=frame.filter(pl.col("service") == service).height,
            calls=frame.filter((pl.col("kind") == "client") & (pl.col("peer_service") == service)).height,
        )
        for service in services
        if service not in traced
    ]


def _counts(rows: Iterable[Mapping[str, Any]], column: str, buckets: int) -> list[int]:
    return _spread(((r["bucket"], r[column]) for r in rows), buckets, 0)


def _times(rows: Iterable[Mapping[str, Any]], column: str, buckets: int) -> list[float | None]:
    return _spread(((r["bucket"], _ms(r[column])) for r in rows), buckets, None)


def _failures(rows: pl.DataFrame, keys: list[str], buckets: int) -> dict[tuple[str, ...], list[Failure]]:
    """The failures that started at each key, with ids and numbers masked for grouping.

    Kept are the most common ones and those with the worst minute: what broke a moment ago is not yet common.
    """
    seen: dict[tuple[str, ...], dict[tuple[str | None, ...], dict[str, Any]]] = {}
    grouped = (
        rows.filter(pl.col("started_here"))
        .group_by(*keys, "failure", "status_code", "status_message", "bucket")
        .agg(pl.len().alias("count"), pl.col("at").min().alias("first"), pl.col("at").max().alias("last"))
        .sort(*keys, "first", "failure", "status_code", "status_message", nulls_last=True)
    )
    for row in grouped.iter_rows(named=True):
        message = row["status_message"]
        group = seen.setdefault(tuple(row[k] for k in keys), {})
        slot = group.setdefault(
            (row["failure"], row["status_code"], mask(message) if message else None),
            {
                "kind": row["failure"],
                "code": row["status_code"],
                "message": message[:MAX_TEXT] if message else None,
                "count": 0,
                "per_bucket": [0] * buckets,
                "first": row["first"],
                "last": row["last"],
            },
        )
        slot["count"] += row["count"]
        slot["per_bucket"][row["bucket"]] += row["count"]
        slot["first"] = min(slot["first"], row["first"])
        slot["last"] = max(slot["last"], row["last"])
    out: dict[tuple[str, ...], list[Failure]] = {}
    for key, group in seen.items():
        common = sorted(group.values(), key=lambda f: -f["count"])
        worst = sorted(common, key=lambda f: -max(f["per_bucket"]))[:TOP]
        out[key] = [Failure(**f) for i, f in enumerate(common) if i < TOP or f in worst]
    return out


def _unknown_addresses(
    calls: pl.DataFrame, known: Mapping[str, Sequence[str]]
) -> dict[tuple[str, str], list[AddressUse]]:
    """Addresses a caller dialled that are not among the callee's registered ones."""
    out: dict[tuple[str, str], list[AddressUse]] = {}
    grouped = (
        calls.filter(pl.col("peer_address").is_not_null())
        .group_by("service", "peer_service", "peer_address")
        .agg(
            pl.len().alias("calls"),
            pl.col("error").count().alias("judged"),
            pl.col("started_here").sum().alias("failed"),
            pl.col("at").min().alias("first"),
            pl.col("at").max().alias("last"),
        )
        .sort("failed", "calls", "peer_address", descending=[True, True, False])
    )
    for row in grouped.iter_rows(named=True):
        caller, callee = row.pop("service"), row.pop("peer_service")
        registered = known.get(callee, ())
        if registered and row["peer_address"] not in registered:
            use = AddressUse(address=row.pop("peer_address"), **row)
            out.setdefault((caller, callee), []).append(use)
    return {key: uses[:TOP] for key, uses in out.items()}


def _routes(servers: pl.DataFrame, frame: pl.DataFrame, buckets: int) -> list[RouteUse]:
    """Requests that entered the system from outside: server spans whose parent we never saw.

    A call between two services looks the same when its client span was lost, so most requests of a route have
    to have come from nowhere.
    """
    seen = frame.select("trace_id", pl.col("span_id").alias("parent_id"), pl.lit(True).alias("from_inside"))
    named = servers.join(seen, on=["trace_id", "parent_id"], how="left").with_columns(
        pl.coalesce("route", "operation").fill_null("unknown").alias("route"),
        pl.col("from_inside").fill_null(False),
    )
    entries = named.filter(~pl.col("from_inside"))
    size = pl.col("len")
    volume = (
        named.group_by("service", "route")
        .agg((~pl.col("from_inside")).sum().alias("len"), pl.col("from_inside").mean().alias("inside"))
        .filter((size > 0) & (pl.col("inside") <= MOSTLY))
        .filter(size >= MIN_ROUTE_SHARE * size.sum().over("service"))
        .sort("len", "service", "route", descending=[True, False, False])
    )
    grouped = entries.group_by("service", "route", "bucket").agg(
        pl.len().alias("requests"),
        pl.col("error").count().alias("judged"),
        pl.col("error").sum().alias("errors"),
        _p95(pl.col("duration_us")).alias("latency"),
    )
    rows_by: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in grouped.iter_rows(named=True):
        rows_by.setdefault((row["service"], row["route"]), []).append(row)
    return [
        RouteUse(
            service=service,
            route=route,
            requests=_counts(rows_by[service, route], "requests", buckets),
            judged=_counts(rows_by[service, route], "judged", buckets),
            errors=_counts(rows_by[service, route], "errors", buckets),
            latency_p95_ms=_times(rows_by[service, route], "latency", buckets),
        )
        for service, route in volume.head(MAX_ROUTES).select("service", "route").iter_rows()
    ]


def _outside(owned: pl.DataFrame, buckets: int) -> list[OutsideCalls]:
    """Calls that leave the inventory, by where they went.

    Kept for each service are the addresses that failed most and those that took the most time.
    """
    key = ["service", "address", "operation"]
    address = pl.col("peer_address")
    calls = owned.filter((pl.col("kind") == "client") & pl.col("peer_service").is_null()).with_columns(
        address.alias("address"), pl.when(address.is_null()).then("operation").alias("operation")
    )
    sizes = (
        calls.group_by(key)
        .agg(pl.col("error").sum().alias("failed"), pl.col("duration_us").sum().alias("spent"))
        .sort(key)
    )
    failed, spent = (
        pl.col(column).rank("ordinal", descending=True).over("service") for column in ("failed", "spent")
    )
    kept = sizes.filter(((failed <= TOP) & (pl.col("failed") > 0)) | (spent <= TOP))
    grouped = calls.group_by(*key, "bucket").agg(
        pl.len().alias("requests"),
        pl.col("error").count().alias("judged"),
        pl.col("error").sum().alias("errors"),
        _p95(pl.col("duration_us")).alias("latency"),
    )
    rows_by: dict[tuple[str, str | None, str | None], list[dict[str, Any]]] = {}
    for row in grouped.iter_rows(named=True):
        rows_by.setdefault((row["service"], row["address"], row["operation"]), []).append(row)
    return [
        OutsideCalls(
            service=target[0],
            address=target[1],
            operation=target[2][:MAX_TEXT] if target[2] else None,
            requests=_counts(rows_by[target], "requests", buckets),
            judged=_counts(rows_by[target], "judged", buckets),
            errors=_counts(rows_by[target], "errors", buckets),
            latency_p95_ms=_times(rows_by[target], "latency", buckets),
        )
        for target in kept.select(key).iter_rows()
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
                        peer=r["peer_service"] or r["peer_address"],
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
    level = pl.col("level").str.strip_chars().str.to_lowercase()
    level = level.replace_strict(_LEVELS, default="unknown")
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
    shown: Counter[tuple[str, str]] = Counter()
    for (service, kind, _), slot in sorted(groups.items(), key=lambda kv: (-kv[1]["count"], kv[0])):
        shown[service, kind] += 1
        if shown[service, kind] <= TOP:
            out.setdefault(service, []).append(LogTemplate(**slot))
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
