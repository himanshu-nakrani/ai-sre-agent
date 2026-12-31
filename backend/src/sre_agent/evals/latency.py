"""Measure alert-accepted to first saved report through the real HTTP API."""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import NAMESPACE_DNS, UUID, uuid4, uuid5

import httpx

from sre_agent.domain.alert import Alert
from sre_agent.evals.stats import p95


@dataclass(frozen=True, slots=True)
class CaseAlert:
    case_id: str
    alert: Alert
    environment: str | None = None


@dataclass(frozen=True, slots=True)
class LatencyResult:
    case_id: str
    incident_id: UUID | None
    wall_ms: int
    report_saved: bool
    state: str
    attempted: bool
    accepted: bool
    error: str | None = None


@dataclass(frozen=True, slots=True)
class LatencyReport:
    run_id: str
    concurrency: int
    results: tuple[LatencyResult, ...]

    @property
    def submitted(self) -> int:
        """Actual intake POST attempts; cases that timed out before POST are excluded."""
        return sum(result.attempted for result in self.results)

    @property
    def accepted(self) -> int:
        return sum(result.accepted for result in self.results)

    @property
    def succeeded(self) -> int:
        return sum(result.report_saved for result in self.results)

    @property
    def failed(self) -> int:
        return self.submitted - self.succeeded

    @property
    def not_attempted(self) -> int:
        return sum(not result.attempted for result in self.results)

    @property
    def intake_failed(self) -> int:
        return sum(result.attempted and not result.accepted for result in self.results)

    @property
    def p95_ms(self) -> float | None:
        """Successful accepted-to-report durations only; failures force gate failure separately."""
        saved = [result.wall_ms for result in self.results if result.report_saved]
        return p95(saved) if saved else None

    @property
    def gate_status(self) -> Literal["pass", "fail", "not_evaluated"]:
        if self.concurrency != 5:
            return "not_evaluated"
        if self.failed or self.not_attempted or self.p95_ms is None:
            return "fail"
        return "pass" if self.p95_ms < 90_000 else "fail"

    def render(self) -> str:
        latency = "n/a" if self.p95_ms is None else f"{self.p95_ms / 1000:.3f} s"
        return (
            "| Submitted POSTs | Accepted | Reports saved | Failed | Not attempted | Concurrency | "
            "p95 accepted-to-report | 5-way gate |\n"
            "|---|---|---|---|---|---|---|---|\n"
            f"| {self.submitted} | {self.accepted} | {self.succeeded} | {self.failed} | "
            f"{self.not_attempted} | {self.concurrency} | {latency} | {self.gate_status} |\n\n"
            "p95 covers successful accepted-to-report durations only. Intake failures are counted "
            "separately; any failed or unattempted case forces gate failure. Benchmark diagnosis time "
            "is not real-world MTTR."
        )


@dataclass(slots=True)
class _Attempt:
    case_id: str
    incident_id: UUID | None = None
    attempted: bool = False
    accepted: bool = False
    post_started: float = 0.0
    accepted_at: float = 0.0


async def measure_latency(
    client: httpx.AsyncClient,
    *,
    environment: str,
    alerts: Sequence[CaseAlert],
    api_key: str,
    concurrency: int = 5,
    timeout_seconds: float = 90.0,
    poll_seconds: float = 0.1,
    run_id: str | None = None,
) -> LatencyReport:
    """Submit alerts concurrently and time each accepted alert until its first report is visible."""
    if not alerts:
        raise ValueError("latency measurement needs at least one alert")
    if not 1 <= concurrency <= 20:
        raise ValueError("concurrency must be between 1 and 20")
    if timeout_seconds <= 0 or poll_seconds <= 0:
        raise ValueError("timeout and poll intervals must be positive")
    identifier = run_id or uuid4().hex[:12]
    semaphore = asyncio.Semaphore(concurrency)
    headers = {"Authorization": f"Bearer {api_key}"}

    async def measure(case: CaseAlert) -> LatencyResult:
        attempt = _Attempt(case.case_id)
        try:
            async with asyncio.timeout(timeout_seconds), semaphore:
                return await _one(client, environment, case, identifier, headers, poll_seconds, attempt)
        except TimeoutError:
            began = attempt.accepted_at or attempt.post_started
            return LatencyResult(
                case_id=case.case_id,
                incident_id=attempt.incident_id,
                wall_ms=_elapsed(began) if began else 0,
                report_saved=False,
                state="timeout",
                attempted=attempt.attempted,
                accepted=attempt.accepted,
                error="timeout",
            )

    results = await asyncio.gather(*(measure(case) for case in alerts))
    return LatencyReport(identifier, concurrency, tuple(results))


async def _one(
    client: httpx.AsyncClient,
    environment: str,
    case: CaseAlert,
    run_id: str,
    headers: Mapping[str, str],
    poll_seconds: float,
    attempt: _Attempt,
) -> LatencyResult:
    alert = case.alert
    idempotency_key = str(uuid5(NAMESPACE_DNS, f"{run_id}/{case.case_id}"))
    attempt.attempted = True
    attempt.post_started = time.monotonic()
    response = await client.post(
        "/v1/incidents",
        headers={**headers, "Idempotency-Key": idempotency_key},
        json=_body(case.environment or environment, case.case_id, run_id, alert),
    )
    if response.status_code != 202:
        return _result(attempt, attempt.post_started, False, "intake_error", f"intake_{response.status_code}")
    attempt.incident_id = UUID(response.json()["incident_id"])
    attempt.accepted = True
    attempt.accepted_at = time.monotonic()
    path = f"/v1/incidents/{attempt.incident_id}"
    while True:
        response = await client.get(path, headers=headers)
        if response.status_code != 200:
            if response.status_code not in (429, 500, 502, 503, 504):
                return _result(
                    attempt, attempt.accepted_at, False, "read_error", f"read_{response.status_code}"
                )
        else:
            body: dict[str, Any] = response.json()
            if body["report"] is not None:
                return _result(attempt, attempt.accepted_at, True, body["state"])
            if body["state"] in ("failed", "cancelled"):
                return _result(
                    attempt, attempt.accepted_at, False, body["state"], f"no_report_{body['state']}"
                )
        await asyncio.sleep(poll_seconds)


def _result(
    attempt: _Attempt, began: float, report_saved: bool, state: str, error: str | None = None
) -> LatencyResult:
    return LatencyResult(
        case_id=attempt.case_id,
        incident_id=attempt.incident_id,
        wall_ms=_elapsed(began),
        report_saved=report_saved,
        state=state,
        attempted=attempt.attempted,
        accepted=attempt.accepted,
        error=error,
    )


def _body(environment: str, case_id: str, run_id: str, alert: Alert) -> dict[str, Any]:
    fingerprint = f"latency-{run_id}-{case_id}"
    if len(fingerprint) > 200:
        fingerprint = f"latency-{hashlib.sha256(fingerprint.encode()).hexdigest()}"
    return {
        "environment": environment,
        "fingerprint": fingerprint,
        "service": alert.service,
        "onset": datetime.fromtimestamp(alert.onset, UTC).isoformat(),
        "window_seconds": alert.window_seconds,
        "severity": alert.severity,
        "affected_route": alert.affected_route,
    }


def _elapsed(began: float) -> int:
    return max(0, round((time.monotonic() - began) * 1000))
