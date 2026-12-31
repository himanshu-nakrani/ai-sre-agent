"""From an environment's settings to its telemetry. Nothing else knows which adapters exist (SPEC §5.4)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel, ConfigDict, DirectoryPath

from sre_agent.domain.inventory import Inventory
from sre_agent.telemetry.backend import TelemetryBackend
from sre_agent.telemetry.live import OtelDemoSettings, open_otel_demo
from sre_agent.telemetry.replay import load_case


class ReplaySettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    # A case folder, as `sre-agent eval export` writes them. Absolute, because the worker runs elsewhere.
    folder: Annotated[DirectoryPath, AfterValidator(Path.resolve)]


@asynccontextmanager
async def _open_replay(settings: ReplaySettings, inventory: Inventory) -> AsyncIterator[TelemetryBackend]:
    yield (await asyncio.to_thread(load_case, settings.folder)).backend


type _Open = Callable[[Any, Inventory], AbstractAsyncContextManager[TelemetryBackend]]
_ADAPTERS: Mapping[str, tuple[type[BaseModel], _Open]] = MappingProxyType(
    {"otel_demo": (OtelDemoSettings, open_otel_demo), "replay": (ReplaySettings, _open_replay)}
)


def check_settings(adapter: str, config: Mapping[str, Any]) -> BaseModel:
    """Parse an environment's settings, or raise ``ValueError`` with what is wrong."""
    if adapter not in _ADAPTERS:
        raise ValueError(f"there is no adapter {adapter!r}; choose from {', '.join(sorted(_ADAPTERS))}")
    return _ADAPTERS[adapter][0].model_validate(dict(config))


def open_backend(
    adapter: str, config: Mapping[str, Any], inventory: Inventory
) -> AbstractAsyncContextManager[TelemetryBackend]:
    settings = check_settings(adapter, config)
    return _ADAPTERS[adapter][1](settings, inventory)
