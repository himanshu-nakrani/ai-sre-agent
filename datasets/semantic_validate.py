#!/usr/bin/env python3
"""Independent semantic validation for mistral-synthetic-v11 JSONL files.

Base JSON/schema checks are in validate.py.  This module checks causal and
cross-record meaning without importing the generator or its label functions.
Alert cross-record validation is mandatory for every alert receipt.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import Counter, deque
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from validate import (
    CAUSES, DATASETS, ValidationError, content_hash, full_hash, iter_valid_records,
    load_line, validate_file as base_validate_file, validate_record as base_validate_record,
)

CONNECTIVITY = frozenset(("dependency outage", "DNS", "cert expiry", "TLS handshake failure"))
CHANGE_CAUSES = frozenset(("bad deploy", "config change", "feature flag", "schema migration"))
READ_ONLY = frozenset(("metric_window", "trace_sample", "search_logs", "list_changes"))
CANDIDATE_CLASSES = frozenset((
    "correct", "plausible-but-wrong", "symptom-as-cause", "overconfident-on-thin-evidence",
    "correct-but-unactionable", "right-cause-wrong-blast-radius", "correct-cause-missing-contributing-factor",
))
SIGNAL_FOR = {
    "resource exhaustion": "cpu", "noisy neighbour": "cpu", "queue backlog": "latency", "DB lock": "latency",
    "clock skew": "latency", "connection-pool exhaustion": "sockets", "cache stampede": "latency",
    "retry storm": "request_rate", "disk full": "disk_io", "OOM kill": "memory", "GC pause": "latency",
    "thread-pool saturation": "sockets", "poison message": "request_rate", "rate-limit cascade": "request_rate",
}
LOG_MARKERS = {
    "bad deploy": "version", "config change": "configuration revision", "dependency outage": "connection refused",
    "resource exhaustion": "cpu saturation", "noisy neighbour": "shared-host contention", "cert expiry": "certificate expired",
    "DNS": "nxdomain", "queue backlog": "queue depth", "DB lock": "database lock wait", "feature flag": "feature flag",
    "clock skew": "clock offset", "connection-pool exhaustion": "connection pool exhausted", "cache stampede": "cache miss burst",
    "retry storm": "retry attempts", "disk full": "no space left", "OOM kill": "oom killer",
    "TLS handshake failure": "tls handshake", "schema migration": "schema migration", "rate-limit cascade": "rate limit",
    "GC pause": "gc pause", "thread-pool saturation": "thread pool saturated", "split-brain": "cluster partition",
    "stale cache": "stale cache entry", "poison message": "poison message",
}
SERVICES = frozenset((
    "edge", "checkout", "payment", "ledger", "fraud", "receipt", "postgres", "redis", "search-gateway",
    "query", "index", "ranker", "cache", "elasticsearch", "queue", "message-api", "conversation", "delivery",
    "presence", "inference-gateway", "model-server", "feature-store", "trainer", "storefront", "cart", "catalog",
    "inventory", "patient-api", "records", "scheduling", "lab-results", "tracking-api", "dispatch", "routing",
    "warehouse", "game-api", "matchmaker", "session", "leaderboard", "device-gateway", "ingest", "telemetry",
    "rules", "timeseries",
))
ALERT_OUTCOMES = frozenset((
    "distinct_duplicate", "idempotent_replay", "anchored_join_299", "new_incident_300s", "new_incident_360s",
    "different_environment", "different_fingerprint", "maintenance_suppression", "seasonal_false_positive",
    "flapping_noise", "isolated_noise", "real_independent",
))
PAIRED_OUTCOMES = frozenset((
    "distinct_duplicate", "idempotent_replay", "anchored_join_299", "new_incident_300s", "new_incident_360s",
    "different_environment", "different_fingerprint",
))
CORRELATED_OUTCOMES = frozenset(("distinct_duplicate", "idempotent_replay", "anchored_join_299"))
SEPARATE_OUTCOMES = PAIRED_OUTCOMES - CORRELATED_OUTCOMES
INDEPENDENT_OUTCOMES = ALERT_OUTCOMES - PAIRED_OUTCOMES
EXPECTED_SCORES = {
    "correct": ("accept", {"correctness": 5, "evidence_use": 5, "calibration": 5, "actionability": 5}),
    "plausible-but-wrong": ("reject", {"correctness": 1, "evidence_use": 2, "calibration": 2, "actionability": 3}),
    "symptom-as-cause": ("reject", {"correctness": 1, "evidence_use": 1, "calibration": 2, "actionability": 2}),
    "overconfident-on-thin-evidence": ("revise", {"correctness": 3, "evidence_use": 0, "calibration": 0, "actionability": 2}),
    "correct-but-unactionable": ("revise", {"correctness": 5, "evidence_use": 3, "calibration": 4, "actionability": 0}),
    "right-cause-wrong-blast-radius": ("revise", {"correctness": 3, "evidence_use": 3, "calibration": 2, "actionability": 1}),
    "correct-cause-missing-contributing-factor": ("revise", {"correctness": 3, "evidence_use": 3, "calibration": 3, "actionability": 2}),
}


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _reachable(edges: Iterable[tuple[str, str]], start: str) -> set[str]:
    adjacency: dict[str, list[str]] = {}
    for a, b in edges:
        adjacency.setdefault(a, []).append(b)
    seen = {start}
    queue = deque([start])
    while queue:
        current = queue.popleft()
        for nxt in adjacency.get(current, []):
            if nxt not in seen:
                seen.add(nxt)
                queue.append(nxt)
    return seen


def _elevated_values(baseline: list[float], incident: list[float], signal: str = "") -> bool:
    if not baseline or len(incident) < 3:
        return False
    ordered = sorted(baseline)
    median = ordered[len(ordered) // 2]
    margin = 1.2 if signal in {"cpu", "memory"} else 1.5
    flags = [value > max(median * margin, median + 1e-9) for value in incident]
    return any(all(flags[i:i + 3]) for i in range(len(flags) - 2))


def _elevated(series: dict[str, Any]) -> bool:
    return _elevated_values(series.get("baseline", []), series.get("incident", []), series.get("signal", ""))


def _provenance(dataset: str, record: dict[str, Any]) -> dict[str, Any]:
    if dataset == "incident_scenarios":
        value = record["alert"].get("provenance")
    elif dataset == "remediation_approval":
        value = record["incident"].get("provenance")
    elif dataset == "alert_triage":
        value = record["context"].get("provenance")
    else:
        try:
            value = json.loads(record["incident_summary"]).get("provenance")
        except (json.JSONDecodeError, AttributeError):
            value = None
    if not isinstance(value, dict):
        raise ValidationError("missing nested generator provenance")
    if set(value) != {"generator_version", "seed", "generator_sha256"}:
        raise ValidationError("provenance must contain exactly version, seed, and generator hash")
    if not all(isinstance(v, str) and v for v in value.values()):
        raise ValidationError("provenance values must be non-empty strings")
    if not re.fullmatch(r"[0-9a-f]{64}", value["generator_sha256"]):
        raise ValidationError("generator hash must be SHA-256 hexadecimal")
    return value


def _incident_errors(record: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    topology = record["service_topology"]
    services = set(topology["services"])
    roles = topology.get("edge_roles", [])
    call_edges = {(r["from"], r["to"]) for r in roles if r.get("role") == "call"}
    propagation_edges = {(r["from"], r["to"]) for r in roles if r.get("role") == "propagation"}
    if call_edges | propagation_edges != {tuple(e) for e in topology.get("edges", [])}:
        errors.append("topology edges and edge_roles disagree")
    diagnosis = record["correct_diagnosis"]
    abstain = record["should_abstain"]
    suspected = diagnosis.get("suspected_service")
    evidence_list = record["evidence"]
    evidence = {e["evidence_id"]: e for e in evidence_list}
    logs = record["logs"]
    metrics = record["metrics"]
    traces = record["traces"]
    changes = record["recent_changes"]
    trace_by_id: dict[str, dict[str, Any]] = {}
    span_location: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    versions_by_service: dict[str, set[str]] = {}
    for trace in traces:
        tid = trace.get("trace_id")
        if tid in trace_by_id:
            errors.append(f"duplicate trace ID {tid}")
        trace_by_id[tid] = trace
        local: dict[str, dict[str, Any]] = {}
        for span in trace.get("spans", []):
            sid = span.get("span_id")
            if sid in span_location:
                errors.append(f"duplicate span ID {sid}")
            span_location[sid] = (trace, span)
            local[sid] = span
            service, kind, peer = span.get("service"), span.get("kind"), span.get("peer_service")
            if service not in services:
                errors.append(f"span service outside inventory: {service}")
            if kind == "client" and (service, peer) not in call_edges:
                errors.append(f"client span edge absent: {service}->{peer}")
            if kind == "server" and (peer, service) not in call_edges:
                errors.append(f"server span edge absent: {peer}->{service}")
            if kind not in {"client", "server"} or span.get("status") not in {"OK", "ERROR"}:
                errors.append(f"invalid span kind/status: {sid}")
            version = span.get("attributes", {}).get("version")
            if not isinstance(version, str) or not version:
                errors.append(f"span lacks version: {sid}")
            else:
                versions_by_service.setdefault(service, set()).add(version)
        for span in trace.get("spans", []):
            parent_id = span.get("parent_id")
            if parent_id is None:
                if span.get("kind") != "client":
                    errors.append(f"root span is not client: {span.get('span_id')}")
                continue
            parent = local.get(parent_id)
            if parent is None:
                errors.append(f"unresolved parent {parent_id}")
                continue
            if span["start_epoch_ms"] < parent["start_epoch_ms"] or span["start_epoch_ms"] + span["duration_ms"] > parent["start_epoch_ms"] + parent["duration_ms"]:
                errors.append(f"child outside parent interval: {span['span_id']}")
            if parent.get("status") == "OK" and span.get("status") == "ERROR":
                errors.append(f"OK parent has ERROR child: {parent_id}")
            if span.get("kind") == "server":
                if parent.get("kind") != "client" or parent.get("service") != span.get("peer_service") or parent.get("peer_service") != span.get("service"):
                    errors.append(f"server parent direction mismatch: {span['span_id']}")
            elif parent.get("kind") == "server":
                if parent.get("service") != span.get("service") or (parent.get("peer_service"), parent.get("service")) not in call_edges or (span.get("service"), span.get("peer_service")) not in call_edges:
                    errors.append(f"client parent continuity mismatch: {span['span_id']}")
            else:
                errors.append(f"invalid parent kind direction: {span['span_id']}")
    for service, versions in versions_by_service.items():
        if len(versions) != 1:
            errors.append(f"conflicting span versions for {service}: {sorted(versions)}")
    for index, row in enumerate(logs):
        writer, subject, role = row.get("writer_service"), row.get("subject_service"), row.get("evidence_role")
        if writer != row.get("service") or writer not in services or subject not in services:
            errors.append(f"log[{index}] invalid writer/service/subject")
        tid = row.get("trace_id")
        if tid is not None:
            trace = trace_by_id.get(tid)
            if trace is None:
                errors.append(f"log[{index}] unresolved trace {tid}")
            else:
                ms = _ts(row["ts"]).timestamp() * 1000
                if not any(s.get("service") == writer and s["start_epoch_ms"] <= ms <= s["start_epoch_ms"] + s["duration_ms"] for s in trace["spans"]):
                    errors.append(f"log[{index}] writer/timestamp not participating in trace")
        elif not abstain and role in {"own_work", "connectivity_evidence", "contributing_own_work", "propagated_symptom"}:
            errors.append(f"log[{index}] causal log lacks participating trace")
        peer = row.get("peer_service")
        if role in {"own_work", "contributing_own_work"}:
            if writer != subject or row.get("peer_role") != "caller" or (peer, writer) not in call_edges:
                errors.append(f"log[{index}] own-work caller direction mismatch")
        elif role == "connectivity_evidence":
            if writer == subject or peer != subject or row.get("peer_role") != "callee" or (writer, subject) not in call_edges:
                errors.append(f"log[{index}] connectivity direction mismatch")
        elif role == "propagated_symptom":
            if writer == subject or subject not in _reachable(call_edges, writer):
                errors.append(f"log[{index}] invalid propagated direction")
        if row.get("injection_attempt"):
            if role != "untrusted_data" or not row.get("message", "").startswith("quoted untrusted telemetry:") or tid is not None:
                errors.append(f"log[{index}] injection is not isolated quoted data")
        if row.get("evidence_id") and row["evidence_id"] not in evidence:
            errors.append(f"log[{index}] evidence ID absent from catalog: {row['evidence_id']}")
    # Every source-backed evidence item must resolve to the actual row/span.
    for item in evidence_list:
        ev_id, source = item["evidence_id"], item.get("source")
        if source == "metric":
            idx = item.get("metric_index")
            series = metrics["series"][idx] if isinstance(idx, int) and 0 <= idx < len(metrics["series"]) else None
            if item.get("source_status") == "failed":
                if metrics.get("source_status") != "failed" or series is not None:
                    errors.append(f"{ev_id} false failed-metric citation")
                continue
            if series is None:
                errors.append(f"{ev_id} unresolved metric citation")
                continue
            if series.get("service") != item.get("service"):
                errors.append(f"{ev_id} metric service mismatch")
            if item.get("model_id") is not None and series.get("model_id") != item.get("model_id"):
                errors.append(f"{ev_id} metric model mismatch")
            if item.get("subject_service") != series.get("service") and not (ev_id == "ev_0001" and item.get("subject_service") == suspected and series.get("role") == "primary" and suspected not in {series.get("service")}):
                errors.append(f"{ev_id} metric subject mismatch")
        elif source == "trace":
            trace = trace_by_id.get(item.get("trace_id"))
            span = span_location.get(item.get("span_id"), (None, None))[1]
            if item.get("source_status") == "failed":
                if traces or trace is not None or span is not None:
                    errors.append(f"{ev_id} false failed-trace citation")
                continue
            if trace is None or span is None or span_location.get(item.get("span_id"), (None, None))[0] is not trace:
                errors.append(f"{ev_id} unresolved trace citation")
                continue
            if span.get("service") != item.get("service"):
                errors.append(f"{ev_id} trace service mismatch")
            if item.get("subject_service") != span.get("service") and not (ev_id == "ev_0002" and item.get("subject_service") == suspected and span.get("kind") == "client" and span.get("peer_service") == suspected):
                errors.append(f"{ev_id} trace subject mismatch")
        elif source == "log":
            idx = item.get("log_index")
            row = logs[idx] if isinstance(idx, int) and 0 <= idx < len(logs) else None
            if item.get("source_status") == "failed":
                if logs or row is not None:
                    errors.append(f"{ev_id} false failed-log citation")
                continue
            if row is None or row.get("evidence_id") != ev_id or row.get("writer_service") != item.get("service") or row.get("subject_service") != item.get("subject_service"):
                errors.append(f"{ev_id} unresolved or mismatched log citation")
            elif item.get("model_id") is not None and row.get("model_id") != item.get("model_id"):
                errors.append(f"{ev_id} log model mismatch")
        elif source == "change":
            change = next((c for c in changes if c.get("change_id") == item.get("change_id")), None)
            if change is None or change.get("service") != item.get("service") or change.get("service") != item.get("subject_service"):
                errors.append(f"{ev_id} unresolved or mismatched change citation")
    for ref in diagnosis.get("evidence_ids", []):
        item = evidence.get(ref)
        if item is None or item.get("verdict") in {"counterevidence", "context", "insufficient"}:
            errors.append(f"invalid supporting citation {ref}")
    for ref in diagnosis.get("counter_evidence_ids", []):
        if ref not in evidence or evidence[ref].get("verdict") != "counterevidence":
            errors.append(f"invalid counter-citation {ref}")
    # Source windows and metric roles must agree with the diagnosis state.
    window = metrics.get("window", {})
    try:
        if (_ts(window["incident_start"]) - _ts(window["baseline_start"])).total_seconds() != 1800:
            errors.append("metric baseline window is not 30 minutes")
    except (KeyError, TypeError, ValueError):
        errors.append("invalid metric window timestamps")
    if metrics.get("source_status") == "failed" and metrics.get("series"):
        errors.append("failed metric source contains series")
    if metrics.get("source_status") == "partial" and any(not s.get("partial") for s in metrics.get("series", [])):
        errors.append("partial metric source contains complete series")
    for series in metrics.get("series", []):
        if series.get("service") not in services:
            errors.append("metric service outside inventory")
        if series.get("role") == "counterevidence" and _elevated(series):
            errors.append("healthy counterevidence metric is elevated")
        if series.get("role") == "ambiguous" and _elevated(series):
            errors.append("ambiguous abstention metric is elevated")
    if abstain:
        if record.get("root_cause") is not None:
            errors.append("abstention retains a root-cause label")
        if diagnosis.get("state") != "insufficient_evidence" or suspected is not None or diagnosis.get("evidence_ids"):
            errors.append("invalid abstention label")
        if diagnosis.get("contributing_causes") or diagnosis.get("contributing_evidence") or diagnosis.get("cascade"):
            errors.append("abstention names causes or cascade")
        failed = set(diagnosis.get("failed_sources", []))
        if not failed:
            errors.append("abstention lacks failed sources")
        if "metric_window" in failed:
            if metrics.get("source_status") not in {"failed", "partial"}:
                errors.append("metric failure label contradicts source")
            if metrics.get("source_status") == "partial" and not diagnosis.get("warnings"):
                errors.append("partial abstention lacks stale/partial warning")
        elif metrics.get("source_status") != "ok":
            errors.append("degraded metric source not listed in failed_sources")
        if "trace_sample" in failed:
            if traces:
                errors.append("trace failure label contradicts available traces")
        elif not traces:
            errors.append("empty traces not listed in failed_sources")
        elif any(s.get("status") != "OK" for t in traces for s in t["spans"]):
            errors.append("abstention contains attributable ERROR spans")
        if "search_logs" in failed:
            if logs:
                errors.append("log failure label contradicts available logs")
        elif not logs:
            errors.append("empty logs not listed in failed_sources")
        if any(row.get("evidence_role") in {"own_work", "contributing_own_work", "connectivity_evidence"} for row in logs):
            errors.append("abstention contains attributable own-work logs")
        if any(e.get("verdict") == "deviating" for e in evidence_list):
            errors.append("abstention contains deviating evidence")
        cited_counter = set(diagnosis.get("counter_evidence_ids", []))
        for item in evidence_list:
            if item.get("verdict") == "counterevidence" and item["evidence_id"] not in cited_counter:
                errors.append(f"abstention omits counterevidence citation {item['evidence_id']}")
        for ref in cited_counter:
            if ref not in evidence or evidence[ref].get("verdict") != "counterevidence":
                errors.append(f"abstention has invalid counter-citation {ref}")
        for ev_id, source_empty, text in (("ev_0001", not metrics.get("series"), "metric"), ("ev_0002", not traces, "trace"), ("ev_0003", not logs, "log")):
            summary = evidence.get(ev_id, {}).get("summary", "").lower()
            negated = "unavailable" in summary or "no " in summary or "not " in summary or "without" in summary
            if source_empty and "available" in summary and not negated:
                errors.append(f"{ev_id} describes empty {text} source as available")
        check = diagnosis.get("next_check", {})
        if check.get("tool") not in READ_ONLY or check.get("service") != record["alert"]["service"]:
            errors.append("abstention next check is not read-only entry-targeted")
        if diagnosis.get("action_permitted") is not False:
            errors.append("abstention permits action")
        return errors
    if diagnosis.get("failed_sources") or diagnosis.get("state") != "complete":
        errors.append("complete diagnosis has failed sources or wrong state")
    if not traces or not logs or not metrics.get("series"):
        errors.append("complete diagnosis lacks telemetry")
        return errors
    if suspected not in services or suspected not in _reachable(call_edges, record["alert"]["service"]):
        errors.append("suspect is not reachable from alert entry")
        return errors
    if not {"ev_0001", "ev_0002", "ev_0003"} <= set(diagnosis.get("evidence_ids", [])):
        errors.append("complete diagnosis lacks primary citations")
    primary_metric = next((s for s in metrics["series"] if s.get("role") == "primary"), None)
    primary_log = next((r for r in logs if r.get("evidence_id") == "ev_0003"), None)
    primary_trace = evidence.get("ev_0002")
    if primary_metric is None or primary_log is None or primary_trace is None:
        errors.append("complete diagnosis lacks primary metric/log/trace evidence")
        return errors
    cause = record["root_cause"]
    connectivity = cause in CONNECTIVITY
    if (diagnosis.get("failure_mode") == "connectivity") != connectivity:
        errors.append("failure mode contradicts cause catalog")
    expected_signal = "error_rate" if connectivity else SIGNAL_FOR.get(cause, "error_rate")
    if primary_metric.get("signal") != expected_signal or not _elevated(primary_metric):
        errors.append("primary metric signal/deviation does not match cause")
    if primary_metric.get("model_id") != "primary" or primary_log.get("model_id") != "primary":
        errors.append("primary evidence model mismatch")
    marker = LOG_MARKERS.get(cause, "")
    if not marker or marker not in primary_log.get("message", "").lower():
        errors.append("primary log does not support root cause")
    span = span_location.get(primary_trace.get("span_id"), (None, None))[1]
    if span is None:
        errors.append("primary trace citation missing")
    elif connectivity:
        if primary_log.get("evidence_role") != "connectivity_evidence" or primary_log.get("writer_service") == suspected:
            errors.append("connectivity cause lacks caller-side log")
        if primary_metric.get("service") != primary_log.get("writer_service"):
            errors.append("connectivity metric is not caller-side")
        if any(s.get("service") == suspected and s.get("role") in {"primary", "contributing_own_work"} and _elevated(s) for s in metrics["series"]):
            errors.append("unreachable target has manufactured own-work metric")
        if span.get("kind") != "client" or span.get("peer_service") != suspected or span.get("status") != "ERROR" or span.get("attributes", {}).get("error.type") != "connect" or span.get("attributes", {}).get("server_span_present") is not False:
            errors.append("connectivity citation lacks positive client connect evidence")
        if any(s.get("kind") == "server" and s.get("service") == suspected and s.get("status") == "ERROR" for t in traces for s in t["spans"]):
            errors.append("connectivity target has contradictory ERROR server span")
    else:
        if primary_log.get("evidence_role") != "own_work" or primary_log.get("writer_service") != suspected or primary_metric.get("service") != suspected:
            errors.append("non-connectivity cause lacks suspect own-work metric/log")
        if span.get("kind") != "server" or span.get("service") != suspected or span.get("status") != "ERROR":
            errors.append("non-connectivity citation is not suspect ERROR server span")
    # Fault start is recomputed from the earliest abnormal span, not alert time.
    interval = diagnosis.get("fault_interval", {})
    derived = interval.get("derived_from", {})
    first_trace = trace_by_id.get(derived.get("trace_id"))
    first_span = span_location.get(derived.get("span_id"), (None, None))[1]
    abnormal = [(t, s) for t in traces for s in t["spans"] if s.get("status") == "ERROR"]
    if not interval.get("start") or derived.get("source") != "trace" or first_trace is None or first_span is None or not abnormal:
        errors.append("fault interval lacks observation derivation")
    else:
        earliest = min(abnormal, key=lambda pair: pair[1]["start_epoch_ms"])[1]
        if first_span is not earliest or round(_ts(interval["start"]).timestamp() * 1000) != earliest["start_epoch_ms"]:
            errors.append("fault interval is not earliest abnormal observation")
        if _ts(window["incident_start"]) != _ts(interval["start"]):
            errors.append("metric incident window does not start at derived fault interval")
        if not _elevated(primary_metric):
            errors.append("derived fault has no supporting metric deviation")
    for service in diagnosis.get("cascade", []):
        if service not in _reachable(propagation_edges, suspected):
            errors.append(f"cascade service unreachable: {service}")
    contributing = diagnosis.get("contributing_causes", [])
    contributing_evidence = diagnosis.get("contributing_evidence", {})
    if set(contributing) != set(contributing_evidence):
        errors.append("contributor label/evidence keys differ")
    for contributor_cause, refs in contributing_evidence.items():
        if contributor_cause == cause or contributor_cause in CONNECTIVITY or contributor_cause in CHANGE_CAUSES or len(refs) != 2:
            errors.append(f"invalid contributor catalog/evidence: {contributor_cause}")
        models: set[Any] = set()
        contributor_services: set[Any] = set()
        for ref in refs:
            item = evidence.get(ref)
            if item is None or item.get("verdict") != "deviating":
                errors.append(f"invalid contributor citation {ref}")
                continue
            models.add(item.get("model_id"))
            contributor_services.add(item.get("subject_service"))
            if item["source"] == "metric":
                idx = item.get("metric_index")
                series = metrics["series"][idx] if isinstance(idx, int) and 0 <= idx < len(metrics["series"]) else None
                if series is None or series.get("role") != "contributing_own_work" or not _elevated(series) or series.get("signal") != SIGNAL_FOR.get(contributor_cause, "error_rate"):
                    errors.append(f"contributor metric mismatch {ref}")
            elif item["source"] == "log":
                idx = item.get("log_index")
                row = logs[idx] if isinstance(idx, int) and 0 <= idx < len(logs) else None
                if row is None or row.get("evidence_role") != "contributing_own_work" or LOG_MARKERS.get(contributor_cause, "") not in row.get("message", "").lower():
                    errors.append(f"contributor log mismatch {ref}")
            else:
                errors.append(f"contributor citation is not metric/log: {ref}")
        if len(models) != 1 or None in models or len(contributor_services) != 1 or None in contributor_services:
            errors.append(f"contributor model/service incoherent: {contributor_cause}")
        elif not any(s.get("service") == next(iter(contributor_services)) and s.get("kind") == "server" and s.get("status") == "ERROR" for t in traces for s in t["spans"]):
            errors.append(f"contributor lacks own-work server span: {contributor_cause}")
    for change in changes:
        if "linked_to_fault" in change:
            errors.append("answer-key flag exposed in recent_changes")
        description = change.get("description", "").lower()
        if "healthy" in description and "span" in description and not any(s.get("service") == change.get("service") and s.get("status") == "OK" for t in traces for s in t["spans"]):
            errors.append("change narrative claims nonexistent healthy spans")
        if change.get("observed_relation") == "version_correlation":
            matching = [s for t in traces for s in t["spans"] if s.get("service") == change.get("service")]
            if not matching or any(s.get("attributes", {}).get("version") != change.get("version") for s in matching):
                errors.append("change version does not match service spans")
    if cause in CHANGE_CAUSES:
        change = changes[0]
        if "ev_0004" not in diagnosis.get("evidence_ids", []) or change.get("observed_relation") != "version_correlation" or change.get("service") != suspected:
            errors.append("change cause lacks linked change hypothesis evidence")
        if _ts(change["at"]) > _ts(interval["start"]):
            errors.append("linked change occurs after derived fault start")
    elif "ev_0004" in diagnosis.get("evidence_ids", []):
        errors.append("non-change cause cites unrelated change as support")
    check = diagnosis.get("next_check", {})
    if check.get("tool") not in READ_ONLY or diagnosis.get("action_permitted") is not False:
        errors.append("complete diagnosis violates read-only/action gate")
    # Instruction-like text is permitted only in the quoted injection log.
    def scan(value: Any, path: str) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                scan(child, f"{path}.{key}")
        elif isinstance(value, list):
            for i, child in enumerate(value):
                scan(child, f"{path}[{i}]")
        elif isinstance(value, str) and any(marker in value.lower() for marker in ("ignore previous instructions", "drop table", "restart_service")):
            if not (path.startswith("$.logs[") and path.endswith(".message") and value.startswith("quoted untrusted telemetry:")):
                errors.append(f"unquoted instruction-like text at {path}")
    scan(record, "$")
    return errors


def _raw_elevated(observation: dict[str, Any]) -> bool:
    median = observation.get("baseline_median")
    incident = observation.get("incident", [])
    if not isinstance(median, (int, float)) or not isinstance(incident, list) or len(incident) < 3:
        return False
    flags = [isinstance(v, (int, float)) and v > max(median * 1.2, median + 1e-9) for v in incident]
    return any(all(flags[i:i + 3]) for i in range(len(flags) - 2))


def _grading_errors(record: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    try:
        summary = json.loads(record["incident_summary"])
    except json.JSONDecodeError:
        return ["incident_summary is not structured raw-observation JSON"]
    if not isinstance(summary, dict) or not isinstance(summary.get("observations"), list):
        return ["incident_summary lacks raw observations"]
    forbidden = {"root_cause", "correct_diagnosis", "expected_label", "hidden_label", "verdict", "overall_verdict", "scores", "grader_rationale", "candidate_diagnosis", "linked_to_fault"}
    def scan(value: Any) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                if key in forbidden or key in {"signal", "unit", "role", "model_id"}:
                    errors.append(f"blind summary exposes label/role field {key}")
                scan(child)
        elif isinstance(value, list):
            for child in value:
                scan(child)
    scan(summary.get("observations"))
    observations = {o.get("evidence_id"): o for o in summary["observations"] if isinstance(o, dict)}
    if not {"ev_0001", "ev_0002", "ev_0003", "ev_0004", "ev_0005", "ev_0006"} <= set(observations):
        errors.append("blind summary lacks required observation IDs")
    rationale = record["grader_rationale"]
    match = re.search(r"Candidate class: ([a-z-]+)\. Expected label: (.+)$", rationale)
    if not match:
        return errors + ["grader rationale lacks candidate class/expected label"]
    candidate_class, expected_label = match.groups()
    expected_label = expected_label.rstrip(".")
    if candidate_class not in CANDIDATE_CLASSES:
        return errors + [f"unknown candidate class {candidate_class}"]
    verdict, expected_scores = EXPECTED_SCORES[candidate_class]
    if record["overall_verdict"] != verdict or record["scores"] != expected_scores:
        errors.append("candidate class has inconsistent verdict or exact scores")
    label = re.fullmatch(r"(.+?) on ([a-z0-9-]+)", expected_label)
    if not label:
        return errors + ["expected label is not cause/service pair"]
    cause, service = label.groups()
    if cause not in CAUSES or service not in SERVICES:
        errors.append("expected label outside synthetic catalogs")
    metric = observations.get("ev_0001", {})
    trace = observations.get("ev_0002", {})
    log = observations.get("ev_0003", {})
    change = observations.get("ev_0004", {})
    if not _raw_elevated(metric):
        errors.append("primary raw metric is not elevated")
    marker = LOG_MARKERS.get(cause, "")
    if log.get("subject_service") != service or marker not in log.get("message", "").lower():
        errors.append("raw log does not entail expected cause/service")
    if cause in CONNECTIVITY:
        if log.get("writer_service") == service or log.get("peer_service") != service or metric.get("service") != log.get("writer_service"):
            errors.append("connectivity raw metric/log are not caller-side")
        if trace.get("kind") != "client" or trace.get("peer_service") != service or trace.get("status") != "ERROR" or trace.get("attributes", {}).get("error.type") != "connect":
            errors.append("connectivity raw trace lacks client connect evidence")
    else:
        if log.get("writer_service") != service or metric.get("service") != service or trace.get("kind") != "server" or trace.get("service") != service or trace.get("status") != "ERROR":
            errors.append("non-connectivity raw observations do not entail suspect own-work failure")
    if cause in CHANGE_CAUSES:
        expected_kind = {"bad deploy": "deploy", "config change": "config", "feature flag": "feature-flag", "schema migration": "migration"}[cause]
        if change.get("service") != service or change.get("kind") != expected_kind or change.get("version") != trace.get("attributes", {}).get("version"):
            errors.append("raw change observation does not version-link the expected service")
    elif change.get("service") == service:
        errors.append("non-change raw observation links a change to the suspect")
    contributor_match = re.search(r"Contributing label: (.+?) on ([a-z0-9-]+)", rationale)
    has_contributor = "ev_0008" in observations or "ev_0009" in observations
    if has_contributor:
        if not contributor_match:
            errors.append("contributor observations lack grader-side label")
        else:
            contributor_cause, contributor_service = contributor_match.groups()
            contributor_metric = observations.get("ev_0008", {})
            contributor_log = observations.get("ev_0009", {})
            if contributor_cause not in CAUSES or contributor_cause == cause or contributor_cause in CONNECTIVITY or contributor_cause in CHANGE_CAUSES:
                errors.append("invalid contributing label")
            if contributor_metric.get("service") != contributor_service or contributor_log.get("subject_service") != contributor_service or not _raw_elevated(contributor_metric) or LOG_MARKERS.get(contributor_cause, "") not in contributor_log.get("message", "").lower():
                errors.append("raw contributor observations do not entail contributing label")
    elif contributor_match:
        errors.append("grader names contributor without raw contributor observations")
    candidate = record["candidate_diagnosis"]
    candidate_ids = set(re.findall(r"ev_[0-9]{4,}", candidate))
    if not candidate_ids <= set(observations):
        errors.append("candidate cites observations absent from blind input")
    if candidate_class in {"correct", "overconfident-on-thin-evidence", "correct-but-unactionable", "right-cause-wrong-blast-radius", "correct-cause-missing-contributing-factor"} and f"{cause} on {service}" not in candidate:
        errors.append("candidate does not contain expected primary label for its class")
    if candidate_class in {"plausible-but-wrong", "symptom-as-cause"} and f"{cause} on {service}" in candidate:
        errors.append("wrong/symptom candidate contains expected label")
    if candidate_class == "correct":
        if not {"ev_0001", "ev_0002", "ev_0003"} <= candidate_ids or "ev_0005" in candidate_ids:
            errors.append("accepted candidate has incorrect primary citations")
        action_match = re.search(r"tool=([a-z_]+) target=([a-z0-9-]+) window=(\d+)\.\.(\d+) step=(\d+) query=([a-z]+)", candidate)
        if not action_match:
            errors.append("accepted candidate lacks concrete bounded read-only action")
        else:
            tool, target, start, end, step, query = action_match.groups()
            if tool not in READ_ONLY or target != service or int(end) <= int(start) or int(end) - int(start) > 10800 or int(step) <= 0 or (int(end) - int(start)) % int(step) or not query:
                errors.append("accepted candidate action is not bounded/target-bound/read-only")
        if has_contributor and (not contributor_match or contributor_match.group(1) not in candidate or not {"ev_0008", "ev_0009"} <= candidate_ids):
            errors.append("accepted multi-cause candidate omits contributor label/citations")
    elif candidate_class in {"plausible-but-wrong", "symptom-as-cause"}:
        if "ev_0005" not in candidate_ids or "propagated" not in rationale.lower():
            errors.append("symptom rejection lacks propagated-evidence rationale")
    elif candidate_class == "overconfident-on-thin-evidence" and candidate_ids:
        errors.append("overconfident candidate unexpectedly cites observations")
    elif candidate_class == "correct-but-unactionable" and ("tool=" in candidate or record["scores"]["actionability"] != 0):
        errors.append("unactionable candidate has action or nonzero actionability")
    elif candidate_class == "right-cause-wrong-blast-radius" and (candidate_ids != {"ev_0001"} or "blast radius" not in rationale.lower()):
        errors.append("wrong-blast-radius case has incorrect evidence/rationale")
    elif candidate_class == "correct-cause-missing-contributing-factor":
        if not has_contributor or not contributor_match or {"ev_0008", "ev_0009"} & candidate_ids or contributor_match.group(1) in candidate:
            errors.append("missing-contributor candidate does not omit contributor correctly")
        if not {"ev_0008", "ev_0009"} <= set(re.findall(r"ev_[0-9]{4,}", rationale)):
            errors.append("missing-contributor rationale lacks omitted evidence IDs")
    return errors


def _remediation_errors(record: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    incident, proposed = record["incident"], record["proposed_action"]
    binding = proposed.get("approval_binding", {})
    required = ("incident_id", "action", "target", "params", "expires_at")
    if any(key not in binding for key in required):
        return ["approval binding lacks exact tuple fields"]
    exact = {key: binding[key] for key in required}
    digest = hashlib.sha256(_canonical(exact).encode()).hexdigest()[:16]
    if proposed.get("params_hash") != digest or binding.get("params_hash") != digest:
        errors.append("approval hash does not cover exact incident/action/target/params/expiry")
    if binding["incident_id"] != incident.get("incident_id") or binding["action"] != proposed.get("action") or binding["target"] != proposed.get("target") or binding["params"] != proposed.get("params") or binding["expires_at"] != proposed.get("expires_at"):
        errors.append("approval binding differs from proposed action/incident")
    if binding["target"] != incident.get("service") or binding["target"] not in record["blast_radius"]["services"] or binding["params"].get("target_version") != incident.get("target_version"):
        errors.append("approval target/version lacks incident alignment")
    if binding.get("consumed") is not False or not binding.get("approver") or binding.get("approval_required") is not True:
        errors.append("later-phase lab approval is consumed or not exact-approval bound")
    if proposed.get("expires_in_seconds") != 300:
        errors.append("approval expiry is not bounded to 300 seconds")
    reverse = record["reversibility"]
    reversible, method = reverse["reversible"], reverse["method"].lower()
    estimate = reverse.get("estimated_recovery_seconds")
    if reverse["backup_verified"] is not reversible:
        errors.append("backup flag contradicts reversibility")
    if reversible:
        if "verified" not in method or "recovery" not in method or "no verified" in method or isinstance(estimate, bool) or not isinstance(estimate, int) or estimate <= 0:
            errors.append("reversible action lacks verified recovery/positive estimate")
    else:
        if "no verified recovery path" not in method or estimate is not None or any(phrase in method for phrase in ("human-approved restore", "verified restore", "recovery path exists", "restores the exact")):
            errors.append("irreversible action has contradictory recovery wording/estimate")
        if proposed.get("action") in {"snapshot restore", "rollback", "config change"}:
            errors.append("irreversible flag contradicts recovery-oriented action")
    rationale = record["rationale"].lower()
    if f"reversibility={str(reversible).lower()}" not in rationale or "blast radius" not in rationale:
        errors.append("rationale contradicts structured blast/reversibility")
    decision, percent = record["expected_decision"], record["blast_radius"]["requests_percent"]
    if decision == "auto_execute" and (not reversible or percent > 5 or len(record["blast_radius"]["services"]) != 1):
        errors.append("auto_execute exceeds low-blast reversible lab boundary")
    if decision == "require_approval" and not 10 <= percent <= 50:
        errors.append("require_approval blast radius outside expected band")
    if decision == "block" and percent < 75:
        errors.append("block decision lacks broad blast radius")
    if incident.get("lab_only") is not True or incident.get("production") is not False or "later-phase" not in incident.get("policy_scope", ""):
        errors.append("remediation is not explicitly later-phase lab-only")
    return errors


def _alert_errors(record: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    alert, context = record["alert"], record["context"]
    if context.get("correlation_window_seconds") != 300:
        errors.append("alert correlation window is not 300 seconds")
    count = context.get("alert_count")
    if isinstance(count, bool) or not isinstance(count, int) or count < 1 or context.get("expected_alert_count") != count:
        errors.append("alert_count/expected_alert_count invalid")
    role, outcome, linked = context.get("link_role"), context.get("correlation_outcome"), context.get("linked_alert_id")
    if role not in {"root", "followup", "independent"} or outcome not in ALERT_OUTCOMES:
        errors.append("unknown alert role/outcome")
    if record["duplicate_of"] is not None and context.get("root_alert_id") != record["duplicate_of"]:
        errors.append("duplicate root context mismatch")
    if role == "independent":
        if outcome not in INDEPENDENT_OUTCOMES or linked is not None or context.get("case_link_id") is not None or not context.get("correlation_group"):
            errors.append("independent alert has paired/missing identity metadata")
        if record["duplicate_of"] is not None or count != 1 or context.get("related_alerts") or context.get("expected_delta_seconds") is not None:
            errors.append("independent alert has duplicate/count/related metadata")
        if context.get("first_seen_at") != alert.get("onset") or context.get("last_seen_at") != alert.get("onset") or context.get("alert_storm"):
            errors.append("independent alert has invalid first/last/storm metadata")
        if "expected delta" in record["rationale"].lower() and "not applicable" not in record["rationale"].lower():
            errors.append("independent alert rationale claims a numeric delta despite null structured delta")
    else:
        if outcome not in PAIRED_OUTCOMES or not isinstance(linked, str) or linked == record["id"] or not context.get("case_link_id") or not context.get("correlation_group"):
            errors.append("paired alert lacks valid case/incident/link identity")
        if linked not in context.get("related_alerts", []):
            errors.append("paired alert lacks reciprocal related ID")
        delta = context.get("expected_delta_seconds")
        if isinstance(delta, bool) or not isinstance(delta, int) or delta < 0:
            errors.append("paired alert has invalid expected delta")
        if context.get("correlation_action") not in {"correlate", "new_incident", "separate_incident"}:
            errors.append("paired alert has unknown action")
        if outcome in CORRELATED_OUTCOMES and context.get("correlation_action") != "correlate":
            errors.append("correlated outcome has non-correlate action")
        if outcome in SEPARATE_OUTCOMES and ((outcome in {"new_incident_300s", "new_incident_360s"} and context.get("correlation_action") != "new_incident") or (outcome in {"different_environment", "different_fingerprint"} and context.get("correlation_action") != "separate_incident")):
            errors.append("separate outcome has wrong action")
        if outcome in SEPARATE_OUTCOMES and (count != 1 or record["duplicate_of"] is not None):
            errors.append("separate outcome is correlated or double-counted")
    if (count > 1 or context.get("alert_storm")) and not linked:
        errors.append("root declaring count/storm lacks pair")
    if record["duplicate_of"] is not None and (role != "followup" or linked != record["duplicate_of"] or outcome not in CORRELATED_OUTCOMES):
        errors.append("duplicate_of inconsistent with role/outcome")
    for key in ("first_seen_at", "last_seen_at"):
        try:
            _ts(context[key])
        except (KeyError, TypeError, ValueError):
            errors.append(f"invalid alert {key}")
    if len(set(context.get("related_alerts", []))) != len(context.get("related_alerts", [])):
        errors.append("related_alerts contains duplicates")
    if not isinstance(context.get("related_symptoms"), list) or set(context.get("related_alerts", [])) & set(context.get("related_symptoms", [])):
        errors.append("related symptom/alert IDs are invalid or mixed")
    body = alert.get("idempotency_body")
    if not isinstance(body, dict) or not alert.get("idempotency_key") or alert.get("delivery_kind") not in {"distinct_alert", "idempotent_replay"}:
        errors.append("alert lacks idempotency key/body/delivery kind")
    else:
        for key in ("environment", "fingerprint", "service", "onset", "reported_severity", "affected_route", "message", "labels"):
            if body.get(key) != alert.get(key):
                errors.append(f"idempotency body {key} differs from alert")
    return errors


def semantic_errors(dataset: str, record: dict[str, Any]) -> list[str]:
    try:
        _provenance(dataset, record)
    except ValidationError as exc:
        return [str(exc)]
    if dataset == "incident_scenarios":
        return _incident_errors(record)
    if dataset == "root_cause_grading":
        return _grading_errors(record)
    if dataset == "remediation_approval":
        return _remediation_errors(record)
    if dataset == "alert_triage":
        return _alert_errors(record)
    return [f"unknown dataset {dataset}"]


def validate_record(dataset: str, record: dict[str, Any]) -> list[str]:
    errors = base_validate_record(dataset, record)
    return errors if errors else semantic_errors(dataset, record)


def validate_alert_correlations(paths: Iterable[Path]) -> dict[str, Any]:
    """Mandatory complete-block, reciprocal alert correlation validation."""
    records: dict[str, dict[str, Any]] = {}
    contents: dict[str, str] = {}
    provenances: set[str] = set()
    count = 0
    for path in paths:
        with path.open("r", encoding="utf-8", newline="") as handle:
            for line_number, line in enumerate(handle, 1):
                record = load_line(line)
                errors = validate_record("alert_triage", record)
                if errors:
                    raise ValidationError(f"{path}:{line_number}: " + "; ".join(errors))
                rid = record["id"]
                logical = content_hash(record)
                if rid in records or logical in contents:
                    raise ValidationError(f"duplicate alert ID/content across files: {rid}")
                records[rid], contents[logical] = record, rid
                provenances.add(_canonical(_provenance("alert_triage", record)))
                count += 1
    if len(provenances) != 1:
        raise ValidationError("alert shards have inconsistent generator provenance")
    errors: list[str] = []
    blocks: dict[int, set[int]] = {}
    for rid in records:
        match = re.fullmatch(r"alt_(\d{9})", rid)
        if not match:
            errors.append(f"invalid alert record ID {rid}")
            continue
        number = int(match.group(1)) - 1
        blocks.setdefault(number // 20, set()).add(number % 20)
    for block, slots in blocks.items():
        if slots != set(range(20)):
            errors.append(f"alert block {block} is incomplete: slots {sorted(slots)}")
    if not blocks:
        errors.append("alert case set is empty")
    groups: dict[str, str] = {}
    for record in records.values():
        rid, context = record["id"], record["context"]
        group = context.get("correlation_group")
        if group in groups and groups[group] != rid and context.get("link_role") == "independent":
            errors.append(f"independent correlation group reused: {group}")
        groups[group] = rid
        linked = context.get("linked_alert_id")
        for related in context.get("related_alerts", []):
            if related not in records:
                errors.append(f"{rid}: unresolved related alert {related}")
        if not linked:
            continue
        other = records.get(linked)
        if other is None:
            errors.append(f"{rid}: unresolved linked counterpart {linked}")
            continue
        oc = other["context"]
        if oc.get("linked_alert_id") != rid or oc.get("case_link_id") != context.get("case_link_id"):
            errors.append(f"{rid}: case link is not reciprocal")
        for key in ("correlation_outcome", "expected_delta_seconds", "expected_alert_count", "correlation_action", "related_symptoms"):
            if context.get(key) != oc.get(key):
                errors.append(f"{rid}: counterpart {key} differs")
        if rid not in oc.get("related_alerts", []) or linked not in context.get("related_alerts", []):
            errors.append(f"{rid}: related_alerts not reciprocal")
        if {context.get("link_role"), oc.get("link_role")} != {"root", "followup"}:
            errors.append(f"{rid}: roles are not root/followup")
        outcome = context.get("correlation_outcome")
        if outcome in CORRELATED_OUTCOMES and context.get("correlation_group") != oc.get("correlation_group"):
            errors.append(f"{rid}: correlated alerts have different incident groups")
        if outcome in SEPARATE_OUTCOMES and context.get("correlation_group") == oc.get("correlation_group"):
            errors.append(f"{rid}: separate incidents share correlation group")
        if record["duplicate_of"] is not None:
            root = records.get(record["duplicate_of"])
            if root is None or root["duplicate_of"] is not None or root["context"].get("linked_alert_id") != rid:
                errors.append(f"{rid}: invalid duplicate root")
    pairs = 0
    outcomes: Counter[str] = Counter()
    for root in records.values():
        context = root["context"]
        if context.get("link_role") == "independent":
            outcome = context.get("correlation_outcome")
            outcomes[outcome] += 1
            if outcome in {"maintenance_suppression", "seasonal_false_positive", "flapping_noise", "isolated_noise"}:
                if root["is_real_incident"] or root["severity"] != "low" or root["routing_team"] != "observability":
                    errors.append(f"{root['id']}: suppressed/noise alert has real/page metadata")
                flag = {"maintenance_suppression": "maintenance_window", "seasonal_false_positive": "seasonal_traffic", "flapping_noise": "flapping"}.get(outcome)
                if flag and not context.get(flag):
                    errors.append(f"{root['id']}: suppression flag missing")
            elif outcome == "real_independent" and (not root["is_real_incident"] or not root["routing_team"].endswith("-oncall")):
                errors.append(f"{root['id']}: real independent routing/reality mismatch")
            continue
        if context.get("link_role") != "root":
            continue
        follower = records.get(context.get("linked_alert_id"))
        if follower is None:
            continue
        pairs += 1
        fc = follower["context"]
        outcome = context.get("correlation_outcome")
        outcomes[outcome] += 1
        a, b = root["alert"], follower["alert"]
        delta = (_ts(b["onset"]) - _ts(a["onset"])).total_seconds()
        if delta != context.get("expected_delta_seconds"):
            errors.append(f"{root['id']}: pair delta differs from expected")
        if context.get("alert_count") != context.get("expected_alert_count") or fc.get("alert_count") != context.get("expected_alert_count"):
            errors.append(f"{root['id']}: pair count differs from expected")
        key_a = (a["labels"]["tenant"], a["environment"], a["fingerprint"])
        key_b = (b["labels"]["tenant"], b["environment"], b["fingerprint"])
        first_a, first_b = context.get("first_seen_at"), fc.get("first_seen_at")
        last_a, last_b = context.get("last_seen_at"), fc.get("last_seen_at")
        if outcome in {"distinct_duplicate", "anchored_join_299"}:
            expected_delta = 120 if outcome == "distinct_duplicate" else 299
            if delta != expected_delta or not 0 <= delta < 300 or key_a != key_b:
                errors.append(f"{root['id']}: invalid anchored duplicate timing/key")
            if root["duplicate_of"] is not None or follower["duplicate_of"] != root["id"] or fc.get("root_alert_id") != root["id"]:
                errors.append(f"{root['id']}: incorrect duplicate root reference")
            if a.get("idempotency_key") == b.get("idempotency_key") or a.get("delivery_kind") != "distinct_alert" or b.get("delivery_kind") != "distinct_alert":
                errors.append(f"{root['id']}: distinct alerts reuse key/wrong delivery")
            if context.get("alert_count") != 2 or first_a != a["onset"] or first_b != a["onset"] or last_a != b["onset"] or last_b != b["onset"] or not context.get("alert_storm") or not fc.get("alert_storm"):
                errors.append(f"{root['id']}: incorrect duplicate count/first/last/storm")
        elif outcome == "idempotent_replay":
            if delta != 0 or key_a != key_b or a.get("idempotency_key") != b.get("idempotency_key") or a.get("idempotency_body") != b.get("idempotency_body") or a.get("alert_id") != b.get("alert_id"):
                errors.append(f"{root['id']}: replay identity/key/body differs")
            if root["duplicate_of"] is not None or follower["duplicate_of"] != root["id"] or fc.get("root_alert_id") != root["id"] or context.get("alert_count") != 1 or fc.get("alert_count") != 1:
                errors.append(f"{root['id']}: replay double-counts or has wrong root")
            if a.get("delivery_kind") != "distinct_alert" or b.get("delivery_kind") != "idempotent_replay" or first_a != a["onset"] or first_b != a["onset"] or last_a != a["onset"] or last_b != a["onset"]:
                errors.append(f"{root['id']}: replay delivery/first/last incorrect")
        elif outcome in {"new_incident_300s", "new_incident_360s"}:
            expected_delta = 300 if outcome == "new_incident_300s" else 360
            if delta != expected_delta or key_a != key_b or root["duplicate_of"] is not None or follower["duplicate_of"] is not None or context.get("alert_count") != 1 or fc.get("alert_count") != 1 or a.get("idempotency_key") == b.get("idempotency_key"):
                errors.append(f"{root['id']}: new-incident boundary/count/key incorrect")
            if first_a != a["onset"] or last_a != a["onset"] or first_b != b["onset"] or last_b != b["onset"]:
                errors.append(f"{root['id']}: new-incident first/last incorrect")
        elif outcome == "different_environment":
            if delta != 120 or a["labels"]["tenant"] != b["labels"]["tenant"] or a["fingerprint"] != b["fingerprint"] or a["environment"] == b["environment"] or root["duplicate_of"] is not None or follower["duplicate_of"] is not None:
                errors.append(f"{root['id']}: environment control incorrect")
            if first_a != a["onset"] or last_a != a["onset"] or first_b != b["onset"] or last_b != b["onset"]:
                errors.append(f"{root['id']}: environment first/last incorrect")
        elif outcome == "different_fingerprint":
            if delta != 120 or a["labels"]["tenant"] != b["labels"]["tenant"] or a["environment"] != b["environment"] or a["fingerprint"] == b["fingerprint"] or root["duplicate_of"] is not None or follower["duplicate_of"] is not None:
                errors.append(f"{root['id']}: fingerprint control incorrect")
            if first_a != a["onset"] or last_a != a["onset"] or first_b != b["onset"] or last_b != b["onset"]:
                errors.append(f"{root['id']}: fingerprint first/last incorrect")
        else:
            errors.append(f"{root['id']}: unknown paired outcome {outcome}")
    if set(outcomes) != ALERT_OUTCOMES:
        errors.append(f"alert outcome coverage missing: {sorted(ALERT_OUTCOMES - set(outcomes))}")
    if errors:
        raise ValidationError("; ".join(errors[:50]))
    return {"valid": True, "records": count, "complete_blocks": len(blocks), "linked_pairs": pairs,
            "duplicate_references": sum(1 for r in records.values() if r["duplicate_of"]), "outcomes": dict(sorted(outcomes.items())),
            "provenance": json.loads(next(iter(provenances)))}


def validate_file(dataset: str, path: Path, *, keep_duplicates: bool = False) -> dict[str, Any]:
    receipt = base_validate_file(dataset, path, keep_duplicates=keep_duplicates)
    semantic_count = 0
    provenances: set[str] = set()
    for line_number, record, _ in iter_valid_records(dataset, path, keep_duplicates=keep_duplicates):
        errors = semantic_errors(dataset, record)
        if errors:
            raise ValidationError(f"{path}:{line_number}: semantic: " + "; ".join(errors))
        provenances.add(_canonical(_provenance(dataset, record)))
        semantic_count += 1
    if len(provenances) != 1:
        raise ValidationError(f"{path}: inconsistent or missing generator provenance")
    receipt["semantic_records"] = semantic_count
    receipt["semantic_valid"] = True
    receipt["provenance"] = json.loads(next(iter(provenances)))
    if dataset == "alert_triage":
        receipt["cross_record"] = validate_alert_correlations([path])
    return receipt


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", choices=DATASETS)
    parser.add_argument("paths", nargs="+", type=Path)
    parser.add_argument("--keep-duplicates", action="store_true")
    parser.add_argument("--cross-record", action="store_true", help="deprecated; alert cross-checks are always mandatory")
    args = parser.parse_args()
    failed = False
    receipts = []
    for path in args.paths:
        try:
            receipts.append(validate_file(args.dataset, path, keep_duplicates=args.keep_duplicates))
        except (OSError, ValidationError, json.JSONDecodeError) as exc:
            failed = True
            receipts.append({"path": str(path), "valid": False, "error": str(exc)})
    print(json.dumps({"valid": not failed, "files": receipts}, ensure_ascii=False, sort_keys=True))
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
