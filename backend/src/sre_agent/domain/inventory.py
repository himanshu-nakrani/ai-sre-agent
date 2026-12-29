"""The approved services of one environment. Tool arguments and hypotheses may only name these."""

from __future__ import annotations

from collections.abc import Mapping
from functools import cached_property

from pydantic import BaseModel, ConfigDict, model_validator


class Service(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    aliases: tuple[str, ...] = ()  # what alerts and telemetry may call it, for example "payment"
    addresses: tuple[str, ...] = ()  # where callers are expected to reach it, for example "payment:50051"


class Inventory(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    services: tuple[Service, ...]

    @model_validator(mode="after")
    def _names_are_unambiguous(self) -> Inventory:
        seen: set[str] = set()
        for service in self.services:
            for name in {service.name.lower(), *(a.lower() for a in service.aliases)}:
                if name in seen:
                    raise ValueError(f"{name!r} names more than one service")
                seen.add(name)
        return self

    @cached_property
    def _by_name(self) -> Mapping[str, str]:
        return {
            name.lower(): service.name
            for service in self.services
            for name in (service.name, *service.aliases)
        }

    @cached_property
    def names(self) -> tuple[str, ...]:
        return tuple(service.name for service in self.services)

    @cached_property
    def addresses(self) -> Mapping[str, tuple[str, ...]]:
        return {service.name: service.addresses for service in self.services}

    def resolve(self, name: str) -> str | None:
        """The canonical name for ``name`` or one of its aliases, or None when it is not approved."""
        return self._by_name.get(name.strip().lower())

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and name in self.names

    def __len__(self) -> int:
        return len(self.services)
