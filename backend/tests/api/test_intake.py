"""SRE-01: which alerts become an incident, and which join one."""

import asyncio
from uuid import UUID, uuid4

import pytest

from sre_agent.db import incidents
from sre_agent.db.pool import Conn
from tests.api.conftest import START, Api, alert_body


async def _state(api: Api, incident_id: str) -> dict[str, object]:
    row = await api.one(
        "SELECT *, (SELECT count(*) FROM jobs_outbox j WHERE j.incident_id = i.id) AS jobs "
        "FROM incidents i WHERE id = %s",
        incident_id,
    )
    return dict(row)


async def test_an_alert_becomes_a_queued_incident_with_one_job(api: Api) -> None:
    answer = await api.alert(key=api.acme.keys["source"])
    assert answer.status_code == 202
    body = answer.json()
    assert (body["state"], body["correlated"], body["alert_count"]) == ("queued", False, 1)

    row = await _state(api, body["incident_id"])
    assert (row["service_hint"], row["severity"], row["jobs"]) == ("checkoutservice", "high", 1)
    events = (await api.call("GET", f"/v1/incidents/{body['incident_id']}/events")).json()["events"]
    assert [(e["sequence"], e["type"], e["actor"]) for e in events] == [
        (1, "incident.created", "acme-source"),
        (2, "investigation.queued", "acme-source"),
    ]
    assert {e["trace_id"] for e in events} == {answer.headers["x-correlation-id"]}


async def test_ac1_three_minutes_apart_is_one_incident(api: Api) -> None:
    first = (await api.alert()).json()
    api.clock.advance(minutes=3)
    second = (await api.alert(onset="2026-12-29T03:03:00Z")).json()
    assert second == {
        "incident_id": first["incident_id"],
        "state": "queued",
        "correlated": True,
        "alert_count": 2,
    }
    row = await _state(api, first["incident_id"])
    assert row["first_seen_at"] == START
    assert row["last_seen_at"] == api.clock.now
    assert row["jobs"] == 1, "no second investigation"
    assert str(row["onset_at"]) == "2026-12-29 03:00:00+00:00", "the first alert anchors the investigation"


async def test_ac2_another_environment_or_fingerprint_or_tenant_is_another_incident(api: Api) -> None:
    ids = {
        (await api.alert()).json()["incident_id"],
        (await api.alert(environment="lab-shop-2")).json()["incident_id"],
        (await api.alert(fingerprint="checkout-latency-high")).json()["incident_id"],
        (await api.alert(key=api.rival.keys["source"])).json()["incident_id"],
    }
    assert len(ids) == 4


async def test_ac3_the_window_is_anchored_at_the_first_alert(api: Api) -> None:
    first = (await api.alert()).json()["incident_id"]
    seen = []
    for _ in range(3):
        api.clock.advance(minutes=2)  # 2, 4 and 6 minutes after the first; a sliding window would merge all
        seen.append((await api.alert()).json()["incident_id"] == first)
    assert seen == [True, True, False]


@pytest.mark.parametrize(("seconds", "joined"), [(299.999, True), (300, False)])
async def test_the_window_closes_at_exactly_five_minutes(api: Api, seconds: float, joined: bool) -> None:
    api.clock.advance(seconds=17)  # not on a bucket boundary, so the window straddles two buckets
    first = (await api.alert()).json()["incident_id"]
    api.clock.advance(seconds=seconds)
    assert ((await api.alert()).json()["incident_id"] == first) is joined


async def test_ac4_a_repeated_delivery_changes_nothing(api: Api) -> None:
    key = str(uuid4())
    first = await api.alert(idempotency_key=key)
    api.clock.advance(minutes=1)
    again = await api.alert(idempotency_key=key)
    assert (again.status_code, again.json()) == (202, first.json())
    api.clock.advance(minutes=30)  # even long after the correlation window
    assert (await api.alert(idempotency_key=key)).json() == first.json()
    assert (await _state(api, first.json()["incident_id"]))["alert_count"] == 1


async def test_a_reused_key_with_another_body_is_a_conflict(api: Api) -> None:
    key = str(uuid4())
    await api.alert(idempotency_key=key)
    clash = await api.alert(idempotency_key=key, severity="low")
    assert (clash.status_code, clash.json()["error"]["code"]) == (409, "idempotency_key_reused")
    # The same key means nothing in another tenant.
    assert (await api.alert(idempotency_key=key, severity="low", key=api.rival.keys["source"])).is_success


async def test_a_refused_alert_does_not_use_up_its_key(api: Api) -> None:
    key = str(uuid4())
    assert (await api.alert(idempotency_key=key, service="mailservice")).status_code == 422
    assert (await api.alert(idempotency_key=key)).status_code == 202


async def test_the_same_delivery_twice_at_once_is_one_incident(api: Api) -> None:
    key = str(uuid4())
    answers = await asyncio.gather(*(api.alert(idempotency_key=key) for _ in range(6)))
    assert {a.status_code for a in answers} == {202}
    assert len({str(a.json()) for a in answers}) == 1
    assert (await _state(api, answers[0].json()["incident_id"]))["alert_count"] == 1


