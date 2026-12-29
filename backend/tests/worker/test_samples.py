"""SPEC §5.1, §9: the traces behind an observation are kept, and losing them costs nothing but the link."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from pathlib import Path
from typing import Any

import pytest

from sre_agent.db import investigations
from sre_agent.db.incidents import Origin, investigate_again
from sre_agent.samples import FolderSamples
from sre_agent.tools.results import TraceSample
from sre_agent.worker import main as worker_main
from tests.worker.conftest import Shop


class Broken(FolderSamples):
    async def put(self, key: str, body: bytes) -> None:
        raise OSError("disk full")


class Hanging(FolderSamples):
    async def put(self, key: str, body: bytes) -> None:
        await asyncio.sleep(60)


@pytest.fixture
def folder(shop: Shop) -> Path:
    assert shop.settings.samples is not None
    return Path(shop.settings.samples.removeprefix("file://"))


async def references(shop: Shop) -> dict[str, set[str | None]]:
    rows = await shop.all("SELECT source, payload_ref FROM observations")
    found: dict[str, set[str | None]] = {}
    for row in rows:
        found.setdefault(row["source"], set()).add(row["payload_ref"])
    return found


async def test_every_trace_observation_points_at_the_sample_it_came_from(shop: Shop, folder: Path) -> None:
    incident = await shop.alert()
    await shop.finish(incident)
    found = await references(shop)
    [key] = found.pop("trace")
    assert all(refs == {None} for refs in found.values()), "only traces are large enough to need it"
    assert key is not None
    assert key.startswith(f"{shop.tenant}/{incident}/")
    body = await FolderSamples(folder).read(key)
    assert body is not None
    kept = TraceSample.model_validate_json(body)
    assert kept.traces > 0
    assert kept.exemplars, "whole traces to look at, not only counts"


async def test_a_second_investigation_keeps_its_own_sample(shop: Shop, folder: Path) -> None:
    incident = await shop.alert()
    await shop.finish(incident)
    async with shop.pool.connection() as conn, conn.transaction():
        await investigate_again(conn, Origin(shop.tenant, "ann", "trace-2"), incident)
    await shop.finish(incident)
    assert len((await references(shop))["trace"]) == 2


@pytest.mark.parametrize("store", [Broken, Hanging])
async def test_a_store_that_fails_costs_only_the_link(
    shop: Shop, folder: Path, store: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(investigations, "SAMPLE_TIMEOUT_S", 0.2)
    monkeypatch.setattr(worker_main, "open_samples", lambda place: store(folder))
    with caplog.at_level(logging.WARNING):
        report = (await shop.finish(await shop.alert()))["report"]
    assert (report["state"], report["suspected_service"]) == ("complete", "payment")
    assert (await references(shop))["trace"] == {None}
    assert "could not keep a sample" in caplog.text


async def test_without_a_place_for_samples_none_are_kept(shop: Shop) -> None:
    report = (await shop.finish(await shop.alert(), samples=None))["report"]
    assert report["state"] == "complete"
    assert (await references(shop))["trace"] == {None}


async def test_a_worker_deletes_samples_that_are_too_old(shop: Shop, folder: Path) -> None:
    store = FolderSamples(folder)
    for key in ("a/old.json", "a/new.json"):
        await store.put(key, b"{}")
    eight_days_ago = time.time() - 8 * 24 * 3600
    os.utime(folder / "a_old.json", (eight_days_ago, eight_days_ago))

    async def gone() -> bool:
        return await store.read("a/old.json") is None

    await shop.run(shop.worker(), gone)
    assert await store.read("a/new.json") == b"{}"
