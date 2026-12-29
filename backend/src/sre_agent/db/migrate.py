"""Applies the numbered SQL files once each, in order, then the graph checkpointer's own tables."""

from __future__ import annotations

import hashlib
from pathlib import Path

import psycopg
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row

from sre_agent.db.pool import CHECKPOINT_SCHEMA

MIGRATIONS = Path(__file__).parent / "migrations"
_LOCK = 7_250_113  # any constant: it only has to be the same for every migrator


class MigrationError(RuntimeError):
    pass


def _read(folder: Path) -> list[tuple[str, str]]:
    return [(path.stem, path.read_text()) for path in sorted(folder.glob("*.sql"))]


async def migrate(dsn: str, *, folder: Path = MIGRATIONS) -> list[str]:
    """Bring the database up to date and return what was applied. Safe to run from several places at once."""
    applied: list[str] = []
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True, row_factory=dict_row) as conn:
        await conn.execute("SELECT pg_advisory_lock(%s)", (_LOCK,))
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations (version text PRIMARY KEY, checksum text NOT NULL, "
            "applied_at timestamptz NOT NULL DEFAULT now())"
        )
        rows = await (await conn.execute("SELECT version, checksum FROM schema_migrations")).fetchall()
        done = {row["version"]: row["checksum"] for row in rows}
        for version, sql in _read(folder):
            checksum = hashlib.sha256(sql.encode()).hexdigest()
            if version in done:
                if done[version] != checksum:
                    raise MigrationError(f"{version} was edited after it was applied; add a new migration")
                continue
            async with conn.transaction():
                await conn.execute(sql.encode())
                await conn.execute(
                    "INSERT INTO schema_migrations (version, checksum) VALUES (%s, %s)", (version, checksum)
                )
            applied.append(version)
        await conn.execute(f"CREATE SCHEMA IF NOT EXISTS {CHECKPOINT_SCHEMA}".encode())
        await conn.execute(f"SET search_path = {CHECKPOINT_SCHEMA}, public".encode())
        await AsyncPostgresSaver(conn).setup()
    return applied
