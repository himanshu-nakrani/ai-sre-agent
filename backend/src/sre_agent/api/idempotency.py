"""Doing a request once, however often it is sent (SPEC §7.1)."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from psycopg.types.json import Jsonb

from sre_agent.api.errors import ApiError
from sre_agent.db.pool import Conn, fetch_one

_KEY = re.compile(r"[\x21-\x7e]{1,200}")
Work = Callable[[], Awaitable[dict[str, Any]]]


async def once(
    conn: Conn, tenant_id: UUID, scope: str, key: str | None, request: str, work: Work
) -> dict[str, Any]:
    """Run ``work`` in the caller's transaction, or return what it answered the first time.

    The receipt commits with the work. A second delivery that arrives meanwhile waits on the insert, and then
    reads the finished receipt. If the first one fails, its receipt is gone too and the second does the work.
    """
    if key is None:
        return await work()
    if not _KEY.fullmatch(key):
        raise ApiError(
            400, "invalid_idempotency_key", "Idempotency-Key must be 1 to 200 visible ASCII characters."
        )
    digest = hashlib.sha256(request.encode()).digest()
    ours = await conn.execute(
        "INSERT INTO idempotency_keys (tenant_id, scope, key, request_hash) VALUES (%s, %s, %s, %s) "
        "ON CONFLICT DO NOTHING",
        (tenant_id, scope, key, digest),
    )
    if ours.rowcount == 1:
        response = await work()
        await conn.execute(
            "UPDATE idempotency_keys SET response = %s WHERE tenant_id = %s AND scope = %s AND key = %s",
            (Jsonb(response), tenant_id, scope, key),
        )
        return response
    receipt = await fetch_one(
        conn,
        "SELECT request_hash, response FROM idempotency_keys "
        "WHERE tenant_id = %s AND scope = %s AND key = %s",
        (tenant_id, scope, key),
    )
    assert receipt is not None
    if bytes(receipt["request_hash"]) != digest:
        raise ApiError(
            409, "idempotency_key_reused", "This Idempotency-Key was used for a different request."
        )
    stored: dict[str, Any] = receipt["response"]
    return stored
