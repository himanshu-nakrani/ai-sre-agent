"""Connections. Statements commit one by one unless a caller opens ``conn.transaction()``."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, LiteralString

from psycopg import AsyncConnection
from psycopg.rows import DictRow, dict_row
from psycopg_pool import AsyncConnectionPool

Conn = AsyncConnection[DictRow]
Pool = AsyncConnectionPool[Conn]

CHECKPOINT_SCHEMA = "checkpoints"


def _how(schema: str) -> dict[str, Any]:
    path = schema if schema == "public" else f"{schema},public"  # pgvector's types live in ``public``
    return {
        "autocommit": True,
        "row_factory": dict_row,
        "prepare_threshold": 0,
        "options": f"-c search_path={path} -c timezone=UTC",
    }


def open_pool(dsn: str, *, max_size: int, schema: str = "public") -> Pool:
    """A pool to use as an async context manager."""
    return AsyncConnectionPool(
        dsn, kwargs=_how(schema), min_size=1, max_size=max_size, open=False, timeout=10
    )


async def connect(dsn: str) -> Conn:
    """One connection, for a command that does one thing and ends."""
    return await AsyncConnection.connect(dsn, **_how("public"))


async def fetch_one(
    conn: Conn, query: LiteralString, values: Sequence[Any] | Mapping[str, Any] = ()
) -> DictRow | None:
    return await (await conn.execute(query, values)).fetchone()


async def fetch_all(
    conn: Conn, query: LiteralString, values: Sequence[Any] | Mapping[str, Any] = ()
) -> list[DictRow]:
    return await (await conn.execute(query, values)).fetchall()
