"""Connections. Statements commit one by one unless a caller opens ``conn.transaction()``."""

from __future__ import annotations

from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import DictRow, dict_row
from psycopg_pool import AsyncConnectionPool

Conn = AsyncConnection[DictRow]
Pool = AsyncConnectionPool[Conn]

CHECKPOINT_SCHEMA = "checkpoints"


def open_pool(dsn: str, *, max_size: int, schema: str = "public") -> Pool:
    """A pool to use as an async context manager. pgvector's types live in ``public``."""
    path = schema if schema == "public" else f"{schema},public"
    kwargs: dict[str, Any] = {
        "autocommit": True,
        "row_factory": dict_row,
        "prepare_threshold": 0,
        "options": f"-c search_path={path}",
    }
    return AsyncConnectionPool(dsn, kwargs=kwargs, min_size=1, max_size=max_size, open=False, timeout=10)
