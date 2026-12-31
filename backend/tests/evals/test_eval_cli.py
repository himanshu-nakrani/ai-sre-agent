"""Eval CLI wiring with fake models, mocked HTTP, and disposable guard repositories."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from sre_agent import cli
from sre_agent.evals.guard import Guard
from sre_agent.evals.latency import LatencyReport, LatencyResult
from tests.telemetry.cases import write_case

MODEL_ENV = (
    "SRE_MODEL_ID",
    "SRE_MODEL_REVISION",
    "SRE_MODEL_API_KEY",
    "SRE_MODEL_BASE_URL",
    "SRE_MODEL_INPUT_COST_PER_MILLION",
    "SRE_MODEL_OUTPUT_COST_PER_MILLION",
)


def clear_model(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in MODEL_ENV:
        monkeypatch.delenv(name, raising=False)


def configure_model(monkeypatch: pytest.MonkeyPatch, base_url: str | None = None) -> None:
    clear_model(monkeypatch)
    monkeypatch.setenv("SRE_MODEL_ID", "fake-model")
    monkeypatch.setenv("SRE_MODEL_REVISION", "fake-revision-1")
    monkeypatch.setenv("SRE_MODEL_API_KEY", "model-secret")
    monkeypatch.setenv("SRE_MODEL_INPUT_COST_PER_MILLION", "0.01")
    monkeypatch.setenv("SRE_MODEL_OUTPUT_COST_PER_MILLION", "0.02")
    if base_url is not None:
        monkeypatch.setenv("SRE_MODEL_BASE_URL", base_url)


class OpenedClient:
    model_id = "fake-model"
    model_revision = "fake-revision-1"
    gateway_identity = "https://api.anthropic.com"


def capture_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    async def fake_run(
        arm: str,
        split: str,
        data_dir: Path,
        *,
        guard: Guard,
        reason: str | None = None,
        model: Any = None,
        model_settings: Any = None,
        database_url: str | None = None,
        concurrency: int = 1,
    ) -> Path:
        captured.update(
            arm=arm,
            split=split,
            data_dir=data_dir,
            reason=reason,
            model=model,
            model_settings=model_settings,
            database_url=database_url,
            concurrency=concurrency,
        )
        return tmp_path / "predictions.jsonl"

    monkeypatch.setattr(cli, "run_split", fake_run)
    return captured


def test_single_model_run_loads_model_settings_without_a_dsn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_model(monkeypatch)
    monkeypatch.delenv("SRE_DATABASE_URL", raising=False)
    client = OpenedClient()
    monkeypatch.setattr(cli, "open_model", lambda settings: client)
    captured = capture_run(monkeypatch, tmp_path)

    status = cli.main(
        ["eval", "run", "--arm", "single_model", "--data", str(tmp_path), "--concurrency", "3"]
    )

    said = capsys.readouterr()
    assert status == 0
    assert said.err == ""
    assert captured["model"] is client
    assert captured["model_settings"].model_revision == "fake-revision-1"
    assert captured["database_url"] is None
    assert captured["concurrency"] == 3


def test_deviation_run_neither_loads_a_model_nor_needs_a_dsn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear_model(monkeypatch)
    monkeypatch.delenv("SRE_DATABASE_URL", raising=False)
    monkeypatch.setattr(cli, "open_model", lambda settings: pytest.fail("deviation opened a model"))
    captured = capture_run(monkeypatch, tmp_path)

    assert cli.main(["eval", "run", "--arm", "deviation", "--data", str(tmp_path)]) == 0
    assert captured["model"] is None
    assert captured["model_settings"] is None
    assert captured["database_url"] is None
    assert captured["concurrency"] == 1


@pytest.mark.parametrize("use_argument", [False, True])
def test_agent_run_accepts_database_url_from_argument_or_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_argument: bool
) -> None:
    configure_model(monkeypatch)
    client = OpenedClient()
    monkeypatch.setattr(cli, "open_model", lambda settings: client)
    captured = capture_run(monkeypatch, tmp_path)
    url = "postgresql://eval:secret@localhost/eval"
    monkeypatch.delenv("SRE_DATABASE_URL", raising=False)
    command = ["eval", "run", "--arm", "agent", "--data", str(tmp_path)]
    if use_argument:
        command += ["--database-url", url]
    else:
        monkeypatch.setenv("SRE_DATABASE_URL", url)

    assert cli.main(command) == 0
    assert captured["model"] is client
    assert captured["model_settings"].model_revision == "fake-revision-1"
    assert captured["database_url"] == url


@pytest.mark.parametrize("configured", [False, True])
def test_freeze_records_the_exact_configured_model_map(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], configured: bool
) -> None:
    endpoint = "https://gateway.example.test/v1/gateway-secret"
    if configured:
        configure_model(monkeypatch, endpoint)
    else:
        clear_model(monkeypatch)
    captured: dict[str, Any] = {}

    class FakeGuard:
        def freeze(self, note: str, *, models: dict[str, str]) -> dict[str, str]:
            captured.update(note=note, models=models)
            return {"fingerprint": "f" * 40, "commit": "c" * 40}

    monkeypatch.setattr(cli, "Guard", FakeGuard)
    assert cli.main(["eval", "freeze", "--note", "settled"]) == 0
    assert captured["note"] == "settled"
    if not configured:
        assert captured["models"] == {}
    else:
        models = captured["models"]
        assert set(models) == {"planner", "synthesis", "reviewer"}
        assert len(set(models.values())) == 1
        identity = json.loads(models["planner"])
        assert identity[:3] == ["fake-model", "fake-revision-1", "https://gateway.example.test"]
        assert identity[3] == hashlib.sha256(endpoint.encode()).hexdigest()[:12]
    said = capsys.readouterr()
    assert "model-secret" not in said.out
    assert "gateway-secret" not in said.out + json.dumps(captured)


class RecordingGuard:
    def __init__(self) -> None:
        self.events: list[str] = []
        self.opened: dict[str, Any] = {}
        self.closed: tuple[str, str] | None = None

    def require(self, split: str, *, models: dict[str, str] | None = None) -> None:
        self.events.append("require")
        self.opened["require_models"] = models

    def open_run(
        self, split: str, arm: str, *, models: dict[str, str], reason: str | None = None
    ) -> str:
        self.events.append("open")
        self.opened.update(split=split, arm=arm, models=models, reason=reason)
        return "run-123"

    def close_run(self, run_id: str, outcome: str) -> None:
        self.events.append("close")
        self.closed = (run_id, outcome)


def test_latency_cli_loads_blind_alerts_guards_measurement_and_writes_safe_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clear_model(monkeypatch)
    write_case(tmp_path / "blind" / "dev" / "case_a")
    monkeypatch.setenv("SRE_API_KEY", "api-secret")
    guard = RecordingGuard()
    monkeypatch.setattr(cli, "Guard", lambda: guard)
    http: dict[str, Any] = {}
    measured: dict[str, Any] = {}
    incident_id = UUID("12345678-1234-5678-1234-567812345678")

    class Client:
        def __init__(self, **kwargs: Any) -> None:
            http.update(kwargs)

        async def __aenter__(self) -> Client:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

    async def measure(client: Any, **kwargs: Any) -> LatencyReport:
        guard.events.append("measure")
        measured.update(kwargs)
        return LatencyReport(
            run_id=kwargs["run_id"],
            concurrency=kwargs["concurrency"],
            results=(
                LatencyResult("case_a", incident_id, 123, True, "succeeded", True, True),
            ),
        )

    monkeypatch.setattr(cli.httpx, "AsyncClient", Client)
    monkeypatch.setattr(cli, "measure_latency", measure)
    out = tmp_path / "artifact.json"
    status = cli.main(
        [
            "eval",
            "latency",
            "--data",
            str(tmp_path),
            "--environment",
            "shop",
            "--base-url",
            "http://example.test",
            "--concurrency",
            "2",
            "--timeout-seconds",
            "7",
            "--out",
            str(out),
        ]
    )

    said = capsys.readouterr()
    assert status == 0
    assert said.err == ""
    assert http == {"base_url": "http://example.test", "timeout": 7.0}
    assert measured["environment"] == "shop"
    assert measured["api_key"] == "api-secret"
    assert measured["run_id"] == "run-123"
    assert measured["concurrency"] == 2
    assert measured["timeout_seconds"] == 7.0
    assert [case.case_id for case in measured["alerts"]] == ["case_a"]
    assert guard.opened["arm"] == "latency"
    assert guard.opened["models"] == {}
    assert guard.events.index("open") < guard.events.index("measure") < guard.events.index("close")
    assert guard.closed == ("run-123", "finished 1 cases")
    artifact = json.loads(out.read_text())
    assert artifact["run_id"] == "run-123"
    assert artifact["concurrency"] == 2
    assert artifact["p95_ms"] == 123
    assert artifact["counts"] == {
        "submitted": 1,
        "accepted": 1,
        "succeeded": 1,
        "failed": 0,
        "not_attempted": 0,
        "intake_failed": 0,
    }
    assert artifact["gate_status"] == "not_evaluated"
    assert artifact["results"][0]["attempted"] is True
    assert artifact["results"][0]["accepted"] is True
    assert artifact["results"][0]["incident_id"] == str(incident_id)
    assert "api-secret" not in out.read_text() + said.out + said.err
    assert "p95 covers successful accepted-to-report durations only" in said.out
    assert f"wrote {out}" in said.out
    assert not (tmp_path / "sealed").exists()


def test_latency_locked_guards_refuse_before_any_measurement(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SRE_API_KEY", "api-secret")
    monkeypatch.setattr(cli, "Guard", lambda: Guard(repo))
    calls = 0

    async def measure(*args: Any, **kwargs: Any) -> LatencyReport:
        nonlocal calls
        calls += 1
        raise AssertionError("measurement must not start")

    monkeypatch.setattr(cli, "measure_latency", measure)
    command = [
        "eval",
        "latency",
        "--split",
        "locked",
        "--data",
        str(tmp_path),
        "--environment",
        "shop",
    ]
    clear_model(monkeypatch)
    assert cli.main(command) == 1
    assert "not frozen" in capsys.readouterr().err

    Guard(repo).freeze("v1", models={})
    configure_model(monkeypatch)
    assert cli.main(command) == 1
    assert "freeze is for models" in capsys.readouterr().err

    clear_model(monkeypatch)
    assert cli.main(command) == 1
    assert "export is incomplete" in capsys.readouterr().err
    assert calls == 0
    assert Guard(repo).locked_runs(set()) == []


def test_latency_requires_env_key_and_bounded_concurrency_before_opening_a_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clear_model(monkeypatch)
    monkeypatch.delenv("SRE_API_KEY", raising=False)
    monkeypatch.setattr(cli, "Guard", lambda: pytest.fail("guard opened without an API key"))
    command = ["eval", "latency", "--data", str(tmp_path), "--environment", "shop"]
    assert cli.main(command) == 1
    assert "SRE_API_KEY" in capsys.readouterr().err

    monkeypatch.setenv("SRE_API_KEY", "api-secret")
    assert cli.main([*command, "--concurrency", "21"]) == 1
    assert "between 1 and 20" in capsys.readouterr().err
