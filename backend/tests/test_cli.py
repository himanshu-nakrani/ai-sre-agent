"""The commands an operator runs, and the product run with them: an alert goes in, a report comes out."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import psycopg
import pytest
from mcp import Client, StdioServerParameters
from psycopg.rows import dict_row

from sre_agent import cli
from sre_agent.cli import main
from sre_agent.domain.windows import WindowSpec
from sre_agent.evals.demo import DemoError, DemoPair
from sre_agent.telemetry.replay import load_case
from sre_agent.tools.service import TOOLS, ToolService
from tests.shop import write_shop
from tests.telemetry.cases import ONSET


@pytest.fixture
def shop(tmp_path: Path) -> Path:
    return write_shop(tmp_path / "case")


@pytest.fixture
def database(dsn: str, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("SRE_DATABASE_URL", dsn)
    return dsn


def rows(dsn: str, query: str) -> list[dict[str, Any]]:
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        return conn.execute(query).fetchall()  # type: ignore[call-overload]


def adding(shop: Path, **changes: str) -> list[str]:
    options = {
        "tenant": "acme",
        "name": "shop",
        "adapter": "replay",
        "config": json.dumps({"folder": str(shop)}),
        "inventory": str(shop / "case.json"),
    } | changes
    return ["environment", "add", *(word for key, value in options.items() for word in (f"--{key}", value))]


def test_migrate_says_what_it_applied(
    empty_dsn: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SRE_DATABASE_URL", empty_dsn)
    assert main(["migrate"]) == 0
    assert capsys.readouterr().out == "applied 0001_init, 0002_reviews, 0003_model_and_audit\n"
    assert main(["migrate"]) == 0
    assert capsys.readouterr().out == "the database is up to date\n"


@pytest.mark.parametrize("command", [["migrate"], ["worker"], ["api"], ["tenant", "create", "acme"]])
def test_a_command_without_a_database_says_which_variable_is_missing(
    command: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("SRE_DATABASE_URL", raising=False)
    assert main(command) == 1
    assert "SRE_DATABASE_URL" in capsys.readouterr().err


@pytest.mark.parametrize("url", ["postgresql://me:hunter2@[bad/db", "host=here hunter2", "me:hunter2@here"])
def test_a_mistyped_database_url_is_never_repeated(
    url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SRE_DATABASE_URL", url)
    assert main(["migrate"]) == 1
    said = capsys.readouterr()
    assert "SRE_DATABASE_URL" in said.err
    assert "hunter2" not in said.err + said.out


def test_a_database_that_is_down_is_an_error_not_a_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SRE_DATABASE_URL", "postgresql://me:hunter2@127.0.0.1:1/db")
    assert main(["tenant", "create", "acme"]) == 1
    said = capsys.readouterr().err
    assert said.startswith("error: ")
    assert "hunter2" not in said


def test_a_database_without_a_schema_says_what_to_run(
    empty_dsn: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SRE_DATABASE_URL", empty_dsn)
    assert main(["tenant", "create", "acme"]) == 1
    assert "sre-agent migrate" in capsys.readouterr().err


def test_a_tenant_is_created_once(database: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["tenant", "create", "acme"]) == 0
    assert main(["tenant", "create", "acme"]) == 1
    assert capsys.readouterr().err == "error: there is already a tenant 'acme'\n"
    assert [row["name"] for row in rows(database, "SELECT name FROM tenants")] == ["acme"]


def test_a_new_key_is_all_that_is_printed_so_a_script_can_use_it(
    database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    main(["tenant", "create", "acme"])
    capsys.readouterr()
    issue = ["key", "issue", "--tenant", "acme", "--actor", "pager", "--role", "source"]
    assert main([*issue, "--days", "7"]) == 0
    said = capsys.readouterr()
    _, prefix, _ = said.out.strip().split("_", 2)
    assert said.out.count("\n") == 1
    assert "shown only once" in said.err
    [key] = rows(database, "SELECT *, expires_at - now() AS remaining FROM api_keys")
    assert (key["prefix"], key["actor"], key["role"]) == (prefix, "pager", "source")
    assert 6.9 < key["remaining"].total_seconds() / 86400 < 7.1

    assert main(["key", "revoke", prefix]) == 0
    assert rows(database, "SELECT revoked_at FROM api_keys")[0]["revoked_at"] is not None
    assert main(["key", "revoke", prefix]) == 1, "it was revoked already"


def test_a_key_needs_a_tenant_that_exists(database: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["key", "issue", "--tenant", "nobody", "--actor", "a", "--role", "viewer"]) == 1
    assert capsys.readouterr().err == "error: there is no tenant 'nobody'\n"


def test_an_environment_is_stored_with_its_services_and_checked_settings(
    database: str, shop: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    main(["tenant", "create", "acme"])
    monkeypatch.chdir(shop.parent)
    assert main(adding(shop, config='{"folder": "case"}')) == 0
    assert capsys.readouterr().out.endswith("added 'shop' with 3 services\n")
    [stored] = rows(database, "SELECT * FROM environments")
    assert (stored["adapter"], stored["config"]) == ("replay", {"folder": str(shop.resolve())}), (
        "a worker started elsewhere must find the same folder"
    )
    services = rows(database, "SELECT name FROM services ORDER BY name")
    assert [row["name"] for row in services] == ["cart", "payment", "web"]

    assert main(adding(shop)) == 1
    assert capsys.readouterr().err == "error: 'acme' already has an environment 'shop'\n"


@pytest.mark.parametrize(
    ("changes", "complaint"),
    [
        ({"tenant": "nobody"}, "there is no tenant 'nobody'"),
        ({"adapter": "telepathy"}, "there is no adapter 'telepathy'"),
        ({"config": "{"}, "--config is not JSON"),
        ({"config": "[]"}, "--config must be a JSON object"),
        ({"config": '{"folder": "/no/such/folder"}'}, "folder: "),
        ({"config": '{"folder": "/tmp", "password": "hunter2"}'}, "password: "),
        ({"inventory": "/no/such/file.json"}, "/no/such/file.json"),
        ({"inventory": "TWICE"}, "'cart' names more than one service"),
        ({"inventory": "EMPTY"}, "lists no services"),
        ({"inventory": "BROKEN"}, "is not JSON"),
    ],
)
def test_a_wrong_environment_is_refused_in_words(
    database: str,
    shop: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    changes: dict[str, str],
    complaint: str,
) -> None:
    files = {
        "TWICE": '{"services": [{"name": "cart"}, {"name": "basket", "aliases": ["cart"]}]}',
        "EMPTY": '{"services": []}',
        "BROKEN": "services: cart",
    }
    if text := files.get(changes.get("inventory", "")):
        (tmp_path / "inventory.json").write_text(text)
        changes = {"inventory": str(tmp_path / "inventory.json")}
    main(["tenant", "create", "acme"])
    assert main(adding(shop, **changes)) == 1
    said = capsys.readouterr().err
    assert complaint in said
    assert "hunter2" not in said
    assert rows(database, "SELECT 1 FROM environments") == []


def test_serving_the_tools_needs_an_environment_that_exists(
    database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    main(["tenant", "create", "acme"])
    capsys.readouterr()
    assert main(["mcp", "--tenant", "acme", "--environment", "moon"]) == 1
    said = capsys.readouterr()
    assert said.err == "error: 'acme' has no environment 'moon'\n"
    assert said.out == "", "standard output belongs to the protocol"


@pytest.mark.slow
def test_any_mcp_client_can_use_the_tools_of_an_environment(database: str, shop: Path) -> None:
    main(["tenant", "create", "acme"])
    main(adding(shop))
    command = StdioServerParameters(
        command=sys.executable,
        args=["-m", "sre_agent.cli", "mcp", "--tenant", "acme", "--environment", "shop"],
        env={"SRE_DATABASE_URL": database},
    )
    spec = WindowSpec(onset=ONSET)
    asked = {"services": ["payment"], "query": "Invalid token", "start": spec.onset, "end": spec.end}

    async def use() -> tuple[list[str], Any, Any]:
        async with Client(command) as client:
            names = [tool.name for tool in (await client.list_tools()).tools]
            refused = await client.call_tool("search_logs", asked | {"services": ["billing"]})
            return names, refused, await client.call_tool("search_logs", asked)

    names, refused, answer = asyncio.run(use())
    assert names == list(TOOLS)
    assert refused.is_error
    case = load_case(shop)
    direct = asyncio.run(ToolService(case.inventory, case.backend).call("search_logs", asked))
    assert answer.structured_content == direct.model_dump(mode="json")


# --- the whole path ----------------------------------------------------------


@pytest.fixture
def start(database: str) -> Iterator[Callable[..., subprocess.Popen[bytes]]]:
    """Runs a command as its own process, as a deployment does."""
    running: list[subprocess.Popen[bytes]] = []

    def begin(*command: str) -> subprocess.Popen[bytes]:
        env = os.environ | {"SRE_POLL_SECONDS": "0.05"}
        running.append(subprocess.Popen([sys.executable, "-m", "sre_agent.cli", *command], env=env))
        return running[-1]

    yield begin
    for process in running:
        process.kill()
        process.wait()


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def eventually[T](look: Callable[[], T | None], within: float = 30) -> T:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        if (found := look()) is not None:
            return found
        time.sleep(0.05)
    raise AssertionError("that did not happen in time")


@pytest.mark.slow
def test_an_alert_sent_over_http_becomes_a_report(
    database: str,
    shop: Path,
    start: Callable[..., subprocess.Popen[bytes]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    main(["tenant", "create", "acme"])
    main(adding(shop))
    keys = {}
    for role in ("source", "viewer"):
        capsys.readouterr()
        main(["key", "issue", "--tenant", "acme", "--actor", role, "--role", role])
        keys[role] = {"Authorization": f"Bearer {capsys.readouterr().out.strip()}"}

    port = free_port()
    api, worker = start("api", "--port", str(port)), start("worker")
    with httpx.Client(base_url=f"http://127.0.0.1:{port}") as http:

        def ready() -> bool | None:
            try:
                return http.get("/readyz").status_code == 200 or None
            except httpx.TransportError:
                return None

        eventually(ready)
        alert = load_case(shop).alert.model_dump(mode="json") | {"environment": "shop"}
        sent = http.post("/v1/incidents", json=alert, headers=keys["source"])
        assert sent.status_code == 202, sent.text
        incident = f"/v1/incidents/{sent.json()['incident_id']}"

        def finished() -> dict[str, Any] | None:
            found = http.get(incident, headers=keys["viewer"]).json()
            return found if found["state"] == "succeeded" else None

        report = eventually(finished)["report"]
        assert (report["state"], report["suspected_service"]) == ("complete", "payment")
        cited = http.get(f"{incident}/observations/{report['evidence_ids'][0]}", headers=keys["viewer"])
        assert cited.status_code == 200

    for process in (api, worker):
        process.send_signal(signal.SIGTERM)
    assert worker.wait(10) == 0
    assert api.wait(10) == -signal.SIGTERM, "uvicorn shuts down in order, then passes the signal on"


def demo_command(tmp_path: Path) -> list[str]:
    return [
        "demo",
        "pair",
        "--failure-environment",
        "failure",
        "--failure-folder",
        str(tmp_path / "failure"),
        "--unreachable-environment",
        "unreachable",
        "--unreachable-folder",
        str(tmp_path / "unreachable"),
    ]


def test_demo_pair_cli_prints_verified_incident_ids_without_exposing_the_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SRE_API_KEY", "api-secret")
    http: dict[str, Any] = {}
    captured: dict[str, Any] = {}
    pair = DemoPair(
        run_id="demo-run",
        failure_incident_id=UUID("12345678-1234-5678-1234-567812345678"),
        unreachable_incident_id=UUID("87654321-4321-8765-4321-876543218765"),
        failure_service="payment",
        unreachable_service="payment",
    )

    class Client:
        def __init__(self, **kwargs: Any) -> None:
            http.update(kwargs)

        async def __aenter__(self) -> Client:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

    async def replay(client: Any, **kwargs: Any) -> DemoPair:
        captured.update(kwargs)
        return pair

    monkeypatch.setattr(cli.httpx, "AsyncClient", Client)
    monkeypatch.setattr(cli, "replay_pair", replay)
    command = [
        *demo_command(tmp_path),
        "--base-url",
        "http://example.test",
        "--timeout-seconds",
        "7",
        "--run-id",
        "demo-run",
    ]
    assert main(command) == 0

    said = capsys.readouterr()
    assert said.err == ""
    assert json.loads(said.out) == pair.json()
    assert said.out == json.dumps(pair.json(), indent=2) + "\n"
    assert http == {"base_url": "http://example.test", "timeout": 7.0}
    assert captured == {
        "failure_environment": "failure",
        "failure_folder": tmp_path / "failure",
        "unreachable_environment": "unreachable",
        "unreachable_folder": tmp_path / "unreachable",
        "api_key": "api-secret",
        "run_id": "demo-run",
        "timeout_seconds": 7.0,
    }
    assert "api-secret" not in said.out + said.err


def test_demo_pair_cli_help_describes_blind_folders_and_verification_limits(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(["demo", "pair", "--help"])
    assert stopped.value.code == 0
    said = " ".join(capsys.readouterr().out.split())
    assert "blind recording backing the corresponding environment" in said
    assert "verifies the replay adapter" in said
    assert "application_error/connectivity" in said
    assert "cannot prove a host path matches the environment config" in said


def test_demo_pair_cli_reports_key_timeout_and_verification_errors_without_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("SRE_API_KEY", raising=False)
    monkeypatch.setattr(cli, "replay_pair", lambda *args, **kwargs: pytest.fail("called without a key"))
    assert main(demo_command(tmp_path)) == 1
    said = capsys.readouterr()
    assert "SRE_API_KEY" in said.err
    assert "Traceback" not in said.err

    monkeypatch.setenv("SRE_API_KEY", "api-secret")
    assert main([*demo_command(tmp_path), "--timeout-seconds", "0"]) == 1
    assert "timeout-seconds must be positive" in capsys.readouterr().err

    async def wrong_pair(*args: Any, **kwargs: Any) -> DemoPair:
        raise DemoError("paymentFailure produced 'connectivity', expected 'application_error'")

    monkeypatch.setattr(cli, "replay_pair", wrong_pair)
    assert main(demo_command(tmp_path)) == 1
    said = capsys.readouterr()
    assert "expected 'application_error'" in said.err
    assert "Traceback" not in said.err
    assert "api-secret" not in said.out + said.err
