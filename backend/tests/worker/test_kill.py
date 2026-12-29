"""SRE-07 AC1: kill a worker anywhere, start another, and get exactly one report from evidence stored once."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from sre_agent.samples import FolderSamples, open_samples
from tests.worker.conftest import Shop
from tests.worker.crashing_worker import LEASE_S, POINTS

BACKEND = Path(__file__).parents[2]
CALLS = ["metric_window", "trace_sample", "search_logs", "list_changes"]


async def crash(shop: Shop, point: str) -> None:
    process = await asyncio.create_subprocess_exec(
        *(sys.executable, "-m", "tests.worker.crashing_worker", shop.dsn, point),
        cwd=BACKEND,
        env=os.environ | {"SRE_SAMPLES": str(shop.settings.samples)},
    )
    assert await asyncio.wait_for(process.wait(), 60) == -signal.SIGKILL


async def outcome(shop: Shop, incident: UUID) -> dict[str, Any]:
    """Everything an investigation leaves behind, without the times that differ between any two runs."""
    found = await shop.read(incident)
    report = {
        k: v for k, v in found["report"].items() if k not in ("incident_id", "created_at", "provenance")
    }
    calls = [(c["seq"], c["tool"], c["status"], c["args"]) for c in found["tool_calls"]]
    return {"report": report, "observations": found["observations"], "calls": calls}


@pytest.mark.slow
@pytest.mark.parametrize("point", POINTS)
async def test_a_killed_investigation_ends_as_if_nothing_had_happened(shop: Shop, point: str) -> None:
    undisturbed = await shop.alert("undisturbed")
    await shop.finish(undisturbed)
    expected = await outcome(shop, undisturbed)
    shop.tools.called.clear()

    incident = await shop.alert("killed")
    await crash(shop, point)
    stored = {
        row["tool_name"]
        for row in await shop.all("SELECT tool_name FROM tool_calls WHERE incident_id = %s", incident)
    }
    await asyncio.sleep(LEASE_S)
    if point == "after_the_report":
        assert (await shop.read(incident))["state"] == "succeeded", "report and outcome commit together"
    await shop.finish(incident)

    assert await outcome(shop, incident) == expected
    assert (await shop.read(incident))["report_revisions"] == [1]
    assert sorted(shop.tools.called) == sorted(set(CALLS) - stored), "stored steps are not run again"
    kinds = await shop.events(incident)
    assert kinds.count("report.saved") == kinds.count("investigation.succeeded") == 1
    assert kinds.count("evidence.saved") == 4

    samples = open_samples(shop.settings.samples)
    [kept] = await shop.all(
        "SELECT DISTINCT payload_ref FROM observations WHERE incident_id = %s AND source = 'trace'", incident
    )
    assert isinstance(samples, FolderSamples)
    assert await samples.read(kept["payload_ref"]), "the sample was stored before anything pointed at it"


@pytest.mark.slow
async def test_the_next_worker_removes_the_checkpoints_of_one_that_died_at_the_very_end(shop: Shop) -> None:
    waiting, over = await shop.alert("waiting"), await shop.alert("over")
    await shop.all(
        "UPDATE jobs_outbox SET available_at = 'infinity' WHERE incident_id = %s RETURNING id", waiting
    )
    await crash(shop, "after_the_report")
    assert await shop.ended(over)
    assert not await shop.tidy()
    kept = (
        "INSERT INTO checkpoints.checkpoints SELECT id::text, '', 'c', NULL, 'x', '{}', '{}' FROM jobs_outbox"
    )
    await shop.all(kept + " WHERE incident_id = %s RETURNING thread_id", waiting)

    async def only_the_unfinished_one_is_left() -> bool:
        left = await shop.all(
            "SELECT DISTINCT incident_id FROM jobs_outbox, checkpoints.checkpoints WHERE thread_id = id::text"
        )
        return [row["incident_id"] for row in left] == [waiting]

    await shop.run(shop.worker(), only_the_unfinished_one_is_left, within=5)
    for table in ("checkpoint_blobs", "checkpoint_writes"):
        assert (await shop.one(f"SELECT count(*) AS n FROM checkpoints.{table}"))["n"] == 0


@pytest.mark.slow
async def test_an_investigation_that_kills_every_worker_is_given_up(shop: Shop) -> None:
    """A poisoned job must not take the fleet down forever."""
    incident = await shop.alert()
    for _ in range(2):
        await crash(shop, "after_all_results")
        await asyncio.sleep(LEASE_S)
    # Two attempts allowed, both dead. The third claim only writes up what is stored.
    found = await shop.finish(incident, max_attempts=2)
    assert shop.tools.called == []
    assert (found["report"]["state"], found["report"]["cut_short"]) == ("partial", "repeated_failures")
    assert found["report"]["suspected_service"] == "payment"


async def test_a_job_whose_write_up_also_kills_the_worker_is_failed(shop: Shop) -> None:
    incident = await shop.alert()
    await shop.all("UPDATE jobs_outbox SET attempts = 6 RETURNING id")  # five attempts and one write-up
    found = await shop.finish(incident, max_attempts=5)
    assert (found["state"], found["report"]) == ("failed", None)


async def test_a_worker_that_wakes_up_too_late_changes_nothing(shop: Shop) -> None:
    """A pause longer than the lease: another worker has the job, and the first one's writes are refused."""
    paused, go = asyncio.Event(), asyncio.Event()

    async def before(tool: str, real: Any) -> Any:
        if tool == "metric_window" and not paused.is_set():
            paused.set()
            await go.wait()
        return await real()

    shop.tools.before = before
    incident = await shop.alert()
    slow = shop.worker(name="slow", lease_seconds=600, concurrency=1)  # or it might take its own job back
    working = asyncio.create_task(slow.run())
    await paused.wait()
    await shop.all("UPDATE jobs_outbox SET lease_until = now() - interval '1 second' RETURNING id")
    found = await shop.finish(incident, name="quick")
    before_waking = await shop.events(incident)
    go.set()
    await asyncio.sleep(0.3)
    slow.stop()
    await working
    assert await shop.events(incident) == before_waking
    assert (await shop.read(incident))["report"] == found["report"]
    actors = await shop.all("SELECT DISTINCT actor FROM events WHERE type = 'evidence.saved'")
    assert actors == [{"actor": "quick"}]
