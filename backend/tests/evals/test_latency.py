"""Deterministic edge cases for accepted-to-report latency accounting."""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID

import httpx

from sre_agent.domain.alert import Alert
from sre_agent.evals import latency
from sre_agent.evals.latency import CaseAlert, LatencyReport, LatencyResult, measure_latency

INCIDENT = UUID("12345678-1234-5678-1234-567812345678")
ALERT = Alert(fingerprint="f", service="web", onset=1_700_000_000, severity="high")


class Clock:
    now = 0.0


async def test_timing_starts_after_acceptance(monkeypatch: Any) -> None:
    clock = Clock()
    monkeypatch.setattr(latency.time, "monotonic", lambda: clock.now)

    class Client:
        async def post(self, *args: Any, **kwargs: Any) -> httpx.Response:
            clock.now += 0.040
            return httpx.Response(202, json={"incident_id": str(INCIDENT)})

        async def get(self, *args: Any, **kwargs: Any) -> httpx.Response:
            return httpx.Response(200, json={"report": {"state": "complete"}, "state": "succeeded"})

    report = await measure_latency(
        Client(),  # type: ignore[arg-type]
        environment="replay",
        alerts=[CaseAlert("case", ALERT)],
        api_key="secret",
        run_id="clock",
    )
    assert report.results[0].wall_ms == 0
    assert report.results[0].accepted


async def test_timeout_before_post_is_not_submitted() -> None:
    calls = 0

    class Client:
        async def post(self, *args: Any, **kwargs: Any) -> httpx.Response:
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.05)
            return httpx.Response(202, json={"incident_id": str(INCIDENT)})

        async def get(self, *args: Any, **kwargs: Any) -> httpx.Response:
            return httpx.Response(200, json={"report": None, "state": "running"})

    report = await measure_latency(
        Client(),  # type: ignore[arg-type]
        environment="replay",
        alerts=[CaseAlert("first", ALERT), CaseAlert("second", ALERT)],
        api_key="secret",
        concurrency=1,
        timeout_seconds=0.02,
        poll_seconds=0.001,
        run_id="timeout",
    )
    assert calls == 1
    assert report.submitted == 1
    assert report.not_attempted == 1
    assert report.accepted == 0
    assert report.p95_ms is None
    assert report.gate_status == "not_evaluated"


def result(case_id: str, wall_ms: int, saved: bool) -> LatencyResult:
    return LatencyResult(case_id, INCIDENT, wall_ms, saved, "succeeded", True, True)


def test_missing_reports_cannot_improve_the_gate() -> None:
    saved = [result(f"saved-{index}", 10_000, True) for index in range(9)]
    slow_failure = LatencyReport("slow", 5, (*saved, result("failure", 20_000, False)))
    fast_failure = LatencyReport("fast", 5, (*saved, result("failure", 1, False)))
    assert slow_failure.p95_ms == fast_failure.p95_ms == 10_000
    assert slow_failure.gate_status == fast_failure.gate_status == "fail"


async def test_case_environment_overrides_the_shared_environment() -> None:
    seen: list[str] = []

    class Client:
        async def post(self, *args: Any, **kwargs: Any) -> httpx.Response:
            seen.append(kwargs["json"]["environment"])
            return httpx.Response(202, json={"incident_id": str(INCIDENT)})

        async def get(self, *args: Any, **kwargs: Any) -> httpx.Response:
            return httpx.Response(200, json={"report": {"state": "complete"}, "state": "succeeded"})

    await measure_latency(
        Client(),  # type: ignore[arg-type]
        environment="shared",
        alerts=[CaseAlert("case", ALERT, environment="case-replay")],
        api_key="secret",
        run_id="environment",
    )
    assert seen == ["case-replay"]


def test_long_fingerprints_are_hashed_without_collisions() -> None:
    run_id = "r" * 190
    first = latency._body("replay", "paymentFailure", run_id, ALERT)["fingerprint"]
    second = latency._body("replay", "paymentUnreachable", run_id, ALERT)["fingerprint"]
    assert first != second
    assert len(first) <= 200
    assert len(second) <= 200
