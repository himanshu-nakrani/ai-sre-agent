"""RE2-OB in, blind cases out (SPEC §11.1). The label goes to a sealed file the replay path never opens."""

from __future__ import annotations

import hashlib
import io
import json
import re
import shutil
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import polars as pl

from sre_agent.evals.guard import Guard
from sre_agent.evals.split import SEED, CaseRef, SplitName, all_cases, cases
from sre_agent.telemetry.records import LOGS, METRICS, SPANS, conform

SERVICES = (
    "adservice",
    "cartservice",
    "checkoutservice",
    "currencyservice",
    "emailservice",
    "frontend",
    "paymentservice",
    "productcatalogservice",
    "recommendationservice",
    "redis",
    "shippingservice",
)
ENTRY = "frontend"
# One alert for every case: a real one would name its symptom, and that would hint at the answer.
ALERT = {
    "fingerprint": "storefront-degraded",
    "service": ENTRY,
    "affected_route": "storefront",
    "severity": "high",
    "window_seconds": 600,
}
TELEMETRY = {"metric_resolution_s": 1, "latency_stat": "p90", "change_coverage": "not_recorded"}

_METRIC_COLUMNS = {
    "cpu": "cpu",
    "mem": "memory",
    "diskio": "disk_io",
    "socket": "sockets",
    "workload": "request_rate",
    "latency-90": "latency",
}
_CASE_DIR = re.compile(r"^(RE2-OB/[a-z]+_[a-z]+/\d+)/")
_TELLTALE = ("inject_time", "chaos", "stress-ng", "netem")
_TEXT_COLUMNS = {"traceID": pl.String, "spanID": pl.String, "parentSpanID": pl.String}


class ExportError(ValueError):
    """The archive is not what this exporter knows. Names cases by id and files by name, never the label."""


class LeakError(RuntimeError):
    """Exported telemetry would give the answer away."""


def alert_onset(case_id: str, inject_time: int) -> int:
    """30 to 120 s after the fault, fixed by the opaque id. Registered before scoring (DECISIONS §1.3)."""
    return inject_time + 30 + int(hashlib.sha256(case_id.encode()).hexdigest(), 16) % 91


def export_split(
    archive: Path, data_dir: Path, split: SplitName, *, guard: Guard, expected_md5: str | None = SEED
) -> list[str]:
    """Write one blind folder per case and one sealed key for the split. Returns the case ids."""
    guard.require(split)
    if expected_md5 is not None and (found := _md5(archive)) != expected_md5:
        raise ExportError(f"archive md5 is {found}, expected {expected_md5}")
    sealed: dict[str, dict[str, Any]] = {}
    unread: list[str] = []
    with zipfile.ZipFile(archive) as source:
        _check_layout(source)
        for ref in cases(split):
            try:
                inject = _read(source, ref, "inject_time.txt", lambda raw: int(float(raw.decode().strip())))
                onset = alert_onset(ref.case_id, inject)
                _export_case(source, ref, onset, data_dir / "blind" / split / ref.case_id)
            except ExportError as e:
                unread.append(str(e))
                continue
            sealed[ref.case_id] = {
                "service": ref.service,
                "fault": ref.fault,
                "repeat": ref.repeat,
                "inject_time": inject,
                "onset": onset,
            }
    if unread:
        raise ExportError(f"no key written, these files cannot be read: {'; '.join(unread)}")
    key = data_dir / "sealed" / f"{split}.json"
    key.parent.mkdir(parents=True, exist_ok=True)
    key.parent.chmod(0o700)
    key.write_text(json.dumps({"split": split, "cases": sealed}, indent=2, sort_keys=True) + "\n")
    key.chmod(0o600)
    ids = sorted(sealed)
    if split == "locked":  # written last: an export that stopped half way has none
        made = {"cases": ids, "fingerprint": guard.fingerprint()}
        (data_dir / "blind" / "locked.json").write_text(json.dumps(made) + "\n")
    return ids


def _md5(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, lambda: hashlib.md5(usedforsecurity=False)).hexdigest()


def _check_layout(source: zipfile.ZipFile) -> None:
    """The archive carries a stray duplicate of one case; exactly the 90 labelled ones must be present."""
    found = {m.group(1) for name in source.namelist() if (m := _CASE_DIR.match(name))}
    expected = {ref.archive_dir for ref in all_cases()}
    if found != expected:
        raise ExportError(f"archive layout differs: {len(found & expected)} of {len(expected)} cases found")


def _export_case(source: zipfile.ZipFile, ref: CaseRef, onset: int, dest: Path) -> None:
    frames = {
        "metrics": _read(source, ref, "simple_metrics.csv", lambda raw: canonical_metrics(_csv(raw))),
        "spans": _read(source, ref, "traces.csv", lambda raw: canonical_spans(_csv(raw))),
        "logs": _read(source, ref, "logs.csv", lambda raw: canonical_logs(_csv(raw))),
    }
    _check_blind(frames, ref)
    case = {
        "environment": f"replay-{ref.case_id}",
        "alert": {**ALERT, "onset": onset},
        "services": [{"name": name} for name in SERVICES],
        "telemetry": TELEMETRY,
    }
    building = dest.with_name(f".{dest.name}")
    shutil.rmtree(building, ignore_errors=True)
    building.mkdir(parents=True)
    for name, frame in frames.items():
        frame.write_parquet(building / f"{name}.parquet")
    (building / "case.json").write_text(json.dumps(case, indent=2, sort_keys=True) + "\n")
    shutil.rmtree(dest, ignore_errors=True)
    building.rename(dest)


