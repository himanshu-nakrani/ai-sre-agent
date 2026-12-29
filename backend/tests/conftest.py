"""One embedded Postgres per run, one freshly cloned database per test."""

from __future__ import annotations

import asyncio
import tempfile
from collections.abc import AsyncIterator, Iterator
from itertools import count
from pathlib import Path

import pixeltable_pgserver
import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from sre_agent.db.migrate import migrate
from sre_agent.db.pool import open_pool

_numbers = count(1)


def _database(uri: str, name: str) -> str:
    return uri.replace("/postgres?", f"/{name}?")


@pytest.fixture(scope="session")
def pg_server() -> Iterator[str]:
    # A short path: Postgres puts its socket here, and socket paths may not exceed 103 bytes.
    with tempfile.TemporaryDirectory(prefix="sre-pg-", dir="/tmp", ignore_cleanup_errors=True) as folder:
        server = pixeltable_pgserver.get_server(Path(folder), cleanup_mode="stop")
        try:
            yield server.get_uri()
        finally:
            server.cleanup()


@pytest.fixture(scope="session")
def pg_template(pg_server: str) -> str:
    with psycopg.connect(pg_server, autocommit=True) as admin:
        admin.execute("CREATE DATABASE template_sre")
    asyncio.run(migrate(_database(pg_server, "template_sre")))
    return pg_server


@pytest.fixture
def empty_dsn(pg_server: str) -> Iterator[str]:
    """A database with nothing in it, for the migration tests."""
    yield from _fresh(pg_server, "")


@pytest.fixture
def dsn(pg_template: str) -> Iterator[str]:
    """A migrated database of this test's own."""
    yield from _fresh(pg_template, "TEMPLATE template_sre")


def _fresh(server: str, options: str) -> Iterator[str]:
    name = f"t{next(_numbers)}"
    with psycopg.connect(server, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {name} {options}")  # type: ignore[arg-type]
        yield _database(server, name)
        admin.execute(f"DROP DATABASE {name} WITH (FORCE)")  # type: ignore[arg-type]


@pytest.fixture
async def pool(dsn: str) -> AsyncIterator[AsyncConnectionPool]:
    async with open_pool(dsn, max_size=10) as opened:
        yield opened
