"""From an environment's settings to its telemetry. Nothing else knows which adapters exist (SPEC §5.4)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel, ConfigDict, DirectoryPath

from sre_agent.telemetry.backend import TelemetryBackend
from sre_agent.telemetry.replay import load_case


class _Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ReplaySettings(_Settings):
    # A case folder, as `sre-agent eval export` writes them. Absolute, because the worker runs elsewhere.
    folder: Annotated[DirectoryPath, AfterValidator(Path.resolve)]


@asynccontextmanager
async def _replay(settings: ReplaySettings) -> AsyncIterator[TelemetryBackend]:
    yield (await asyncio.to_thread(load_case, settings.folder)).backend


_ADAPTERS: Mapping[
    str, tuple[type[_Settings], Callable[[Any], AbstractAsyncContextManager[TelemetryBackend]]]
]
_ADAPTERS = MappingProxyType({"replay": (ReplaySettings, _replay)})


def check_settings(adapter: str, config: Mapping[str, Any]) -> _Settings:
    """Parse an environment's settings, or raise ``ValueError`` with what is wrong."""
    if adapter not in _ADAPTERS:
        raise ValueError(f"there is no adapter {adapter!r}; choose from {', '.join(sorted(_ADAPTERS))}")
    return _ADAPTERS[adapter][0].model_validate(dict(config))


def open_backend(adapter: str, config: Mapping[str, Any]) -> AbstractAsyncContextManager[TelemetryBackend]:
    settings = check_settings(adapter, config)
    return _ADAPTERS[adapter][1](settings)
