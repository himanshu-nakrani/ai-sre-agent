"""Repeatable-read behavior when another connection commits during a read snapshot."""

from sre_agent.db import read
from tests.api.conftest import Api


async def test_a_read_snapshot_keeps_rows_and_count_at_one_committed_moment(api: Api) -> None:
    async with api.pool.connection() as conn, read.snapshot(conn):
        rows, before = await read.list_incidents(
            conn, api.acme.id, states=(), environment=None, limit=50, offset=0
        )
        assert (rows, before) == ([], 0)

        created = await api.alert(fingerprint="committed-during-snapshot")
        assert created.status_code == 202

        rows, during = await read.list_incidents(
            conn, api.acme.id, states=(), environment=None, limit=50, offset=0
        )
        assert (rows, during) == ([], 0)

    async with api.pool.connection() as conn, read.snapshot(conn):
        rows, after = await read.list_incidents(
            conn, api.acme.id, states=(), environment=None, limit=50, offset=0
        )
    assert len(rows) == 1
    assert after == 1
    assert str(rows[0]["incident_id"]) == created.json()["incident_id"]
