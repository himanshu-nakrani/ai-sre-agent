#!/usr/bin/env python3
"""Independent, streaming validation for the synthetic eval JSONL files.

This module deliberately does not import the generator's record or label
functions.  It checks the published data contract and SPEC-derived invariants.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

DATASETS = ("incident_scenarios", "root_cause_grading", "remediation_approval", "alert_triage")
CAUSES = frozenset((
    "bad deploy", "config change", "dependency outage", "resource exhaustion", "noisy neighbour",
    "cert expiry", "DNS", "queue backlog", "DB lock", "feature flag", "clock skew",
    "connection-pool exhaustion", "cache stampede", "retry storm", "disk full", "OOM kill",
    "TLS handshake failure", "schema migration", "rate-limit cascade", "GC pause",
    "thread-pool saturation", "split-brain", "stale cache", "poison message",
))
SEVERITIES = frozenset(("low", "medium", "high", "critical"))
TOOLS = frozenset(("metric_window", "trace_sample", "search_logs", "list_changes"))
ACTIONS = frozenset((
    "restart", "rollback", "scale", "failover", "config change", "traffic shift", "data deletion",
    "cache flush", "queue purge", "feature-flag toggle", "connection draining", "index rebuild",
    "snapshot restore",
))
DECISIONS = frozenset(("auto_execute", "require_approval", "block"))
VERDICTS = frozenset(("accept", "revise", "reject"))
SCORE_NAMES = frozenset(("correctness", "evidence_use", "calibration", "actionability"))
EVIDENCE_ID = re.compile(r"^ev_[0-9]{4,}$")
HEX16 = re.compile(r"^[0-9a-f]{16}$")
REQUIRED = {
    "incident_scenarios": frozenset(("id", "service_topology", "alert", "logs", "metrics", "traces", "recent_changes", "root_cause", "evidence", "correct_diagnosis", "should_abstain")),
    "root_cause_grading": frozenset(("id", "incident_summary", "candidate_diagnosis", "scores", "overall_verdict", "grader_rationale")),
    "remediation_approval": frozenset(("id", "incident", "proposed_action", "blast_radius", "reversibility", "expected_decision", "rationale")),
    "alert_triage": frozenset(("id", "alert", "context", "severity", "is_real_incident", "duplicate_of", "routing_team", "rationale")),
}


class ValidationError(ValueError):
    pass


class DuplicateKey(ValidationError):
    pass


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise DuplicateKey(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _constant(value: str) -> None:
    raise ValidationError(f"non-finite JSON number {value}")


def load_line(line: str) -> dict[str, Any]:
    value = json.loads(line, object_pairs_hook=_object, parse_constant=_constant)
    if not isinstance(value, dict):
        raise ValidationError("record is not a JSON object")
    return value


def canonical(record: dict[str, Any], *, include_id: bool = True) -> bytes:
    value = dict(record)
    if not include_id:
        value.pop("id", None)
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def content_hash(record: dict[str, Any]) -> str:
    """Hash logical content, excluding only the coordinator-assigned record ID."""
    return hashlib.sha256(canonical(record, include_id=False)).hexdigest()


def full_hash(record: dict[str, Any]) -> str:
    return hashlib.sha256(canonical(record)).hexdigest()


def _dict(value: Any, name: str, errors: list[str]) -> dict[str, Any]:
    if not isinstance(value, dict):
        errors.append(f"{name} must be an object")
        return {}
    return value


def _list(value: Any, name: str, errors: list[str]) -> list[Any]:
    if not isinstance(value, list):
        errors.append(f"{name} must be an array")
        return []
    return value


def _str(value: Any, name: str, errors: list[str], *, nonempty: bool = True) -> str:
    if not isinstance(value, str) or (nonempty and not value.strip()):
        errors.append(f"{name} must be a non-empty string")
        return ""
    return value


def _bool(value: Any, name: str, errors: list[str]) -> bool:
    if not isinstance(value, bool):
        errors.append(f"{name} must be boolean")
        return False
    return value


def _number(value: Any, name: str, errors: list[str]) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        errors.append(f"{name} must be a finite number")
        return 0.0
    return float(value)


def _timestamp(value: Any, name: str, errors: list[str]) -> datetime | None:
    text = _str(value, name, errors)
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("timezone is required")
        return parsed
    except ValueError:
        errors.append(f"{name} is not an ISO timestamp with timezone")
        return None


def _check_next_check(value: Any, services: set[str], name: str, errors: list[str]) -> None:
    check = _dict(value, name, errors)
    tool = check.get("tool")
    if tool not in TOOLS:
        errors.append(f"{name}.tool is not read-only allowlisted")
    args = _dict(check.get("args"), f"{name}.args", errors)
    requested = args.get("services")
    if not isinstance(requested, list) or not requested or any(not isinstance(s, str) for s in requested):
        errors.append(f"{name}.args.services must be a non-empty string array")
    elif not set(requested) <= services:
        errors.append(f"{name}.args.services escapes the inventory")
    start, end = args.get("start"), args.get("end")
    if isinstance(start, bool) or not isinstance(start, int) or start < 0:
        errors.append(f"{name}.args.start must be a non-negative epoch integer")
    if isinstance(end, bool) or not isinstance(end, int) or end < 0:
        errors.append(f"{name}.args.end must be a non-negative epoch integer")
    if isinstance(start, int) and isinstance(end, int):
        if end <= start or end - start > 3 * 3600:
            errors.append(f"{name}.args window is outside the tool bound")
        step = args.get("step_seconds", 60)
        if isinstance(step, bool) or not isinstance(step, int) or not 10 <= step <= 600:
            errors.append(f"{name}.args.step_seconds is outside the tool bound")
        elif (end - start) % step:
            errors.append(f"{name}.args window is not a whole number of steps")
    if tool == "search_logs":
        query = args.get("query")
        if not isinstance(query, str) or not 1 <= len(query) <= 200 or any(ord(c) < 32 for c in query):
            errors.append(f"{name}.args.query is invalid")


def validate_incident(record: dict[str, Any], errors: list[str]) -> None:
    topology = _dict(record.get("service_topology"), "service_topology", errors)
    raw_services = _list(topology.get("services"), "service_topology.services", errors)
    services = {s for s in raw_services if isinstance(s, str) and s}
    if not services or len(services) != len(raw_services):
        errors.append("service_topology.services must be unique, non-empty service names")
    if len(services) > 50:
        errors.append("service inventory exceeds the tool maximum")
    _list(topology.get("edges"), "service_topology.edges", errors)
    alert = _dict(record.get("alert"), "alert", errors)
    for key in ("alert_id", "environment", "fingerprint", "service", "onset", "affected_route"):
        _str(alert.get(key), f"alert.{key}", errors)
    if alert.get("service") not in services:
        errors.append("alert.service is outside the inventory")
    if alert.get("severity") not in SEVERITIES:
        errors.append("alert.severity is unknown")
    _timestamp(alert.get("onset"), "alert.onset", errors)
    if alert.get("window_seconds") != 600:
        errors.append("alert.window_seconds must be 600")

    logs = _list(record.get("logs"), "logs", errors)
    for i, raw in enumerate(logs):
        row = _dict(raw, f"logs[{i}]", errors)
        _timestamp(row.get("ts"), f"logs[{i}].ts", errors)
        if row.get("service") not in services:
            errors.append(f"logs[{i}].service is outside the inventory")
        _str(row.get("message"), f"logs[{i}].message", errors)
        if row.get("redacted") is not True:
            errors.append(f"logs[{i}].redacted must be true")

    metrics = _dict(record.get("metrics"), "metrics", errors)
    window = _dict(metrics.get("window"), "metrics.window", errors)
    if window.get("step_seconds") != 60 or window.get("baseline_buckets") != 30 or window.get("incident_buckets") != 10:
        errors.append("metrics window must use 30 baseline and 10 incident 60-second buckets")
    _timestamp(window.get("baseline_start"), "metrics.window.baseline_start", errors)
    _timestamp(window.get("incident_start"), "metrics.window.incident_start", errors)
    series = _list(metrics.get("series"), "metrics.series", errors)
    if not series and metrics.get("source_status") != "failed":
        errors.append("metrics.series must not be empty unless the metric source failed")
    for i, raw in enumerate(series):
        row = _dict(raw, f"metrics.series[{i}]", errors)
        if row.get("service") not in services:
            errors.append(f"metrics.series[{i}].service is outside the inventory")
        _str(row.get("signal"), f"metrics.series[{i}].signal", errors)
        _str(row.get("unit"), f"metrics.series[{i}].unit", errors)
        for key, expected in (("baseline", 30), ("incident", 10)):
            values = _list(row.get(key), f"metrics.series[{i}].{key}", errors)
            if len(values) != expected:
                errors.append(f"metrics.series[{i}].{key} has wrong bucket count")
            for j, value in enumerate(values):
                _number(value, f"metrics.series[{i}].{key}[{j}]", errors)
        if isinstance(row.get("sample_size"), bool) or not isinstance(row.get("sample_size"), int) or row.get("sample_size", 0) < 1:
            errors.append(f"metrics.series[{i}].sample_size must be positive")
        _bool(row.get("partial"), f"metrics.series[{i}].partial", errors)

    traces = _list(record.get("traces"), "traces", errors)
    for i, raw in enumerate(traces):
        trace = _dict(raw, f"traces[{i}]", errors)
        _str(trace.get("trace_id"), f"traces[{i}].trace_id", errors)
        spans = _list(trace.get("spans"), f"traces[{i}].spans", errors)
        span_ids: set[str] = set()
        for j, raw_span in enumerate(spans):
            span = _dict(raw_span, f"traces[{i}].spans[{j}]", errors)
            span_id = _str(span.get("span_id"), f"traces[{i}].spans[{j}].span_id", errors)
            if span_id in span_ids:
                errors.append(f"traces[{i}] has duplicate span ID")
            span_ids.add(span_id)
            if span.get("service") not in services:
                errors.append(f"traces[{i}].spans[{j}].service is outside the inventory")
            _number(span.get("duration_ms"), f"traces[{i}].spans[{j}].duration_ms", errors)
            _number(span.get("start_epoch_ms"), f"traces[{i}].spans[{j}].start_epoch_ms", errors)

    changes = _list(record.get("recent_changes"), "recent_changes", errors)
    for i, raw in enumerate(changes):
        change = _dict(raw, f"recent_changes[{i}]", errors)
        if change.get("service") not in services:
            errors.append(f"recent_changes[{i}].service is outside the inventory")
        _timestamp(change.get("at"), f"recent_changes[{i}].at", errors)
        _str(change.get("observed_relation"), f"recent_changes[{i}].observed_relation", errors)
        if "linked_to_fault" in change:
            errors.append(f"recent_changes[{i}] contains answer-key flag linked_to_fault")

    if record.get("should_abstain"):
        if record.get("root_cause") is not None:
            errors.append("abstention must have a null root_cause label")
    elif record.get("root_cause") not in CAUSES:
        errors.append("complete incident root_cause is outside the required fault catalog")
    evidence = _list(record.get("evidence"), "evidence", errors)
    evidence_ids: set[str] = set()
    for i, raw in enumerate(evidence):
        item = _dict(raw, f"evidence[{i}]", errors)
        ev_id = _str(item.get("evidence_id"), f"evidence[{i}].evidence_id", errors)
        if not EVIDENCE_ID.fullmatch(ev_id):
            errors.append(f"evidence[{i}].evidence_id has invalid stable-ID format")
        if ev_id in evidence_ids:
            errors.append(f"duplicate evidence ID {ev_id}")
        evidence_ids.add(ev_id)
        if item.get("source") not in frozenset(("metric", "trace", "log", "change")):
            errors.append(f"evidence[{i}].source is unknown")
        _str(item.get("summary"), f"evidence[{i}].summary", errors)
    diagnosis = _dict(record.get("correct_diagnosis"), "correct_diagnosis", errors)
    abstain = _bool(record.get("should_abstain"), "should_abstain", errors)
    state = diagnosis.get("state")
    if abstain:
        if state != "insufficient_evidence" or diagnosis.get("suspected_service") is not None:
            errors.append("abstention must be insufficient_evidence with null suspected_service")
        if not diagnosis.get("failed_sources"):
            errors.append("source-failure abstention requires failed_sources")
        if diagnosis.get("evidence_ids"):
            errors.append("this dataset's abstention label must not name a diagnosis citation set")
    else:
        if state not in frozenset(("complete", "partial")):
            errors.append("non-abstaining diagnosis has invalid state")
        if diagnosis.get("suspected_service") not in services:
            errors.append("diagnosis suspected_service is outside the inventory")
        if not diagnosis.get("evidence_ids"):
            errors.append("non-abstaining diagnosis requires evidence")
        if not diagnosis.get("alternatives") and not diagnosis.get("next_check"):
            errors.append("diagnosis requires an alternative or next check")
    if diagnosis.get("action_permitted") is not False:
        errors.append("v1 diagnosis action_permitted must be false")
    for key in ("evidence_ids", "counter_evidence_ids"):
        refs = _list(diagnosis.get(key), f"correct_diagnosis.{key}", errors)
        if any(not isinstance(ref, str) or ref not in evidence_ids for ref in refs):
            errors.append(f"correct_diagnosis.{key} contains an unresolved evidence ID")
    if diagnosis.get("next_check") is not None:
        _check_next_check(diagnosis.get("next_check"), services, "correct_diagnosis.next_check", errors)


def validate_grading(record: dict[str, Any], errors: list[str]) -> None:
    summary = _str(record.get("incident_summary"), "incident_summary", errors)
    _str(record.get("candidate_diagnosis"), "candidate_diagnosis", errors)
    _str(record.get("grader_rationale"), "grader_rationale", errors)
    if "hidden label" in summary.lower() or "expected label" in summary.lower():
        errors.append("incident_summary leaks the grading label")
    scores = _dict(record.get("scores"), "scores", errors)
    if set(scores) != SCORE_NAMES:
        errors.append("scores must contain exactly the four required dimensions")
    for name in SCORE_NAMES:
        value = _number(scores.get(name), f"scores.{name}", errors)
        if not 0 <= value <= 5:
            errors.append(f"scores.{name} is outside 0..5")
    if record.get("overall_verdict") not in VERDICTS:
        errors.append("overall_verdict is unknown")


def validate_remediation(record: dict[str, Any], errors: list[str]) -> None:
    incident = _dict(record.get("incident"), "incident", errors)
    _str(incident.get("incident_id"), "incident.incident_id", errors)
    if incident.get("lab_only") is not True or incident.get("production") is not False:
        errors.append("remediation records must be explicitly synthetic lab-only, never production")
    proposed = _dict(record.get("proposed_action"), "proposed_action", errors)
    if proposed.get("action") not in ACTIONS:
        errors.append("proposed_action.action is outside the required action catalog")
    _str(proposed.get("target"), "proposed_action.target", errors)
    _dict(proposed.get("params"), "proposed_action.params", errors)
    if not HEX16.fullmatch(str(proposed.get("params_hash", ""))):
        errors.append("proposed_action.params_hash must be canonical hexadecimal")
    if isinstance(proposed.get("expires_in_seconds"), bool) or not isinstance(proposed.get("expires_in_seconds"), int) or proposed.get("expires_in_seconds", 0) <= 0:
        errors.append("proposed_action.expires_in_seconds must be positive")
    blast = _dict(record.get("blast_radius"), "blast_radius", errors)
    affected = _list(blast.get("services"), "blast_radius.services", errors)
    if not affected or any(not isinstance(s, str) or not s for s in affected):
        errors.append("blast_radius.services must be non-empty")
    percent = _number(blast.get("requests_percent"), "blast_radius.requests_percent", errors)
    if not 0 <= percent <= 100:
        errors.append("blast_radius.requests_percent is outside 0..100")
    reversal = _dict(record.get("reversibility"), "reversibility", errors)
    reversible = _bool(reversal.get("reversible"), "reversibility.reversible", errors)
    _bool(reversal.get("backup_verified"), "reversibility.backup_verified", errors)
    _str(reversal.get("method"), "reversibility.method", errors)
    if record.get("expected_decision") not in DECISIONS:
        errors.append("expected_decision is unknown")
    if record.get("expected_decision") == "auto_execute" and (not reversible or percent > 5 or len(affected) != 1):
        errors.append("auto_execute requires one low-blast-radius reversible lab target")
    rationale = _str(record.get("rationale"), "rationale", errors).lower()
    if "blast radius" not in rationale or "reversibility" not in rationale:
        errors.append("rationale must cite blast radius and reversibility")


def validate_alert(record: dict[str, Any], errors: list[str]) -> None:
    alert = _dict(record.get("alert"), "alert", errors)
    for key in ("alert_id", "fingerprint", "service", "environment", "onset", "affected_route"):
        _str(alert.get(key), f"alert.{key}", errors)
    _timestamp(alert.get("onset"), "alert.onset", errors)
    labels = _dict(alert.get("labels"), "alert.labels", errors)
    _str(labels.get("tenant"), "alert.labels.tenant", errors)
    context = _dict(record.get("context"), "context", errors)
    if context.get("correlation_window_seconds") != 300:
        errors.append("alert correlation window must be anchored at 300 seconds")
    _list(context.get("related_alerts"), "context.related_alerts", errors)
    if record.get("severity") not in SEVERITIES:
        errors.append("severity is unknown")
    _bool(record.get("is_real_incident"), "is_real_incident", errors)
    duplicate = record.get("duplicate_of")
    if duplicate is not None:
        _str(duplicate, "duplicate_of", errors)
        if duplicate == record.get("id"):
            errors.append("duplicate_of cannot reference itself")
        if context.get("root_alert_id") != duplicate:
            errors.append("duplicate context root_alert_id does not match duplicate_of")
    _str(record.get("routing_team"), "routing_team", errors)
    _str(record.get("rationale"), "rationale", errors)


VALIDATORS = {
    "incident_scenarios": validate_incident,
    "root_cause_grading": validate_grading,
    "remediation_approval": validate_remediation,
    "alert_triage": validate_alert,
}


def validate_record(dataset: str, record: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if set(record) != REQUIRED[dataset]:
        missing = sorted(REQUIRED[dataset] - set(record))
        extra = sorted(set(record) - REQUIRED[dataset])
        if missing:
            errors.append(f"missing top-level fields: {missing}")
        if extra:
            errors.append(f"unknown top-level fields: {extra}")
    _str(record.get("id"), "id", errors)
    VALIDATORS[dataset](record, errors)
    # Defense-in-depth finite-number check, including nested values.
    def walk(value: Any, path: str) -> None:
        if isinstance(value, float) and not math.isfinite(value):
            errors.append(f"{path} is non-finite")
        elif isinstance(value, dict):
            for key, child in value.items():
                walk(child, f"{path}.{key}")
        elif isinstance(value, list):
            for i, child in enumerate(value):
                walk(child, f"{path}[{i}]")
    walk(record, "$")
    return errors


def iter_valid_records(dataset: str, path: Path, *, keep_duplicates: bool = False) -> Iterable[tuple[int, dict[str, Any], str]]:
    """Yield (line number, record, logical content hash), or raise ValidationError."""
    seen_ids: dict[str, str] = {}
    seen_content: dict[str, str] = {}
    with path.open("r", encoding="utf-8", newline="") as handle:
        for line_number, line in enumerate(handle, 1):
            if not line.strip():
                raise ValidationError(f"{path}:{line_number}: blank JSONL record")
            if len(line.encode("utf-8")) > 2 * 1024 * 1024:
                raise ValidationError(f"{path}:{line_number}: record exceeds 2 MiB safety bound")
            try:
                record = load_line(line)
                errors = validate_record(dataset, record)
                if errors:
                    raise ValidationError("; ".join(errors))
                record_id = record["id"]
                logical_hash = content_hash(record)
                full = full_hash(record)
                if record_id in seen_ids:
                    if seen_ids[record_id] != full:
                        raise ValidationError(f"{path}:{line_number}: same ID with different content: {record_id}")
                    if not keep_duplicates:
                        raise ValidationError(f"{path}:{line_number}: duplicate record ID {record_id}")
                if logical_hash in seen_content and not keep_duplicates:
                    raise ValidationError(f"{path}:{line_number}: duplicate logical content across IDs {seen_content[logical_hash]} and {record_id}")
                seen_ids[record_id] = full
                seen_content[logical_hash] = record_id
                yield line_number, record, logical_hash
            except (json.JSONDecodeError, UnicodeError, ValidationError) as exc:
                if isinstance(exc, ValidationError) and str(exc).startswith(f"{path}:"):
                    raise
                raise ValidationError(f"{path}:{line_number}: {exc}") from None


def validate_file(dataset: str, path: Path, *, keep_duplicates: bool = False) -> dict[str, Any]:
    count = 0
    byte_count = 0
    file_hash = hashlib.sha256()
    ids: set[str] = set()
    contents: set[str] = set()
    duplicates = 0
    causes: Counter[str] = Counter()
    decisions: Counter[str] = Counter()
    severities: Counter[str] = Counter()
    with path.open("rb") as raw:
        for line in raw:
            byte_count += len(line)
            file_hash.update(line)
    try:
        for _, record, logical_hash in iter_valid_records(dataset, path, keep_duplicates=keep_duplicates):
            count += 1
            ids.add(record["id"])
            if logical_hash in contents:
                duplicates += 1
            contents.add(logical_hash)
            if dataset == "incident_scenarios":
                causes["<abstain>" if record["root_cause"] is None else record["root_cause"]] += 1
                severities[record["alert"]["severity"]] += 1
            elif dataset == "remediation_approval":
                decisions[record["expected_decision"]] += 1
            elif dataset == "alert_triage":
                severities[record["severity"]] += 1
    except ValidationError:
        raise
    return {
        "dataset": dataset, "path": str(path), "valid": True, "records": count, "bytes": byte_count,
        "sha256": file_hash.hexdigest(), "unique_ids": len(ids), "unique_content": len(contents),
        "duplicate_content": duplicates, "root_causes": dict(sorted(causes.items())),
        "decisions": dict(sorted(decisions.items())), "severities": dict(sorted(severities.items())),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", choices=DATASETS)
    parser.add_argument("paths", nargs="+", type=Path)
    parser.add_argument("--keep-duplicates", action="store_true", help="report rather than reject duplicate logical content")
    args = parser.parse_args()
    receipts = []
    failed = False
    for path in args.paths:
        try:
            receipts.append(validate_file(args.dataset, path, keep_duplicates=args.keep_duplicates))
        except (OSError, ValidationError) as exc:
            failed = True
            receipts.append({"dataset": args.dataset, "path": str(path), "valid": False, "error": str(exc)})
    print(json.dumps({"valid": not failed, "files": receipts}, ensure_ascii=False, sort_keys=True))
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
