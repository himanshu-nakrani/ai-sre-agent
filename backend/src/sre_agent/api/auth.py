"""Who is asking and what they may do. Decided from the credential alone (SPEC §7.1, §10)."""

from __future__ import annotations

import hmac
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal
from uuid import UUID

from fastapi import Request

from sre_agent.api.errors import ApiError
from sre_agent.db.pool import Conn
from sre_agent.db.tenants import Role, find_key, hash_secret

Permission = Literal["alert:send", "incident:read", "incident:manage", "review:write"]

PERMISSIONS: Mapping[Role, frozenset[Permission]] = MappingProxyType(
    {
        "source": frozenset({"alert:send"}),
        "viewer": frozenset({"incident:read"}),
        "commander": frozenset({"alert:send", "incident:read", "incident:manage", "review:write"}),
    }
)


@dataclass(frozen=True, slots=True)
class Principal:
    key_id: UUID
    tenant_id: UUID
    tenant: str
    actor: str
    role: Role

    @property
    def permissions(self) -> frozenset[Permission]:
        return PERMISSIONS[self.role]


async def authenticate(conn: Conn, header: str | None) -> Principal:
    """Check the credential. Every refusal is the same, whatever was wrong with it."""
    prefix, secret = _split(header or "")
    key = await find_key(conn, prefix)
    # The hash is always compared, so the time taken does not tell whether the prefix exists.
    matches = hmac.compare_digest(hash_secret(secret), bytes(key["secret_sha256"]) if key else bytes(32))
    if key is None or not matches:
        raise ApiError(
            401,
            "unauthenticated",
            "A valid credential is required.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return Principal(key["id"], key["tenant_id"], key["tenant"], key["actor"], key["role"])


def _split(header: str) -> tuple[str, str]:
    scheme, _, token = header.partition(" ")
    parts = token.strip().split("_", 2)
    if scheme.lower() != "bearer" or len(parts) != 3 or parts[0] != "sre" or not parts[1].isascii():
        return "", ""
    return parts[1], parts[2]


def allow(permission: Permission) -> Callable[[Request], Principal]:
    """A dependency that lets a route run only for credentials with ``permission``."""

    def check(request: Request) -> Principal:
        principal: Principal = request.state.principal
        if permission not in principal.permissions:
            raise ApiError(403, "forbidden", "This credential may not do that.")
        return principal

    return check
