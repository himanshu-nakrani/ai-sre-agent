"""Tenants, their credentials, and the environments they may investigate."""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from psycopg.rows import DictRow
from psycopg.types.json import Jsonb

from sre_agent.db.pool import Conn, fetch_all, fetch_one
from sre_agent.domain.inventory import Inventory, Service

Role = Literal["source", "viewer", "commander"]


async def create_tenant(conn: Conn, name: str) -> UUID:
    row = await fetch_one(conn, "INSERT INTO tenants (name) VALUES (%s) RETURNING id", (name,))
    assert row is not None
    tenant: UUID = row["id"]
    return tenant


async def find_tenant(conn: Conn, name: str) -> UUID | None:
    row = await fetch_one(conn, "SELECT id FROM tenants WHERE name = %s", (name,))
    return None if row is None else row["id"]


# --- credentials -------------------------------------------------------------


def hash_secret(secret: str) -> bytes:
    """A fast hash is enough here: the secret is 256 random bits, not something a person chose."""
    return hashlib.sha256(secret.encode()).digest()


async def issue_key(
    conn: Conn, tenant_id: UUID, *, actor: str, role: Role, expires_at: datetime | None = None
) -> str:
    """Create a credential and return it. This is the only time it can be read."""
    prefix, secret = secrets.token_hex(6), secrets.token_urlsafe(32)
    await conn.execute(
        "INSERT INTO api_keys (tenant_id, prefix, secret_sha256, actor, role, expires_at) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (tenant_id, prefix, hash_secret(secret), actor, role, expires_at),
    )
    return f"sre_{prefix}_{secret}"


async def find_key(conn: Conn, prefix: str) -> DictRow | None:
    """The usable credential with this prefix. Revoked and expired ones are not usable."""
    return await fetch_one(
        conn,
        "SELECT k.id, k.tenant_id, t.name AS tenant, k.secret_sha256, k.actor, k.role "
        "FROM api_keys k JOIN tenants t ON t.id = k.tenant_id "
        "WHERE k.prefix = %s AND k.revoked_at IS NULL AND (k.expires_at IS NULL OR k.expires_at > now())",
        (prefix,),
    )


async def revoke_key(conn: Conn, prefix: str) -> bool:
    done = await conn.execute(
        "UPDATE api_keys SET revoked_at = now() WHERE prefix = %s AND revoked_at IS NULL", (prefix,)
    )
    return done.rowcount == 1


async def count_use(conn: Conn, key_id: UUID, now: datetime) -> int:
    """How many alerts this credential has sent in the current minute, this one included."""
    minute = now.replace(second=0, microsecond=0)
    row = await fetch_one(
        conn,
        "INSERT INTO rate_windows (key_id, window_start, used) VALUES (%s, %s, 1) "
        "ON CONFLICT (key_id, window_start) DO UPDATE SET used = rate_windows.used + 1 RETURNING used",
        (key_id, minute),
    )
    assert row is not None
    used: int = row["used"]
    if used == 1:
        await conn.execute(
            "DELETE FROM rate_windows WHERE key_id = %s AND window_start < %s", (key_id, minute)
        )
    return used


# --- environments ------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Environment:
    tenant_id: UUID
    name: str
    adapter: str
    config: Mapping[str, Any]
    inventory: Inventory


async def add_environment(
    conn: Conn, tenant_id: UUID, name: str, *, adapter: str, config: Mapping[str, Any], inventory: Inventory
) -> None:
    async with conn.transaction():
        await conn.execute(
            "INSERT INTO environments (tenant_id, name, adapter, config) VALUES (%s, %s, %s, %s)",
            (tenant_id, name, adapter, Jsonb(dict(config))),
        )
        async with conn.cursor() as cursor:
            await cursor.executemany(
                "INSERT INTO services (tenant_id, environment, name, aliases, addresses) "
                "VALUES (%s, %s, %s, %s, %s)",
                [(tenant_id, name, s.name, list(s.aliases), list(s.addresses)) for s in inventory.services],
            )


async def load_environment(conn: Conn, tenant_id: UUID, name: str) -> Environment | None:
    row = await fetch_one(
        conn, "SELECT adapter, config FROM environments WHERE tenant_id = %s AND name = %s", (tenant_id, name)
    )
    if row is None:
        return None
    services = await fetch_all(
        conn,
        "SELECT name, aliases, addresses FROM services "
        "WHERE tenant_id = %s AND environment = %s ORDER BY name",
        (tenant_id, name),
    )
    return Environment(
        tenant_id=tenant_id,
        name=name,
        adapter=row["adapter"],
        config=row["config"],
        inventory=Inventory(services=tuple(Service.model_validate(s) for s in services)),
    )


async def list_environments(conn: Conn, tenant_id: UUID) -> list[DictRow]:
    return await fetch_all(
        conn,
        """
        SELECT e.name, array_remove(array_agg(s.name ORDER BY s.name), NULL) AS services,
               coalesce(
                   jsonb_object_agg(s.name, s.aliases) FILTER (WHERE s.name IS NOT NULL), '{}'::jsonb
               ) AS aliases
        FROM environments e LEFT JOIN services s ON s.tenant_id = e.tenant_id AND s.environment = e.name
        WHERE e.tenant_id = %s GROUP BY e.name ORDER BY e.name
        """,
        (tenant_id,),
    )
