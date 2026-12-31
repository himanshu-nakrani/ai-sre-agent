"""What may be seen of live telemetry: the services of the inventory, and no trace of the fault switches.

The demo shop turns its faults on with feature flags and reports every flag it reads. An investigation that
sees one has been told the answer, so nothing about them leaves this package.
"""

from __future__ import annotations

from collections.abc import Collection

from sre_agent.domain.inventory import Inventory

SWITCHES = frozenset({"flagd", "flagd-ui"})
MENTIONS_SWITCH = r"(?i)flagd|flagservice|feature.?flag|openfeature|/ofrep/"


class Names:
    """From what a source calls a service to its name in the inventory. None: it is not ours to show."""

    def __init__(self, inventory: Inventory) -> None:
        self._inventory = inventory
        self._at = {
            address.lower(): service
            for service, addresses in inventory.addresses.items()
            for address in addresses
        }

    def resolve(self, name: str | None) -> str | None:
        if not name or name.strip().lower() in SWITCHES:
            return None
        return self._inventory.resolve(name)

    def spellings(self, services: Collection[str]) -> list[str]:
        """Everything these services may be called, for a source that has to be told what to look for."""
        asked = (service for service in self._inventory.services if service.name in services)
        return [name for service in asked for name in (service.name, *service.aliases)]

    def reached_at(self, address: str | None) -> str | None:
        """The service that is expected at ``host:port``."""
        found = self._at.get(address.lower()) if address else None
        return self.resolve(found)
