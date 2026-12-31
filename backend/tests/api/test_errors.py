"""SPEC §7.1: every error has a stable code and a correlation id, and tells nothing it should not."""

import re

import httpx
import psycopg
import pytest

from sre_agent.api.app import create_app
from sre_agent.settings import Settings
from tests.api.conftest import Api, alert_body


async def test_malformed_json_is_400_and_a_wrong_shape_is_422(api: Api) -> None:
    json_type = {"Content-Type": "application/json"}
    broken = await api.call("POST", "/v1/incidents", content=b'{"environment": ', headers=json_type)
    assert (broken.status_code, broken.json()["error"]["code"]) == (400, "malformed_request")

    wrong = await api.call("POST", "/v1/incidents", json=alert_body(severity="sev1", onset="yesterday"))
    assert (wrong.status_code, wrong.json()["error"]["code"]) == (422, "invalid_request")
    assert {d["field"] for d in wrong.json()["error"]["details"]} == {"severity", "onset"}
    assert "sev1" not in wrong.text, "what was sent is not echoed back"


async def test_an_oversized_body_is_refused_before_it_is_parsed(api: Api) -> None:
    answer = await api.call("POST", "/v1/incidents", content=b'"' + b"x" * 70_000 + b'"')
    assert (answer.status_code, answer.json()["error"]["code"]) == (400, "body_too_large")


@pytest.mark.parametrize(
    ("method", "path", "status", "code"),
    [
        ("GET", "/v1/nothing", 404, "not_found"),
        ("DELETE", "/v1/incidents", 405, "method_not_allowed"),
        ("GET", "/v1/incidents/not-a-uuid", 422, "invalid_request"),
    ],
)
async def test_framework_errors_use_the_same_envelope(
    api: Api, method: str, path: str, status: int, code: str
) -> None:
    answer = await api.call(method, path)
    assert (answer.status_code, answer.json()["error"]["code"]) == (status, code)
    assert answer.json()["correlation_id"] == answer.headers["x-correlation-id"]


async def test_a_correlation_id_is_kept_only_if_it_is_harmless(api: Api) -> None:
    kept = await api.call("GET", "/v1/nothing", headers={"X-Correlation-ID": "page-1234.abc"})
    assert kept.json()["correlation_id"] == kept.headers["x-correlation-id"] == "page-1234.abc"
    for bad in ("short", "x" * 65, "has space in it", "quote'or'1=1"):
        replaced = await api.call("GET", "/v1/nothing", headers={"X-Correlation-ID": bad})
        assert re.fullmatch(r"[0-9a-f]{32}", replaced.json()["correlation_id"])


async def test_an_unexpected_failure_is_a_500_without_details(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def explode(*_: object, **__: object) -> None:
        raise RuntimeError("secret detail")

    monkeypatch.setattr("sre_agent.api.routes.list_environments", explode)
    answer = await api.call("GET", "/v1/environments")
    assert (answer.status_code, answer.json()["error"]["code"]) == (500, "internal_error")
    assert "secret detail" not in answer.text
    assert answer.json()["correlation_id"] == answer.headers["x-correlation-id"]


async def test_a_lost_database_is_503_and_not_ready(api: Api, monkeypatch: pytest.MonkeyPatch) -> None:
    assert (await api.client.get("/healthz")).status_code == 200
    assert (await api.client.get("/readyz")).status_code == 200

    async def lost(*_: object, **__: object) -> None:
        raise psycopg.OperationalError("connection to 10.1.2.3 refused")

    monkeypatch.setattr("sre_agent.api.routes.list_environments", lost)
    answer = await api.call("GET", "/v1/environments")
    assert (answer.status_code, answer.json()["error"]["code"]) == (503, "database_unavailable")
    assert int(answer.headers["retry-after"]) > 0
    assert "10.1.2.3" not in answer.text


async def test_an_unmigrated_database_is_not_ready(empty_dsn: str) -> None:
    app = create_app(Settings(database_url=empty_dsn))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://api") as client,
    ):
        assert (await client.get("/healthz")).status_code == 200
        answer = await client.get("/readyz")
    assert (answer.status_code, answer.json()["error"]["code"]) == (503, "database_not_migrated")
