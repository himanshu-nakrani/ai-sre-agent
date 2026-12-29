"""SPEC §11.2: the locked set runs once, against code that was frozen first."""

import json
from pathlib import Path

import pytest

from sre_agent.evals.guard import Guard, LockedSplitError

MODELS = {"planner": "m-1", "synthesis": "m-1", "reviewer": "m-2"}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    source = tmp_path / "backend" / "src" / "sre_agent" / "domain"
    source.mkdir(parents=True)
    (source / "ranking.py").write_text("WEIGHTS = 1\n")
    (source.parent / "prompts").mkdir()
    (source.parent / "prompts" / "plan.md").write_text("Plan.\n")
    (tmp_path / "backend" / "uv.lock").write_text("lock\n")
    return tmp_path


def test_dev_never_needs_a_freeze(repo: Path) -> None:
    Guard(repo).require("dev")


def test_locked_is_refused_until_the_code_is_frozen(repo: Path) -> None:
    guard = Guard(repo)
    with pytest.raises(LockedSplitError, match="not frozen"):
        guard.require("locked")
    guard.freeze("weights and prompts fixed on dev", models=MODELS)
    guard.require("locked", models=MODELS)


@pytest.mark.parametrize(
    "path",
    ["src/sre_agent/domain/ranking.py", "src/sre_agent/prompts/plan.md", "uv.lock", "src/sre_agent/new.py"],
)
def test_any_change_after_the_freeze_locks_it_again(repo: Path, path: str) -> None:
    guard = Guard(repo)
    guard.freeze("v1", models=MODELS)
    (repo / "backend" / path).write_text("changed\n")
    with pytest.raises(LockedSplitError, match="changed since the freeze"):
        guard.require("locked", models=MODELS)


def test_another_model_locks_it_again(repo: Path) -> None:
    guard = Guard(repo)
    guard.freeze("v1", models=MODELS)
    with pytest.raises(LockedSplitError, match="model"):
        guard.require("locked", models={**MODELS, "reviewer": "m-3"})


def test_caches_do_not_change_the_fingerprint(repo: Path) -> None:
    guard = Guard(repo)
    before = guard.fingerprint()
    cache = repo / "backend" / "src" / "sre_agent" / "__pycache__"
    cache.mkdir()
    (cache / "x.pyc").write_bytes(b"1")
    assert guard.fingerprint() == before


def test_a_locked_run_is_in_the_ledger_before_it_starts(repo: Path) -> None:
    guard = Guard(repo)
    guard.freeze("v1", models=MODELS)
    run = guard.open_run("locked", "agent", models=MODELS)
    [line] = (repo / "evals" / "ledger.jsonl").read_text().splitlines()
    opened = json.loads(line)
    assert (opened["run_id"], opened["arm"], opened["fingerprint"]) == (run, "agent", guard.fingerprint())
    guard.close_run(run, "finished")
    assert json.loads((repo / "evals" / "ledger.jsonl").read_text().splitlines()[1])["outcome"] == "finished"


def test_a_second_locked_run_of_an_arm_needs_a_recorded_reason(repo: Path) -> None:
    guard = Guard(repo)
    guard.freeze("v1", models=MODELS)
    guard.open_run("locked", "agent", models=MODELS)
    with pytest.raises(LockedSplitError, match="already"):
        guard.open_run("locked", "agent", models=MODELS)
    guard.open_run("locked", "deviation", models=MODELS)
    guard.open_run("locked", "agent", models=MODELS, reason="the first run lost its network")
    lines = [json.loads(line) for line in (repo / "evals" / "ledger.jsonl").read_text().splitlines()]
    assert lines[-1]["reason"] == "the first run lost its network"


def test_dev_runs_leave_the_ledger_alone(repo: Path) -> None:
    guard = Guard(repo)
    guard.close_run(guard.open_run("dev", "agent"), "finished")
    assert not (repo / "evals" / "ledger.jsonl").exists()