async def test_different_alerts_at_once_are_one_incident_and_all_counted(api: Api) -> None:
    answers = [a.json() for a in await asyncio.gather(*(api.alert() for _ in range(8)))]
    assert len({a["incident_id"] for a in answers}) == 1
    assert sorted(a["alert_count"] for a in answers) == list(range(1, 9))
    assert sum(not a["correlated"] for a in answers) == 1
    assert (await _state(api, answers[0]["incident_id"]))["jobs"] == 1


async def test_a_worse_alert_raises_the_severity_and_a_milder_one_does_not_lower_it(api: Api) -> None:
    incident = (await api.alert(severity="medium")).json()["incident_id"]
    await api.alert(severity="critical")
    await api.alert(severity="low")
    assert (await _state(api, incident))["severity"] == "critical"
    job = await api.one("SELECT severity_rank FROM jobs_outbox WHERE incident_id = %s", incident)
    assert job["severity_rank"] == 0, "a waiting job moves up with its incident"


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"environment": "prod"}, "unknown_environment"),
        ({"service": "mailservice"}, "service_not_in_inventory"),
        ({"onset": "2026-12-29T04:00:00Z"}, "onset_in_the_future"),
    ],
)
async def test_an_alert_about_something_unknown_is_422(api: Api, change: dict[str, str], code: str) -> None:
    answer = await api.alert(**change)
    assert (answer.status_code, answer.json()["error"]["code"]) == (422, code)
    assert (await api.one("SELECT count(*) AS n FROM incidents"))["n"] == 0


@pytest.mark.parametrize(
    "change",
    [
        {"onset": "2026-12-29T03:00:00"},  # no time zone
        {"window_seconds": 60},
        {"window_seconds": 7200},
        {"fingerprint": ""},
        {"fingerprint": "x" * 201},
        {"fingerprint": "a\x00b"},
        {"affected_route": "x" * 201},
        {"environment": ...},
    ],
)
async def test_an_alert_with_a_wrong_field_is_422(api: Api, change: dict[str, object]) -> None:
    answer = await api.alert(**change)
    assert (answer.status_code, answer.json()["error"]["code"]) == (422, "invalid_request")


async def test_optional_fields_may_be_left_out(api: Api) -> None:
    body = alert_body(window_seconds=..., affected_route=...)
    answer = await api.call("POST", "/v1/incidents", json=body)  # and no Idempotency-Key
    assert answer.status_code == 202


@pytest.mark.parametrize("key", ["", "x" * 201, "has space"])
async def test_an_unusable_idempotency_key_is_refused(api: Api, key: str) -> None:
    answer = await api.call("POST", "/v1/incidents", json=alert_body(), headers={"Idempotency-Key": key})
    assert (answer.status_code, answer.json()["error"]["code"]) == (400, "invalid_idempotency_key")


@pytest.mark.parametrize("overrides", [{"alerts_per_minute": 3}])
async def test_a_noisy_source_is_told_to_slow_down(api: Api) -> None:
    statuses = [(await api.alert(key=api.acme.keys["source"])).status_code for _ in range(4)]
    assert statuses == [202, 202, 202, 429]
    refused = await api.alert(key=api.acme.keys["source"])
    assert refused.json()["error"]["code"] == "rate_limited"
    assert 0 < int(refused.headers["retry-after"]) <= 60
    assert (await api.alert(key=api.acme.keys["commander"])).status_code == 202, "limits are per credential"
    api.clock.advance(minutes=1)
    assert (await api.alert(key=api.acme.keys["source"])).status_code == 202


@pytest.mark.parametrize("overrides", [{"max_waiting_jobs": 2}])
async def test_a_full_queue_refuses_new_incidents_but_still_counts_alerts(api: Api) -> None:
    await api.alert(fingerprint="a")
    await api.alert(fingerprint="b")
    full = await api.alert(fingerprint="c")
    assert (full.status_code, full.json()["error"]["code"]) == (503, "queue_full")
    assert int(full.headers["retry-after"]) > 0
    joined = await api.alert(fingerprint="a")
    assert (joined.status_code, joined.json()["alert_count"]) == (202, 2)
    assert (await api.alert(fingerprint="c", key=api.rival.keys["source"])).status_code == 202


@pytest.mark.parametrize("overrides", [{"max_waiting_jobs": 1}])
async def test_concurrent_new_incidents_cannot_overfill_the_queue(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    barrier = asyncio.Barrier(2)
    lock = incidents.lock_capacity

    async def arrive_together(conn: Conn, tenant_id: UUID) -> None:
        await asyncio.wait_for(barrier.wait(), timeout=10)
        await lock(conn, tenant_id)

    monkeypatch.setattr(incidents, "lock_capacity", arrive_together)
    answers = await asyncio.gather(api.alert(fingerprint="a"), api.alert(fingerprint="b"))

    assert sorted(answer.status_code for answer in answers) == [202, 503]
    refused = next(answer for answer in answers if answer.status_code == 503)
    assert refused.json()["error"]["code"] == "queue_full"
    assert (await api.one("SELECT count(*) AS n FROM incidents"))["n"] == 1
    queued = await api.one("SELECT count(*) AS n FROM jobs_outbox WHERE state = 'queued'")
    assert queued["n"] == 1