def _read[T](source: zipfile.ZipFile, ref: CaseRef, name: str, parse: Callable[[bytes], T]) -> T:
    try:
        return parse(source.read(f"{ref.archive_dir}/{name}"))
    except Exception as e:  # its text can hold the path in the archive, and that is the label
        raise ExportError(f"{ref.case_id} {name} ({type(e).__name__})") from None


def _csv(raw: bytes) -> pl.DataFrame:
    return pl.read_csv(io.BytesIO(raw), infer_schema_length=None, schema_overrides=_TEXT_COLUMNS)


def _check_blind(frames: dict[str, pl.DataFrame], ref: CaseRef) -> None:
    words = [ref.archive_dir, f"{ref.service}_{ref.fault}", *_TELLTALE]
    for name, columns in (("logs", ["message"]), ("spans", ["operation", "status_message"])):
        for column in columns:
            text = frames[name][column].drop_nulls().unique()
            if text.str.contains_any(words, ascii_case_insensitive=True).any():
                raise LeakError(f"{ref.case_id}: {name}.{column} names the experiment")


# --- one canonical shape -----------------------------------------------------


def canonical_metrics(raw: pl.DataFrame) -> pl.DataFrame:
    """Wide 1 Hz columns to long rows. Seconds become ms; error counts become a share of requests."""
    wide = raw.with_columns(pl.col("time").cast(pl.Float64, strict=False)).filter(
        pl.col("time").is_not_null()
    )
    parts: list[pl.DataFrame] = []

    def add(service: str, signal: str, value: pl.Expr) -> None:
        parts.append(
            wide.select(
                pl.col("time").cast(pl.Int64).alias("ts"),
                pl.lit(service).alias("service"),
                pl.lit(signal).alias("signal"),
                value.alias("value"),
            )
        )

    for service in SERVICES:
        for suffix, signal in _METRIC_COLUMNS.items():
            if (column := f"{service}_{suffix}") in wide.columns:
                value = pl.col(column).cast(pl.Float64, strict=False)
                add(service, signal, value * 1000 if signal == "latency" else value)
        errors, requests = f"{service}_error", f"{service}_workload"
        if errors in wide.columns and requests in wide.columns:
            served = pl.col(requests).cast(pl.Float64, strict=False)
            failed = pl.col(errors).cast(pl.Float64, strict=False)
            add(service, "error_rate", pl.when(served > 0).then((failed / served).clip(0, 1)))
    if not parts:
        raise ValueError("no known metric column in this case")
    long = pl.concat(parts).filter(pl.col("value").is_not_null() & pl.col("value").is_finite())
    return conform(long, METRICS)


def canonical_spans(raw: pl.DataFrame) -> pl.DataFrame:
    """RE2-OB records neither span kind nor peer. Both follow from parentage and the RPC name."""
    named = raw.with_columns(
        _service_name(pl.col("serviceName")).alias("service"),
        (
            pl.col("operationName").str.extract(r"hipstershop\.(\w+)Service/", 1).str.to_lowercase()
            + "service"
        ).alias("target"),
    )
    parents = named.select(
        "traceID", pl.col("spanID").alias("parentSpanID"), pl.col("service").alias("caller")
    )
    linked = named.join(
        parents.unique(["traceID", "parentSpanID"]), on=["traceID", "parentSpanID"], how="left"
    )
    crossed = pl.col("caller").is_not_null() & (pl.col("caller") != pl.col("service"))
    served = crossed | (pl.col("operationName") == ENTRY) | (pl.col("target") == pl.col("service"))
    kind = (
        pl.when(served.fill_null(False))
        .then(pl.lit("server"))
        .when(pl.col("target").is_not_null())
        .then(pl.lit("client"))
        .otherwise(pl.lit("internal"))
    )
    # "14.0", or blank for unknown. Any other text is refused: as unknown it would hide a call that failed.
    text = pl.col("statusCode").cast(pl.String).replace("", None)
    code = text.str.strip_suffix(".0").cast(pl.Int64)
    return conform(
        linked.with_columns(kind.alias("kind"), code.alias("code")).with_columns(
            pl.col("traceID").alias("trace_id"),
            pl.col("spanID").alias("span_id"),
            pl.col("parentSpanID").alias("parent_id"),
            pl.col("operationName").alias("operation"),
            pl.when(pl.col("kind") == "client").then("target").alias("peer_service"),
            pl.col("startTime").alias("start_us"),
            pl.col("duration").alias("duration_us"),
            (pl.col("code") != 0).alias("error"),
            pl.col("code").cast(pl.String).alias("status_code"),
        ),
        SPANS,
    )


def canonical_logs(raw: pl.DataFrame) -> pl.DataFrame:
    """The frontend writes "request error" and puts the reason in another column. Keep them together."""
    text = pl.concat_str(
        [pl.col("message").cast(pl.String), pl.col("error").cast(pl.String)],
        separator=": ",
        ignore_nulls=True,
    )
    return conform(
        raw.with_columns(
            (pl.col("timestamp").cast(pl.Int64) // 1000).alias("ts_us"),
            _service_name(pl.col("container_name")).alias("service"),
            text.alias("message"),
        ).filter(pl.col("service").is_in(SERVICES)),
        LOGS,
    )


def _service_name(column: pl.Expr) -> pl.Expr:
    return column.replace({"frontendservice": "frontend"})
