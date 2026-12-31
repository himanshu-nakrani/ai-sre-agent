"""SPEC §7.3, SRE-06 AC1: reading the queue and an incident, inside one tenant only."""

from uuid import uuid4

import pytest

from sre_agent.db import investigations as worker
from sre_agent.db.investigations import StoredLedger
from sre_agent.db.tenants import add_environment
from sre_agent.domain.inventory import Inventory
from sre_agent.domain.steps import Outcome, Step
from tests.api.conftest import Api
from tests.claims import SPEC, metric


async def test_the_queue_is_severity_first_then_oldest(api: Api) -> None:
    for fingerprint, severity in [("a", "low"), ("b", "critical"), ("c", "high"), ("d", "critical")]:
        await api.alert(fingerprint=fingerprint, severity=severity)
        api.clock.advance(minutes=1)
    body = (await api.call("GET", "/v1/incidents")).json()
    assert [i["fingerprint"] for i in body["incidents"]] == ["b", "d", "c", "a"]
    assert body["total"] == 4


async def test_the_queue_can_be_filtered_and_paged(api: Api) -> None:
    for environment in ("lab-shop-1", "lab-shop-2"):
        for fingerprint in ("a", "b", "c"):
            await api.alert(environment=environment, fingerprint=fingerprint)
            api.clock.advance(seconds=1)
    cancelled = (await api.call("GET", "/v1/incidents?limit=1")).json()["incidents"][0]["incident_id"]
    await api.call("POST", f"/v1/incidents/{cancelled}/cancel")

    async def fingerprints(query: str) -> tuple[list[str], int]:
        body = (await api.call("GET", f"/v1/incidents?{query}")).json()
        return [i["fingerprint"] for i in body["incidents"]], body["total"]

    assert await fingerprints("environment=lab-shop-1") == (["a", "b", "c"], 3)
    assert await fingerprints("state=cancelled") == (["a"], 1)
    assert await fingerprints("state=queued&state=cancelled&environment=lab-shop-2") == (["a", "b", "c"], 3)
    assert await fingerprints("environment=lab-shop-1&limit=2&offset=1") == (["b", "c"], 3)
    assert (await api.call("GET", "/v1/incidents?state=done")).status_code == 422
    assert (await api.call("GET", "/v1/incidents?limit=1000")).status_code == 422


async def test_an_incident_reads_as_the_spec_describes(api: Api) -> None:
    created = (await api.alert()).json()["incident_id"]
    body = (await api.call("GET", f"/v1/incidents/{created}")).json()
    assert body["incident_id"] == created
    expected = {
        "state": "queued",
        "environment": "lab-shop-1",
        "affected_route": "POST /checkout",
        "first_abnormal_at": None,
        "alert_count": 1,
        "recent_changes": [],
        "report": None,
        "observations": [],
        "tool_calls": [],
    }
    assert {name: body[name] for name in expected} == expected
    assert body["onset_at"] == "2026-12-29T03:00:00Z", "times are UTC wherever the server runs"
    assert body["telemetry_adapter"] == "none"


async def test_another_tenants_incident_does_not_exist(api: Api) -> None:
    created = (await api.alert()).json()["incident_id"]
    rival = api.rival.keys["commander"]
    assert (await api.call("GET", "/v1/incidents", key=rival)).json()["total"] == 0
    for method, path in api.routes:
        if "{incident_id}" not in path:
            continue
        real = path.replace("{incident_id}", created).replace("{evidence_id}", "ev_0001")
        fake = path.replace("{incident_id}", str(uuid4())).replace("{evidence_id}", "ev_0001")
        body = {"report_revision": 1, "outcome": "accepted"} if path.endswith("reviews") else None
        answers = [await api.call(method, p, key=rival, json=body) for p in (real, fake)]
        assert [a.status_code for a in answers] == [404, 404], (method, path)
        assert answers[0].json()["error"] == answers[1].json()["error"], "existence does not leak"


async def test_events_are_read_from_where_the_reader_left_off(api: Api) -> None:
    created = (await api.alert()).json()["incident_id"]
    await api.alert()
    path = f"/v1/incidents/{created}/events"
    everything = (await api.call("GET", path)).json()["events"]
    assert [e["sequence"] for e in everything] == [1, 2, 3]
    assert everything[2]["type"] == "alert.correlated"
    assert everything[2]["payload"] == {"alert_count": 2, "severity": "high"}
    assert {e["schema_revision"] for e in everything} == {1}
    later = (await api.call("GET", f"{path}?after_sequence=2")).json()["events"]
    assert later == everything[2:]


