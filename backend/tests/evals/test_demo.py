"""Canonical demo verification contracts using replay files and MockTransport only."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest

from sre_agent.evals.demo import DemoError, replay_pair
from sre_agent.evals.latency import CaseAlert, LatencyReport, LatencyResult
from tests.shop import write_shop

FAILURE_ID = UUID("00000000-0000-0000-0000-000000000001")
UNREACHABLE_ID = UUID("00000000-0000-0000-0000-000000000002")


@pytest.fixture
def folders(tmp_path: Path) -> tuple[Path, Path]:
    return (
        write_shop(tmp_path / "failure", "payment_errors"),
        write_shop(tmp_path / "unreachable", "payment_unreachable"),
    )


def result(
    case_id: str,
    incident_id: UUID | None,
    *,
    saved: bool = True,
    state: str = "succeeded",
    error: str | None = None,
) -> LatencyResult:
    return LatencyResult(
        case_id=case_id,
        incident_id=incident_id,
        wall_ms=1,
        report_saved=saved,
        state=state,
        attempted=True,
        accepted=True,
        error=error,
    )


def valid_results() -> dict[str, LatencyResult]:
    return {
        "paymentFailure": result("paymentFailure", FAILURE_ID),
        "paymentUnreachable": result("paymentUnreachable", UNREACHABLE_ID),
    }


def install_results(
    monkeypatch: pytest.MonkeyPatch, results: dict[str, LatencyResult]
) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def fake_measure(
        client: httpx.AsyncClient,
        *,
        environment: str,
        alerts: list[CaseAlert],
        api_key: str,
        concurrency: int,
        timeout_seconds: float,
        run_id: str,
    ) -> LatencyReport:
        calls.append(
            {
                "environment": environment,
                "case_id": alerts[0].case_id,
                "api_key": api_key,
                "concurrency": concurrency,
                "timeout_seconds": timeout_seconds,
                "run_id": run_id,
            }
        )
        return LatencyReport(run_id=run_id, concurrency=concurrency, results=(results[alerts[0].case_id],))

    monkeypatch.setattr("sre_agent.evals.demo.measure_latency", fake_measure)
    return calls


def body(*, adapter: str = "replay", mode: str, service: Any = "payment") -> dict[str, Any]:
    return {
        "telemetry_adapter": adapter,
        "report": {"failure_mode": mode, "suspected_service": service},
    }


def mode_for(request: httpx.Request) -> str:
    return "application_error" if str(FAILURE_ID) in request.url.path else "connectivity"


async def call_pair(client: httpx.AsyncClient, folders: tuple[Path, Path]) -> Any:
    return await replay_pair(
        client,
        failure_environment="failure",
        failure_folder=folders[0],
        unreachable_environment="unreachable",
        unreachable_folder=folders[1],
        api_key="secret",
        run_id="demo-contract",
        timeout_seconds=1,
    )


async def test_canonical_pair_returns_verified_ids_services_and_modes(
    monkeypatch: pytest.MonkeyPatch, folders: tuple[Path, Path]
) -> None:
    calls = install_results(monkeypatch, valid_results())
    authorization: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        authorization.append(request.headers.get("Authorization"))
        return httpx.Response(200, json=body(mode=mode_for(request)))

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://api.test"
    ) as client:
        pair = await call_pair(client, folders)

    assert pair.json() == {
        "run_id": "demo-contract",
        "paymentFailure": str(FAILURE_ID),
        "paymentUnreachable": str(UNREACHABLE_ID),
        "failure_service": "payment",
        "unreachable_service": "payment",
        "failure_mode": "application_error",
        "unreachable_mode": "connectivity",
    }
    assert set(authorization) == {"Bearer secret"}
    assert {call["environment"] for call in calls} == {"failure", "unreachable"}
    assert {call["concurrency"] for call in calls} == {1}
    assert {call["timeout_seconds"] for call in calls} == {1}


async def test_a_non_replay_adapter_is_rejected(
    monkeypatch: pytest.MonkeyPatch, folders: tuple[Path, Path]
) -> None:
    install_results(monkeypatch, valid_results())

    def handler(request: httpx.Request) -> httpx.Response:
        adapter = "otel_demo" if str(FAILURE_ID) in request.url.path else "replay"
        return httpx.Response(200, json=body(adapter=adapter, mode=mode_for(request)))

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://api.test"
    ) as client:
        with pytest.raises(DemoError, match="paymentFailure is not using the replay adapter"):
            await call_pair(client, folders)


async def test_a_mode_that_does_not_match_the_column_is_rejected(
    monkeypatch: pytest.MonkeyPatch, folders: tuple[Path, Path]
) -> None:
    install_results(monkeypatch, valid_results())

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body(mode="connectivity"))

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://api.test"
    ) as client:
        with pytest.raises(DemoError, match="expected 'application_error'"):
            await call_pair(client, folders)


@pytest.mark.parametrize("service", [None, "", "checkout", "unknown"])
async def test_a_missing_or_non_payment_suspect_is_rejected(
    monkeypatch: pytest.MonkeyPatch, folders: tuple[Path, Path], service: Any
) -> None:
    install_results(monkeypatch, valid_results())

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body(mode=mode_for(request), service=service))

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://api.test"
    ) as client:
        with pytest.raises(DemoError, match="did not identify the payment service/path"):
            await call_pair(client, folders)


@pytest.mark.parametrize(
    ("saved", "incident_id", "state", "error"),
    [
        (False, FAILURE_ID, "failed", "boom"),
        (True, None, "succeeded", None),
    ],
)
async def test_a_column_without_a_saved_report_and_id_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    folders: tuple[Path, Path],
    saved: bool,
    incident_id: UUID | None,
    state: str,
    error: str | None,
) -> None:
    results = valid_results()
    results["paymentFailure"] = result("paymentFailure", incident_id, saved=saved, state=state, error=error)
    install_results(monkeypatch, results)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body(mode=mode_for(request)))

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://api.test"
    ) as client:
        with pytest.raises(DemoError, match="paymentFailure did not save a report"):
            await call_pair(client, folders)


async def test_an_incident_read_failure_is_not_accepted_as_a_verified_column(
    monkeypatch: pytest.MonkeyPatch, folders: tuple[Path, Path]
) -> None:
    install_results(monkeypatch, valid_results())

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": "missing"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://api.test"
    ) as client:
        with pytest.raises(DemoError, match="report could not be read: HTTP 404"):
            await call_pair(client, folders)


async def test_a_payment_alias_is_accepted_case_insensitively(
    monkeypatch: pytest.MonkeyPatch, folders: tuple[Path, Path]
) -> None:
    install_results(monkeypatch, valid_results())

    def handler(request: httpx.Request) -> httpx.Response:
        service = " PAYMENT " if str(FAILURE_ID) in request.url.path else "payment"
        return httpx.Response(200, json=body(mode=mode_for(request), service=service))

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://api.test"
    ) as client:
        pair = await call_pair(client, folders)

    assert pair.failure_service == " PAYMENT "
    assert pair.unreachable_service == "payment"
