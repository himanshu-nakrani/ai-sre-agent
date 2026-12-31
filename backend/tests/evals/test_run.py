"""Baseline 1 end to end on a synthetic case, and what a prediction may contain."""

import asyncio
import json
from pathlib import Path

import polars as pl
import pytest

from sre_agent.evals import run
from sre_agent.evals.arms import ArmContext
from sre_agent.evals.export import export_split
from sre_agent.evals.guard import Guard, LockedSplitError
from sre_agent.evals.predictions import Prediction, read_predictions
from sre_agent.evals.run import run_split
from sre_agent.evals.split import cases
from tests.builders import log, logs, metrics, span, spans
from tests.evals import archive
from tests.evals.conftest import save
from tests.telemetry.cases import write_case


def slow_cart(folder: Path) -> Path:
    """web calls cart; from the onset on, cart is busy and the call takes longer."""
    points, calls = [], []
    for t in range(0, 40 * 60, 10):
        bad = t >= 30 * 60
        points += [(t, "cart", "cpu", 90.0 if bad else 5.0), (t, "web", "cpu", 5.0)]
        points += [(t, "web", "latency", 400.0 if bad else 50.0)]
    for i in range(800):
        t = i * 3
        ms = 300 if t >= 30 * 60 else 5
        calls += [
            span(f"t{i}", "a", "web", at=t, ms=ms + 20),
            span(f"t{i}", "b", "web", parent="a", kind="client", peer="cart", at=t, ms=ms + 10),
            span(f"t{i}", "c", "cart", parent="b", at=t, ms=ms),
        ]
    lines = [log(s, "ok", at=t) for t in range(0, 40 * 60, 30) for s in ("web", "cart")]
    return write_case(folder, metrics=metrics(*points), spans=spans(*calls), logs=logs(*lines))


async def test_baseline_one_names_the_service_without_ever_seeing_a_label(tmp_path: Path) -> None:
    for name in ("case_a", "case_b"):
        slow_cart(tmp_path / "blind" / "dev" / name)
    path = await run_split("deviation", "dev", tmp_path, guard=Guard(tmp_path))
    found = read_predictions(path)
    assert [p.case_id for p in found] == ["case_a", "case_b"]
    for p in found:
        assert (p.state, p.suspected_service, p.arm) == ("complete", "cart", "deviation")
        assert p.tool_calls == 4
        assert [(call.tool, call.round) for call in p.trajectory] == [
            ("metric_window", 1),
            ("trace_sample", 1),
            ("search_logs", 1),
            ("list_changes", 1),
        ]
        assert p.failed_sources == []
        assert p.cost_usd == 0
    assert not (tmp_path / "sealed").exists(), "running never opens the key"


async def test_baseline_one_abstains_only_when_nothing_deviates(tmp_path: Path) -> None:
    write_case(
        tmp_path / "blind" / "dev" / "case_a",
        metrics=metrics(*[(t, "cart", "cpu", 5.0) for t in range(0, 2400, 10)]),
    )
    [p] = read_predictions(await run_split("deviation", "dev", tmp_path, guard=Guard(tmp_path)))
    assert (p.state, p.suspected_service) == ("insufficient_evidence", None)
    assert p.failed_sources == ["search_logs", "trace_sample"]


@pytest.mark.parametrize(
    ("file", "tool"), [("metrics", "metric_window"), ("spans", "trace_sample"), ("logs", "search_logs")]
)
async def test_a_source_that_is_there_but_empty_is_a_missing_one(
    tmp_path: Path, file: str, tool: str
) -> None:
    """The product says so (DECISIONS 5.1), and the baseline is held to the same rule."""
    data = slow_cart(tmp_path / "blind" / "dev" / "case_a") / f"{file}.parquet"
    pl.read_parquet(data).clear().write_parquet(data)
    [p] = read_predictions(await run_split("deviation", "dev", tmp_path, guard=Guard(tmp_path)))
    assert p.failed_sources == [tool]


