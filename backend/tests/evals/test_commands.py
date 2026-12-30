"""The evaluation as a person runs it: freeze, export, run, score."""

import json
from collections.abc import Callable
from functools import partial
from pathlib import Path

import pytest

from sre_agent import cli
from sre_agent.evals.export import export_split
from sre_agent.evals.guard import Guard
from sre_agent.evals.split import cases
from tests.evals import archive
from tests.evals.conftest import save

Command = Callable[..., tuple[int, str, str]]


@pytest.fixture
def evals(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Command:
    """Runs ``sre-agent eval ...`` on a stand-in repository and archive. Returns status, output and errors."""
    monkeypatch.setattr(cli, "Guard", lambda: Guard(repo))
    monkeypatch.setattr(cli, "export_split", partial(export_split, expected_md5=None))
    source = archive.build(tmp_path / "RE2-OB.zip")

    def run(command: str, *words: str) -> tuple[int, str, str]:
        where = [] if command == "freeze" else ["--data", str(tmp_path / "data")]
        if command == "export":
            where += ["--archive", str(source)]
        status = cli.main(["eval", command, *words, *where])
        said = capsys.readouterr()
        return status, said.out, said.err

    return run


LOCKED = ("--split", "locked")
BASELINE = ("--arm", "deviation")


@pytest.mark.parametrize("command", [("export",), ("run", *BASELINE), ("score", *BASELINE)])
def test_nothing_touches_the_locked_split_before_a_freeze(
    evals: Command, tmp_path: Path, command: tuple[str, ...]
) -> None:
    assert evals(*command, *LOCKED) == (
        1,
        "",
        "error: the code is not frozen: run `sre-agent eval freeze` first\n",
    )
    assert not (tmp_path / "data").exists()


def test_the_locked_split_from_the_freeze_to_the_score(evals: Command, repo: Path) -> None:
    status, said, _ = evals("freeze", "--note", "settled on dev")
    assert status == 0
    assert Guard(repo).fingerprint()[:12] in said
    assert json.loads((repo / "evals" / "freeze.json").read_text())["note"] == "settled on dev"

    assert evals("export", *LOCKED)[0] == 0
    assert evals("run", *BASELINE, *LOCKED)[0] == 0
    status, said, _ = evals("score", *BASELINE, *LOCKED)
    assert status == 0
    assert "| deviation | 0/60 (0%) |" in said
    [run] = [line for line in said.splitlines() if line.startswith("- ")]
    assert "deviation" in run
    assert "finished 60 cases" in run

    status, _, problem = evals("run", *BASELINE, *LOCKED)
    assert status == 1
    assert "needs a reason" in problem
    assert evals("run", *BASELINE, *LOCKED, "--reason", "the laptop fell asleep")[0] == 0
    said = evals("score", *BASELINE, *LOCKED)[1]
    first, second = [line for line in said.splitlines() if line.startswith("- ")]
    assert "reason" not in first
    assert "the laptop fell asleep" in second


def test_a_locked_result_of_older_code_is_not_scored(evals: Command, repo: Path, tmp_path: Path) -> None:
    evals("freeze", "--note", "v1")
    evals("export", *LOCKED)
    evals("run", *BASELINE, *LOCKED)
    (repo / "backend/src/sre_agent/domain/ranking.py").write_text("WEIGHTS = 2\n")
    save(repo)
    evals("freeze", "--note", "v2")
    (tmp_path / "data" / "sealed" / "locked.json").unlink()
    status, said, problem = evals("score", *BASELINE, *LOCKED)
    assert (status, said) == (1, "")
    assert "not in this ledger" in problem, "and the key was not even opened"


def test_dev_needs_no_ceremony(evals: Command, repo: Path) -> None:
    assert evals("run", *BASELINE)[2] == "error: no exported dev cases: run `sre-agent eval export` first\n"
    assert evals("export")[0] == 0
    assert evals("run", *BASELINE)[0] == 0
    status, said, _ = evals("score", *BASELINE)
    assert status == 0
    assert "| deviation | 0/30 (0%) |" in said
    assert "deviation missed " in said
    assert "Runs on the locked split" not in said
    assert not (repo / "evals").exists()


def test_a_run_that_does_not_cover_the_split_is_an_error_not_a_traceback(
    evals: Command, tmp_path: Path
) -> None:
    evals("export")
    evals("run", *BASELINE)
    [run] = (tmp_path / "data/runs/dev/deviation").iterdir()
    run.write_text("".join(run.read_text().splitlines(keepends=True)[1:]))
    status, said, problem = evals("score", *BASELINE)
    assert (status, said) == (1, "")
    assert problem.startswith("error: no prediction for: case_")


def test_an_archive_that_cannot_be_read_is_an_error_not_a_traceback(evals: Command, tmp_path: Path) -> None:
    archive.build(tmp_path / "RE2-OB.zip", refs=cases("dev")[1:])
    status, said, problem = evals("export")
    assert (status, said) == (1, "")
    assert problem.startswith("error: no key written, these files cannot be read: case_")
