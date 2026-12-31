"""Create and verify a canonical two-incident replay pair through the real HTTP API."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx

from sre_agent.domain.inventory import Inventory
from sre_agent.evals.latency import CaseAlert, LatencyResult, measure_latency
from sre_agent.telemetry.replay import ReplayCase, load_case


class DemoError(RuntimeError):
    """The recordings did not produce the canonical, verified comparison."""


@dataclass(frozen=True, slots=True)
class DemoPair:
    run_id: str
    failure_incident_id: UUID
    unreachable_incident_id: UUID
    failure_service: str
    unreachable_service: str

    def json(self) -> dict[str, str]:
        return {
            "run_id": self.run_id,
            "paymentFailure": str(self.failure_incident_id),
            "paymentUnreachable": str(self.unreachable_incident_id),
            "failure_service": self.failure_service,
            "unreachable_service": self.unreachable_service,
            "failure_mode": "application_error",
            "unreachable_mode": "connectivity",
        }


async def replay_pair(
    client: httpx.AsyncClient,
    *,
    failure_environment: str,
    failure_folder: Path,
    unreachable_environment: str,
    unreachable_folder: Path,
    api_key: str,
    run_id: str | None = None,
    timeout_seconds: float = 90.0,
) -> DemoPair:
    """Investigate two blind recordings and return IDs only after their reports verify the pair."""
    identifier = run_id or uuid4().hex[:12]
    failure_case, unreachable_case = load_case(failure_folder), load_case(unreachable_folder)
    failure, unreachable = await asyncio.gather(
        _investigate(
            client,
            failure_environment,
            failure_case,
            "paymentFailure",
            api_key,
            identifier,
            timeout_seconds,
        ),
        _investigate(
            client,
            unreachable_environment,
            unreachable_case,
            "paymentUnreachable",
            api_key,
            identifier,
            timeout_seconds,
        ),
    )
    _verify(failure[0], failure[1], failure[2], "application_error", "paymentFailure")
    _verify(unreachable[0], unreachable[1], unreachable[2], "connectivity", "paymentUnreachable")
    return DemoPair(
        run_id=identifier,
        failure_incident_id=_incident_id(failure[0], "paymentFailure"),
        unreachable_incident_id=_incident_id(unreachable[0], "paymentUnreachable"),
        failure_service=_service(failure[1], "paymentFailure"),
        unreachable_service=_service(unreachable[1], "paymentUnreachable"),
    )


async def _investigate(
    client: httpx.AsyncClient,
    environment: str,
    case: ReplayCase,
    case_id: str,
    api_key: str,
    run_id: str,
    timeout_seconds: float,
) -> tuple[LatencyResult, dict[str, Any], Inventory]:
    measured = await measure_latency(
        client,
        environment=environment,
        alerts=[CaseAlert(case_id, case.alert)],
        api_key=api_key,
        concurrency=1,
        timeout_seconds=timeout_seconds,
        run_id=run_id,
    )
    result = measured.results[0]
    if not result.report_saved or result.incident_id is None:
        raise DemoError(f"{case_id} did not save a report: {result.error or result.state}")
    response = await client.get(
        f"/v1/incidents/{result.incident_id}", headers={"Authorization": f"Bearer {api_key}"}
    )
    if response.status_code != 200:
        raise DemoError(f"{case_id} report could not be read: HTTP {response.status_code}")
    return result, response.json(), case.inventory


def _verify(
    result: LatencyResult, body: dict[str, Any], inventory: Inventory, mode: str, case_id: str
) -> None:
    if body["telemetry_adapter"] != "replay":
        raise DemoError(f"{case_id} is not using the replay adapter")
    report = body["report"]
    if report["failure_mode"] != mode:
        raise DemoError(f"{case_id} produced {report['failure_mode']!r}, expected {mode!r}")
    service = report["suspected_service"]
    if not isinstance(service, str) or not service or not _is_payment(inventory, service):
        raise DemoError(f"{case_id} did not identify the payment service/path")


def _is_payment(inventory: Inventory, service: str) -> bool:
    resolved = inventory.resolve(service)
    if resolved is None:
        return False
    found = next(item for item in inventory.services if item.name == resolved)
    return resolved.lower() in ("payment", "paymentservice") or "payment" in {
        alias.lower() for alias in found.aliases
    }


def _incident_id(result: LatencyResult, case_id: str) -> UUID:
    if result.incident_id is None:
        raise DemoError(f"{case_id} has no incident ID")
    return result.incident_id


def _service(body: dict[str, Any], case_id: str) -> str:
    service = body["report"]["suspected_service"]
    if not isinstance(service, str) or not service:
        raise DemoError(f"{case_id} has no suspected service")
    return service
