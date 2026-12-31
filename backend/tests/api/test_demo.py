"""Canonical demo IDs come from verified investigations, never invented fixtures."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from sre_agent.db.tenants import add_environment
from sre_agent.evals.demo import DemoError, replay_pair
from sre_agent.telemetry.replay import load_case
from sre_agent.worker.main import Worker
from tests.api.conftest import Api
from tests.shop import write_shop


def folders(tmp_path: Path) -> tuple[Path, Path]:
    return (
        write_shop(tmp_path / "failure", "payment_errors"),
        write_shop(tmp_path / "unreachable", "payment_unreachable"),
    )


async def environments(api: Api, failure: Path, unreachable: Path) -> None:
    for name, folder in (("failure", failure), ("unreachable", unreachable)):
        case = load_case(folder)
        async with api.pool.connection() as conn, conn.transaction():
            await add_environment(
                conn,
                api.acme.id,
                name,
                adapter="replay",
                config={"folder": str(folder)},
                inventory=case.inventory,
            )


async def test_demo_pair_returns_only_verified_real_incident_ids(api: Api, tmp_path: Path) -> None:
    failure, unreachable = folders(tmp_path)
    await environments(api, failure, unreachable)
    settings = api.settings.model_copy(update={"poll_seconds": 0.02, "lease_seconds": 5})
    worker = Worker(settings, name="demo")
    working = asyncio.create_task(worker.run())
    try:
        pair = await replay_pair(
            api.client,
            failure_environment="failure",
            failure_folder=failure,
            unreachable_environment="unreachable",
            unreachable_folder=unreachable,
            api_key=api.acme.keys["commander"],
            run_id="demo-test",
            timeout_seconds=20,
        )
    finally:
        worker.stop()
        await working

    assert pair.failure_incident_id != pair.unreachable_incident_id
    assert pair.json() == {
        "run_id": "demo-test",
        "paymentFailure": str(pair.failure_incident_id),
        "paymentUnreachable": str(pair.unreachable_incident_id),
        "failure_service": "payment",
        "unreachable_service": "payment",
        "failure_mode": "application_error",
        "unreachable_mode": "connectivity",
    }


async def test_demo_pair_refuses_to_mislabel_the_wrong_recordings(api: Api, tmp_path: Path) -> None:
    failure, unreachable = folders(tmp_path)
    await environments(api, failure, unreachable)
    settings = api.settings.model_copy(update={"poll_seconds": 0.02, "lease_seconds": 5})
    worker = Worker(settings, name="demo")
    working = asyncio.create_task(worker.run())
    try:
        with pytest.raises(DemoError, match="expected 'application_error'"):
            await replay_pair(
                api.client,
                failure_environment="unreachable",
                failure_folder=unreachable,
                unreachable_environment="failure",
                unreachable_folder=failure,
                api_key=api.acme.keys["commander"],
                run_id="wrong-pair",
                timeout_seconds=20,
            )
    finally:
        worker.stop()
        await working
