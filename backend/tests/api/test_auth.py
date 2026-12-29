"""SPEC §7.1 and §10: tenant and role come from the credential, and every refusal looks the same."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from sre_agent.db.tenants import issue_key, revoke_key
from tests.api.conftest import Api, alert_body

READ_ONLY = {"GET", "HEAD"}


def _fill(path: str) -> str:
    return path.replace("{incident_id}", str(uuid4())).replace("{evidence_id}", "ev_0001")


async def test_only_a_hash_of_the_secret_is_stored(api: Api) -> None:
    prefix, secret = api.acme.keys["viewer"].removeprefix("sre_").split("_", 1)
    row = await api.one("SELECT k::text AS everything FROM api_keys k WHERE prefix = %s", prefix)
    assert len(secret) >= 43
    assert secret not in row["everything"]


async def test_every_refused_credential_looks_the_same(api: Api) -> None:
    good = api.acme.keys["viewer"]
    prefix = good.split("_")[1]
    async with api.pool.connection() as conn:
        expired = await issue_key(
            conn, api.acme.id, actor="x", role="viewer", expires_at=datetime(2020, 1, 1, tzinfo=UTC)
        )
        revoked = await issue_key(conn, api.acme.id, actor="x", role="viewer")
        assert await revoke_key(conn, revoked.split("_")[1])

    headers = [
        {},
        {"Authorization": ""},
        {"Authorization": "Bearer"},
        {"Authorization": f"Basic {good}"},
        {"Authorization": "Bearer nonsense"},
        {"Authorization": f"Bearer sre_{prefix}"},
        {"Authorization": f"Bearer sre_{prefix}_wrong"},
        {"Authorization": f"Bearer sre_000000000000_{good.split('_', 2)[2]}"},
        {"Authorization": f"Bearer {good}x"},
        {"Authorization": "Bearer sre_é_é".encode()},
        {"Authorization": f"Bearer {expired}"},
        {"Authorization": f"Bearer {revoked}"},
    ]
    answers = [await api.client.get("/v1/me", headers=h) for h in headers]
    assert {a.status_code for a in answers} == {401}
    assert {a.headers["www-authenticate"] for a in answers} == {"Bearer"}
    assert {str(a.json()["error"]) for a in answers} == {str(answers[0].json()["error"])}
    assert answers[0].json()["error"]["code"] == "unauthenticated"


async def test_a_credential_says_who_it_is(api: Api) -> None:
    me = (await api.call("GET", "/v1/me", key=api.rival.keys["viewer"])).json()
    assert (me["tenant"], me["actor"], me["role"]) == ("rival", "rival-viewer", "viewer")
    assert me["permissions"] == ["incident:read"]


async def test_no_route_can_be_reached_without_a_credential(api: Api) -> None:
    assert len(api.routes) >= 9
    for method, path in api.routes:
        # Malformed on purpose: nobody unknown gets as far as the parser.
        answer = await api.client.request(method, _fill(path), content=b"{")
        assert answer.status_code == 401, (method, path)


async def test_roles_open_only_their_own_routes(api: Api) -> None:
    for method, path in api.routes:
        if path == "/v1/me":
            continue
        sends_alerts = (method, path) == ("POST", "/v1/incidents")
        source = await api.call(method, _fill(path), key=api.acme.keys["source"], json={})
        assert (source.status_code != 403) == sends_alerts, ("source", method, path)
        viewer = await api.call(method, _fill(path), key=api.acme.keys["viewer"], json={})
        assert (viewer.status_code != 403) == (method in READ_ONLY), ("viewer", method, path)
        commander = await api.call(method, _fill(path), json={})
        assert commander.status_code != 403, ("commander", method, path)


@pytest.mark.parametrize("claim", ["tenant", "tenant_id", "role"])
async def test_a_body_cannot_claim_a_tenant(api: Api, claim: str) -> None:
    answer = await api.call("POST", "/v1/incidents", json=alert_body(**{claim: str(api.rival.id)}))
    assert answer.status_code == 422
    assert answer.json()["error"]["details"][0]["field"] == claim