async def test_environments_list_their_services(api: Api) -> None:
    body = (await api.call("GET", "/v1/environments")).json()
    assert [e["name"] for e in body["environments"]] == ["lab-shop-1", "lab-shop-2"]
    assert body["environments"][0]["services"] == ["checkoutservice", "frontend", "paymentservice"]
    aliases = {
        "checkoutservice": ["checkout"],
        "frontend": [],
        "paymentservice": ["payment"],
    }
    assert body["environments"][0]["aliases"] == aliases
    assert body["environments"][1]["aliases"] == aliases


async def test_a_waiting_investigation_can_be_cancelled_and_started_again(api: Api) -> None:
    created = (await api.alert()).json()["incident_id"]
    busy = await api.call("POST", f"/v1/incidents/{created}/investigations")
    assert (busy.status_code, busy.json()["error"]["code"]) == (409, "investigation_active")

    cancelled = await api.call("POST", f"/v1/incidents/{created}/cancel")
    assert (cancelled.status_code, cancelled.json()["state"]) == (202, "cancelled")
    again = await api.call("POST", f"/v1/incidents/{created}/cancel")
    assert (again.status_code, again.json()["error"]["code"]) == (409, "nothing_to_cancel")

    restarted = await api.call("POST", f"/v1/incidents/{created}/investigations")
    assert (restarted.status_code, restarted.json()["state"]) == (202, "queued")
    events = (await api.call("GET", f"/v1/incidents/{created}/events")).json()["events"]
    assert [e["type"] for e in events] == [
        "incident.created",
        "investigation.queued",
        "investigation.cancelled",
        "investigation.queued",
    ]


@pytest.mark.parametrize("path", ["cancel", "investigations"])
async def test_repeating_a_mutation_with_its_key_returns_the_first_answer(api: Api, path: str) -> None:
    created = (await api.alert()).json()["incident_id"]
    if path == "investigations":
        await api.call("POST", f"/v1/incidents/{created}/cancel")
    headers = {"Idempotency-Key": str(uuid4())}
    url = f"/v1/incidents/{created}/{path}"
    first, second = [await api.call("POST", url, headers=headers) for _ in range(2)]
    assert (first.status_code, second.status_code) == (202, 202)
    assert first.json() == second.json()


async def test_an_environment_without_services_has_empty_aliases(api: Api) -> None:
    async with api.pool.connection() as conn:
        await add_environment(
            conn, api.acme.id, "empty", adapter="none", config={}, inventory=Inventory(services=())
        )

    body = (await api.call("GET", "/v1/environments")).json()
    empty = next(environment for environment in body["environments"] if environment["name"] == "empty")
    assert empty["services"] == []
    assert empty["aliases"] == {}


async def test_report_less_incident_keeps_earlier_job_evidence(api: Api) -> None:
    created = (await api.alert()).json()["incident_id"]
    first = await worker.begin(api.pool, "w1", 30)
    assert first is not None
    await StoredLedger(api.pool, first, "w1").save(
        0,
        1,
        Outcome(
            step=Step(tool="metric_window", args={"services": ["checkoutservice"]}),
            status="ok",
            latency_ms=1,
            observations=metric("checkoutservice"),
            data_until=SPEC.end,
        ),
    )
    await worker.give_up(api.pool, first, "w1", error="test failure")

    restarted = await api.call("POST", f"/v1/incidents/{created}/investigations")
    assert restarted.status_code == 202
    second = await worker.begin(api.pool, "w2", 30)
    assert second is not None
    await StoredLedger(api.pool, second, "w2").save(
        0,
        1,
        Outcome(
            step=Step(tool="search_logs", args={"query": "checkout"}),
            status="error",
            latency_ms=1,
            error_code="source_unavailable",
            message="down",
        ),
    )

    body = (await api.call("GET", f"/v1/incidents/{created}")).json()
    assert body["report"] is None
    assert [o["evidence_id"] for o in body["observations"]] == [
        "ev_0001",
        "ev_0002",
        "ev_0003",
        "ev_0004",
    ]
    assert [call["seq"] for call in body["tool_calls"]] == [1, 2]