async def test_a_wrong_key_does_not_change_an_answer(tmp_path: Path) -> None:
    slow_cart(tmp_path / "blind" / "dev" / "case_a")
    (tmp_path / "sealed").mkdir()
    wrong = {"split": "dev", "cases": {"case_a": {"service": "web", "fault": "x"}}}
    (tmp_path / "sealed" / "dev.json").write_text(json.dumps(wrong))
    [p] = read_predictions(await run_split("deviation", "dev", tmp_path, guard=Guard(tmp_path)))
    assert p.suspected_service == "cart"


async def test_a_crash_is_a_miss_that_took_as_long_as_it_took(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fragile(context: ArmContext) -> Prediction:
        if context.case_id == "case_a":
            await asyncio.sleep(0.2)
            raise RuntimeError("the text may say anything")
        return await run.deviation(context)

    monkeypatch.setattr(run, "ARMS", {"fragile": fragile})
    for name in ("case_a", "case_b"):
        slow_cart(tmp_path / "blind" / "dev" / name)
    crashed, fine = read_predictions(await run_split("fragile", "dev", tmp_path, guard=Guard(tmp_path)))
    assert (crashed.case_id, crashed.arm, crashed.state) == ("case_a", "fragile", "failed")
    assert (crashed.suspected_service, crashed.error) == (None, "RuntimeError")
    assert 200 <= crashed.wall_ms < 5000
    assert (fine.case_id, fine.suspected_service) == ("case_b", "cart")


# --- the locked split --------------------------------------------------------


def frozen(repo: Path) -> Guard:
    guard = Guard(repo)
    guard.freeze("v1", models={})
    return guard


def exported(tmp_path: Path, guard: Guard) -> Path:
    """Sixty locked cases of made-up telemetry."""
    source = archive.build(tmp_path / "a.zip", refs=cases("locked"))
    export_split(source, tmp_path / "data", "locked", guard=guard, expected_md5=None)
    return tmp_path / "data"


async def test_a_locked_run_asks_the_guard_first(tmp_path: Path, repo: Path) -> None:
    slow_cart(tmp_path / "blind" / "locked" / "case_a")
    with pytest.raises(LockedSplitError, match="not frozen"):
        await run_split("deviation", "locked", tmp_path, guard=Guard(repo))
    assert not (tmp_path / "runs").exists()


async def test_a_locked_run_covers_the_whole_split_and_is_in_the_ledger(tmp_path: Path, repo: Path) -> None:
    guard = frozen(repo)
    data = exported(tmp_path, guard)
    found = read_predictions(await run_split("deviation", "locked", data, guard=guard))
    assert {p.case_id for p in found} == {ref.case_id for ref in cases("locked")}
    [entry] = guard.locked_runs({found[0].run_id})
    assert (entry["arm"], entry["outcome"]) == ("deviation", "finished 60 cases")


@pytest.mark.parametrize("damage", ["no export", "one case less", "one case more", "nothing left"])
async def test_the_one_locked_run_is_not_spent_on_half_an_export(
    tmp_path: Path, repo: Path, damage: str
) -> None:
    guard = frozen(repo)
    data = tmp_path / "data" if damage == "no export" else exported(tmp_path, guard)
    folders = sorted((data / "blind" / "locked").glob("case_*"))
    if damage == "one case more":
        folders[0].joinpath("../case_x").resolve().mkdir()
    for folder in {"one case less": folders[:1], "nothing left": folders}.get(damage, []):
        folder.rename(tmp_path / f"moved-{folder.name}")
    with pytest.raises(LockedSplitError, match="export"):
        await run_split("deviation", "locked", data, guard=guard)
    assert guard.locked_runs(set()) == []


async def test_an_export_by_other_code_is_not_what_was_frozen(tmp_path: Path, repo: Path) -> None:
    data = exported(tmp_path, frozen(repo))
    (repo / "backend/src/sre_agent/domain/ranking.py").write_text("WEIGHTS = 2\n")
    save(repo)
    guard = frozen(repo)
    with pytest.raises(LockedSplitError, match="export"):
        await run_split("deviation", "locked", data, guard=guard)
    assert guard.locked_runs(set()) == []
    exported(tmp_path, guard)
    await run_split("deviation", "locked", data, guard=guard)
