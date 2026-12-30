"""SPEC §11.2: the locked set runs once, against code that was frozen first."""

import json
from pathlib import Path

import pytest

from sre_agent.evals.guard import Guard, LockedSplitError
from tests.evals.conftest import save

MODELS = {"planner": "m-1", "synthesis": "m-1", "reviewer": "m-2"}
RANKING = "src/sre_agent/domain/ranking.py"


def retune(repo: Path, weights: str) -> Guard:
    """Change the source after the freeze, commit it and freeze again."""
    (repo / "backend" / RANKING).write_text(f"WEIGHTS = {weights}\n")
    save(repo)
    guard = Guard(repo)
    guard.freeze(f"weights {weights}", models=MODELS)
    return guard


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
    [RANKING, "src/sre_agent/prompts/plan.md", "uv.lock", "src/sre_agent/new.py"],
)
def test_any_change_after_the_freeze_locks_it_again(repo: Path, path: str) -> None:
    guard = Guard(repo)
    guard.freeze("v1", models=MODELS)
    (repo / "backend" / path).write_text("changed\n")
    with pytest.raises(LockedSplitError, match="changed since the freeze"):
        guard.require("locked", models=MODELS)


@pytest.mark.parametrize("path", [RANKING, "uv.lock", "src/sre_agent/prompts/forgotten.md"])
def test_uncommitted_source_cannot_be_frozen(repo: Path, path: str) -> None:
    (repo / "backend" / path).write_text("changed\n")
    with pytest.raises(LockedSplitError, match="commit"):
        Guard(repo).freeze("v1", models=MODELS)
    assert not (repo / "evals").exists()


def test_a_freeze_needs_git_to_say_what_is_committed(repo: Path) -> None:
    (repo / ".git").rename(repo / "elsewhere")
    with pytest.raises(LockedSplitError, match="git"):
        Guard(repo).freeze("v1", models=MODELS)
    assert not (repo / "evals").exists()


def test_a_freeze_says_which_commit_it_is_about(repo: Path) -> None:
    guard = Guard(repo)
    record = guard.freeze("v1", models=MODELS)
    assert record == json.loads((repo / "evals" / "freeze.json").read_text())
    assert (record["note"], record["models"]) == ("v1", MODELS)
    assert record["fingerprint"] == guard.fingerprint()
    assert len(record["commit"]) == 40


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


def test_a_locked_run_needs_the_freeze(repo: Path) -> None:
    guard = Guard(repo)
    with pytest.raises(LockedSplitError, match="not frozen"):
        guard.open_run("locked", "agent", models=MODELS)
    assert not (repo / "evals").exists()


@pytest.mark.parametrize("reason", [None, "", "  \n"])
def test_a_second_locked_run_of_an_arm_needs_a_recorded_reason(repo: Path, reason: str | None) -> None:
    guard = Guard(repo)
    guard.freeze("v1", models=MODELS)
    guard.open_run("locked", "agent", models=MODELS)
    with pytest.raises(LockedSplitError, match="reason"):
        guard.open_run("locked", "agent", models=MODELS, reason=reason)
    guard.open_run("locked", "deviation", models=MODELS)
    guard.open_run("locked", "agent", models=MODELS, reason="the first run lost its network")
    lines = [json.loads(line) for line in (repo / "evals" / "ledger.jsonl").read_text().splitlines()]
    assert lines[-1]["reason"] == "the first run lost its network"


def test_code_that_changed_after_any_locked_run_needs_a_recorded_reason(repo: Path) -> None:
    """Whoever has seen one arm's locked result and then changes something is no longer blind."""
    first = Guard(repo)
    first.freeze("v1", models=MODELS)
    first.open_run("locked", "deviation", models=MODELS)
    second = retune(repo, "2")
    with pytest.raises(LockedSplitError, match="reason"):
        second.open_run("locked", "agent", models=MODELS)
    second.open_run("locked", "agent", models=MODELS, reason="a crash was fixed")


def test_only_runs_of_the_frozen_code_may_be_scored(repo: Path) -> None:
    first = Guard(repo)
    first.freeze("v1", models=MODELS)
    old = first.open_run("locked", "deviation", models=MODELS)
    first.close_run(old, "finished 60 cases")
    second = retune(repo, "2")
    new = second.open_run("locked", "agent", models=MODELS, reason="new weights")
    for run in (old, "a-run-from-another-checkout"):
        with pytest.raises(LockedSplitError, match=run):
            second.locked_runs({new, run})
    assert [(r["run_id"], r["reason"], r["outcome"]) for r in second.locked_runs({new})] == [
        (old, None, "finished 60 cases"),
        (new, "new weights", None),
    ], "a score comes with every locked run there was, those that never finished too"


def test_dev_runs_leave_the_ledger_alone(repo: Path) -> None:
    guard = Guard(repo)
    guard.close_run(guard.open_run("dev", "agent"), "finished")
    assert not (repo / "evals" / "ledger.jsonl").exists()
