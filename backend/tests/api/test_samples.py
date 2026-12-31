"""SPEC §9, §10: a reader gets a short-lived link to the traces, or is told that they have expired."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from sre_agent.api.app import create_app
from sre_agent.api.samples import sample_of
from sre_agent.db.investigations import StoredLedger, begin
from sre_agent.domain.steps import Outcome, Step
from sre_agent.samples import S3Samples, SampleStore, open_samples
from tests.api.conftest import Api
from tests.claims import metric

BODY = '{"traces": 3}'


@pytest.fixture
def overrides(tmp_path: Path) -> dict[str, Any]:
    return {"samples": (tmp_path / "samples").as_uri()}


@pytest.fixture
def store(overrides: dict[str, Any]) -> SampleStore | None:
    return open_samples(overrides["samples"])


async def observed(api: Api, store: SampleStore | None, sample: str | None = BODY) -> str:
    """An incident with one observation. Returns where to read it."""
    incident = (await api.alert()).json()["incident_id"]
    job = await begin(api.pool, "w", 60)
    assert job is not None
    step = Step(tool="trace_sample", args={})
    outcome = Outcome(step=step, status="ok", latency_ms=1, observations=metric("payment"), sample=sample)
    await StoredLedger(api.pool, job, "w", store).save(0, 1, outcome)
    # The row carries the database's time, and nothing can change a row. So the test's clock follows it.
    api.clock.now = (await api.one("SELECT created_at FROM observations"))["created_at"]
    return f"/v1/incidents/{incident}/observations/ev_0001"


async def test_the_link_opens_the_sample_without_a_credential(api: Api, store: SampleStore) -> None:
    sample = (await api.call("GET", await observed(api, store))).json()["sample"]
    assert sample["state"] == "available"
    assert sample["delivery"] == "api"
    assert datetime.fromisoformat(sample["url_expires_at"]) == api.clock() + timedelta(minutes=5)
    assert f"/{api.acme.id}/" in sample["url"]
    opened = await api.client.get(sample["url"])
    assert (opened.status_code, opened.text) == (200, BODY)


async def test_a_link_is_good_for_minutes_and_a_new_one_is_a_request_away(
    api: Api, store: SampleStore
) -> None:
    path = await observed(api, store)
    first = (await api.call("GET", path)).json()["sample"]["url"]
    api.clock.advance(minutes=5)
    late = await api.client.get(first)
    assert (late.status_code, late.json()["error"]["code"]) == (403, "link_expired")
    again = (await api.call("GET", path)).json()["sample"]["url"]
    assert (await api.client.get(again)).status_code == 200


async def test_a_link_cannot_be_turned_into_one_for_another_tenant(api: Api, store: SampleStore) -> None:
    path = await observed(api, store)
    url = (await api.call("GET", path)).json()["sample"]["url"]
    stolen = await api.client.get(url.replace(str(api.acme.id), str(api.rival.id)))
    assert (stolen.status_code, stolen.json()["error"]["code"]) == (403, "invalid_link")
    assert (await api.call("GET", path, key=api.rival.keys["viewer"])).status_code == 404


async def test_an_expired_sample_leaves_the_observation_as_it_was(api: Api, store: SampleStore) -> None:
    path = await observed(api, store)
    fresh = (await api.call("GET", path)).json()
    api.clock.advance(days=7, seconds=-10)
    last = (await api.call("GET", path)).json()["sample"]
    assert last["state"] == "available"
    assert datetime.fromisoformat(last["url_expires_at"]) == api.clock() + timedelta(seconds=10)
    api.clock.advance(seconds=10)
    expired = (await api.call("GET", path)).json()
    assert expired["sample"] == {
        "state": "expired",
        "delivery": "api",
        "url": None,
        "url_expires_at": None,
    }
    assert {**expired, "sample": None} == {**fresh, "sample": None}


async def test_a_store_that_cannot_be_reached_does_not_hide_the_observation(
    api: Api, store: SampleStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail(*_: object, **__: object) -> str:
        raise OSError("no credentials")

    path = await observed(api, store)
    monkeypatch.setattr(type(store), "link", fail)
    answer = await api.call("GET", path)
    assert answer.status_code == 200
    assert answer.json()["summary"]
    assert answer.json()["sample"]["state"] == "unavailable"


async def test_an_observation_without_a_sample_says_so(api: Api, store: SampleStore) -> None:
    assert (await api.call("GET", await observed(api, store, sample=None))).json()["sample"] is None


async def test_only_a_folder_adds_a_route_without_a_credential(api: Api) -> None:
    """S3 serves its own links."""
    with_folder = set(create_app(api.settings).openapi()["paths"])
    without = set(create_app(api.settings.model_copy(update={"samples": None})).openapi()["paths"])
    assert with_folder - without == {"/samples/{key}"}


async def test_s3_links_are_marked_for_direct_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    store = object.__new__(S3Samples)
    url = "https://bucket.s3.example.net/sre/sample.json?X-Amz-Signature=abc"

    async def link(key: str, *, now: datetime, seconds: int) -> str:
        return url

    monkeypatch.setattr(store, "link", link)
    now = datetime(2026, 12, 30, tzinfo=UTC)
    sample = await sample_of(store, "tenant/incident/job/0-1.json", now, now, days=7)
    assert sample is not None
    assert sample.delivery == "direct"
    assert sample.url == url


async def test_the_link_does_not_name_a_host(api: Api, store: SampleStore) -> None:
    """The name a request came in with is the client's to choose, so no address is built from it."""
    path = await observed(api, store)
    url = (await api.call("GET", path, headers={"Host": "evil.example"})).json()["sample"]["url"]
    assert urlsplit(url).netloc == ""
