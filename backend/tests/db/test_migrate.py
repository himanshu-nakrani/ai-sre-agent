"""SPEC §6: the schema, and the promises it makes even when the code above it is wrong."""

from pathlib import Path

import psycopg
import pytest

from sre_agent.db.migrate import MigrationError, migrate

SPEC_TABLES = {
    "incidents",
    "observations",
    "hypotheses",
    "reports",
    "reviews",
    "tool_calls",
    "jobs_outbox",
    "events",
    "reviewed_case_embeddings",
    "model_calls",
}


async def test_migrating_twice_changes_nothing(empty_dsn: str) -> None:
    assert await migrate(empty_dsn) == ["0001_init", "0002_reviews", "0003_model_and_audit"]
    assert await migrate(empty_dsn) == []
    with psycopg.connect(empty_dsn) as conn:
        tables = {r[0] for r in conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")}
        checkpoints = {
            r[0] for r in conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'checkpoints'")
        }
    assert tables >= SPEC_TABLES
    assert "checkpoints" in checkpoints, "graph state lives in its own schema"


async def test_an_applied_migration_may_not_be_edited(empty_dsn: str, tmp_path: Path) -> None:
    (tmp_path / "0001_a.sql").write_text("CREATE TABLE a (id int);")
    assert await migrate(empty_dsn, folder=tmp_path) == ["0001_a"]
    (tmp_path / "0001_a.sql").write_text("CREATE TABLE a (id bigint);")
    with pytest.raises(MigrationError, match="0001_a"):
        await migrate(empty_dsn, folder=tmp_path)


async def test_a_failing_migration_leaves_nothing_behind(empty_dsn: str, tmp_path: Path) -> None:
    (tmp_path / "0001_a.sql").write_text("CREATE TABLE a (id int); SELECT 1/0;")
    with pytest.raises(psycopg.errors.DivisionByZero):
        await migrate(empty_dsn, folder=tmp_path)
    with psycopg.connect(empty_dsn) as conn:
        assert conn.execute("SELECT to_regclass('public.a')").fetchone() == (None,)


def test_every_table_with_tenant_data_is_keyed_by_tenant(dsn: str) -> None:
    query = """
        SELECT c.relname, (SELECT attname FROM pg_attribute WHERE attrelid = c.oid AND attnum = i.indkey[0])
        FROM pg_class c JOIN pg_index i ON i.indrelid = c.oid AND i.indisprimary
        JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public'
    """
    with psycopg.connect(dsn) as conn:
        first_key_column = dict(conn.execute(query).fetchall())
    for table in SPEC_TABLES | {"environments", "services", "idempotency_keys"}:
        assert first_key_column[table] == "tenant_id", table


@pytest.mark.parametrize(
    "table", ["events", "tool_calls", "observations", "reports", "hypotheses", "model_calls"]
)
def test_history_cannot_be_rewritten(dsn: str, table: str) -> None:
    with psycopg.connect(dsn) as conn, pytest.raises(psycopg.errors.RaiseException, match="append-only"):
        conn.execute(f"UPDATE {table} SET tenant_id = tenant_id")
