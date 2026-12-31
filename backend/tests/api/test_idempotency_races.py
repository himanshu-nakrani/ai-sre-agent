"""Idempotency boundaries that only appear under concurrent or direct use."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from sre_agent.api import routes
from sre_agent.api.errors import ApiError
from sre_agent.api.idempotency import once
from tests.api.conftest import Api


async def test_concurrent_reuse_with_different_bodies_has_exactly_one_winner(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    barrier = asyncio.Barrier(2)
    original = routes.once

    async def arrive_together(*args: Any, **kwargs: Any) -> dict[str, Any]:
        await asyncio.wait_for(barrier.wait(), timeout=10)
        return await original(*args, **kwargs)

    monkeypatch.setattr(routes, "once", arrive_together)
    key = str(uuid4())

    answers = await asyncio.gather(
        api.alert(idempotency_key=key, severity="high"),
        api.alert(idempotency_key=key, severity="low"),
    )

    assert sorted(answer.status_code for answer in answers) == [202, 409]
    conflict = next(answer for answer in answers if answer.status_code == 409)
    assert conflict.json()["error"]["code"] == "idempotency_key_reused"
    assert (await api.one("SELECT alert_count FROM incidents"))["alert_count"] == 1


async def test_the_same_key_is_independent_in_different_scopes(api: Api) -> None:
    key = str(uuid4())
    calls: list[str] = []

    async def first_work() -> dict[str, Any]:
        calls.append("first")
        return {"scope": "first"}

    async def second_work() -> dict[str, Any]:
        calls.append("second")
        return {"scope": "second"}

    async with api.pool.connection() as conn:
        async with conn.transaction():
            first = await once(conn, api.acme.id, "first-scope", key, "same-request", first_work)
        async with conn.transaction():
            second = await once(conn, api.acme.id, "second-scope", key, "same-request", second_work)

    assert first == {"scope": "first"}
    assert second == {"scope": "second"}
    assert calls == ["first", "second"]


@pytest.mark.parametrize("key", ["x", "x" * 200])
async def test_visible_ascii_key_boundaries_replay_the_original_response(api: Api, key: str) -> None:
    calls = 0

    async def work() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"ok": True}

    async with api.pool.connection() as conn:
        async with conn.transaction():
            first = await once(conn, api.acme.id, "boundary", key, "request", work)
        async with conn.transaction():
            replay = await once(conn, api.acme.id, "boundary", key, "request", work)

    assert first == replay == {"ok": True}
    assert calls == 1


@pytest.mark.parametrize("key", ["", "x" * 201, "has space", "café", "line\nbreak", "\x7f"])
async def test_invalid_key_characters_are_refused_before_work_or_database_writes(api: Api, key: str) -> None:
    work = AsyncMock()
    async with api.pool.connection() as conn:
        with pytest.raises(ApiError) as refused:
            await once(conn, api.acme.id, "boundary", key, "request", work)

    assert refused.value.status == 400
    assert refused.value.code == "invalid_idempotency_key"
    work.assert_not_awaited()
    assert (await api.one("SELECT count(*) AS n FROM idempotency_keys"))["n"] == 0


async def test_a_missing_key_executes_work_every_time(api: Api) -> None:
    calls = 0

    async def work() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"call": calls}

    async with api.pool.connection() as conn:
        async with conn.transaction():
            first = await once(conn, api.acme.id, "unkeyed", None, "request", work)
        async with conn.transaction():
            second = await once(conn, api.acme.id, "unkeyed", None, "request", work)

    assert first == {"call": 1}
    assert second == {"call": 2}
    assert calls == 2
