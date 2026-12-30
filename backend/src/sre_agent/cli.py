"""Command line entry point: run the product, look after its tenants, and evaluate it."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, get_args
from uuid import UUID

import psycopg
import uvicorn
from mcp import stdio_server
from psycopg import errors
from pydantic import ValidationError

from sre_agent.api.app import create_app
from sre_agent.db.migrate import MigrationError, migrate
from sre_agent.db.pool import Conn, connect
from sre_agent.db.tenants import (
    Role,
    add_environment,
    create_tenant,
    find_tenant,
    issue_key,
    load_environment,
    revoke_key,
)
from sre_agent.domain.inventory import Inventory
from sre_agent.evals.export import ExportError, LeakError, export_split
from sre_agent.evals.guard import REPO, Guard, LockedSplitError
from sre_agent.evals.predictions import latest_run, read_predictions
from sre_agent.evals.run import ARMS, run_split
from sre_agent.evals.score import ScoringError, load_key, render, score
from sre_agent.settings import Settings
from sre_agent.telemetry.adapters import check_settings
from sre_agent.worker.main import open_server, serve


class Refused(Exception):
    """The command cannot do what was asked. The text says why and is safe to print."""


_SAFE_TO_PRINT = (
    Refused,
    MigrationError,
    LockedSplitError,
    ExportError,
    LeakError,
    ScoringError,
    OSError,
    psycopg.Error,
)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        return int(args.run(args) or 0)
    except errors.UndefinedTable:
        problem = "the database has no schema yet; run `sre-agent migrate` first"
    except _SAFE_TO_PRINT as e:
        problem = str(e).strip()
    print(f"error: {problem}", file=sys.stderr)
    return 1


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sre-agent")
    commands = parser.add_subparsers(required=True, metavar="command")
    _add_product(commands)
    _add_administration(commands)
    _add_evaluation(commands)
    return parser


# --- running the product -----------------------------------------------------


def _add_product(commands: Any) -> None:
    command = commands.add_parser("migrate", help="bring the database up to date")
    command.set_defaults(run=_migrate)

    command = commands.add_parser("api", help="serve the HTTP API")
    command.add_argument("--host", default="127.0.0.1")
    command.add_argument("--port", type=int, default=8000)
    command.set_defaults(run=_api)

    command = commands.add_parser("worker", help="investigate queued incidents until told to stop")
    command.set_defaults(run=_worker)

    command = commands.add_parser("mcp", help="serve an environment's four tools to an MCP client over stdio")
    command.add_argument("--tenant", required=True)
    command.add_argument("--environment", required=True)
    command.set_defaults(run=lambda args: asyncio.run(_mcp(args)))


def _migrate(args: argparse.Namespace) -> None:
    applied = asyncio.run(migrate(_settings().database_url))
    print(f"applied {', '.join(applied)}" if applied else "the database is up to date")


def _api(args: argparse.Namespace) -> None:
    uvicorn.run(create_app(_settings()), host=args.host, port=args.port, log_config=None)


def _worker(args: argparse.Namespace) -> None:
    asyncio.run(serve(_settings()))


async def _mcp(args: argparse.Namespace) -> None:
    async with await connect(_settings().database_url) as conn:
        environment = await load_environment(conn, await _tenant(conn, args.tenant), args.environment)
    if environment is None:
        raise Refused(f"{args.tenant!r} has no environment {args.environment!r}")
    async with open_server(environment) as server, stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


def _settings() -> Settings:
    try:
        return Settings()
    except ValidationError as e:
        raise Refused("; ".join(f"SRE_{where.upper()}: {what}" for where, what in _problems(e))) from None


def _problems(e: ValidationError) -> list[tuple[str, str]]:
    """Where each problem is and what it is, without the value: that may be a password."""
    return [(".".join(map(str, error["loc"])), error["msg"]) for error in e.errors(include_input=False)]


# --- tenants, credentials, environments --------------------------------------


def _add_administration(commands: Any) -> None:
    tenant = commands.add_parser("tenant", help="add a tenant").add_subparsers(required=True)
    command = tenant.add_parser("create")
    command.add_argument("name")
    command.set_defaults(run=lambda args: asyncio.run(_create_tenant(args)))

    key = commands.add_parser("key", help="issue and revoke API keys").add_subparsers(required=True)
    command = key.add_parser("issue", help="print a new key; it cannot be shown again")
    command.add_argument("--tenant", required=True)
    command.add_argument(
        "--actor", required=True, help="who or what will use it, as the audit trail names it"
    )
    command.add_argument("--role", choices=get_args(Role), required=True)
    command.add_argument("--days", type=int, help="how long it is valid; without it, until it is revoked")
    command.set_defaults(run=lambda args: asyncio.run(_issue_key(args)))
    command = key.add_parser("revoke")
    command.add_argument("prefix", help="the part of the key between the underscores")
    command.set_defaults(run=lambda args: asyncio.run(_revoke_key(args)))

    environment = commands.add_parser("environment", help="connect an environment").add_subparsers(
        required=True
    )
    command = environment.add_parser("add")
    command.add_argument("--tenant", required=True)
    command.add_argument("--name", required=True)
    command.add_argument("--adapter", required=True, help="how its telemetry is read")
    command.add_argument("--config", required=True, help="the adapter's settings, as a JSON object")
    command.add_argument(
        "--inventory", type=Path, required=True, help='a JSON file with "services": [{"name": ...}, ...]'
    )
    command.set_defaults(run=lambda args: asyncio.run(_add_environment(args)))


async def _create_tenant(args: argparse.Namespace) -> None:
    async with await connect(_settings().database_url) as conn:
        try:
            await create_tenant(conn, args.name)
        except errors.UniqueViolation:
            raise Refused(f"there is already a tenant {args.name!r}") from None
    print(f"created tenant {args.name!r}")


async def _issue_key(args: argparse.Namespace) -> None:
    expires_at = None if args.days is None else datetime.now(UTC) + timedelta(days=args.days)
    async with await connect(_settings().database_url) as conn:
        tenant = await _tenant(conn, args.tenant)
        key = await issue_key(conn, tenant, actor=args.actor, role=args.role, expires_at=expires_at)
    print("Keep this key safe: it is shown only once.", file=sys.stderr)
    print(key)


async def _revoke_key(args: argparse.Namespace) -> None:
    async with await connect(_settings().database_url) as conn:
        if not await revoke_key(conn, args.prefix):
            raise Refused(f"there is no active key {args.prefix!r}")
    print(f"revoked {args.prefix}")


async def _add_environment(args: argparse.Namespace) -> None:
    config = _parse(args.config, "--config")
    if not isinstance(config, dict):
        raise Refused("--config must be a JSON object")
    try:
        settings = check_settings(args.adapter, config)
    except ValidationError as e:
        raise Refused("; ".join(f"--config {where}: {what}" for where, what in _problems(e))) from None
    except ValueError as e:
        raise Refused(str(e)) from None
    inventory = _read_inventory(args.inventory)
    async with await connect(_settings().database_url) as conn:
        try:
            await add_environment(
                conn,
                await _tenant(conn, args.tenant),
                args.name,
                adapter=args.adapter,
                config=settings.model_dump(mode="json"),
                inventory=inventory,
            )
        except errors.UniqueViolation:
            raise Refused(f"{args.tenant!r} already has an environment {args.name!r}") from None
    print(f"added {args.name!r} with {len(inventory)} services")


def _read_inventory(path: Path) -> Inventory:
    found = _parse(path.read_text(), str(path))
    try:
        inventory = Inventory(services=found["services"] if isinstance(found, dict) else ())
    except (KeyError, ValidationError) as e:
        said = "; ".join(what for _, what in _problems(e)) if isinstance(e, ValidationError) else None
        raise Refused(f"{path}: {said or 'there is no list of services'}") from None
    if not len(inventory):
        raise Refused(f"{path} lists no services")
    return inventory


def _parse(text: str, where: str) -> Any:
    try:
        return json.loads(text)
    except ValueError as e:
        raise Refused(f"{where} is not JSON: {e}") from None


async def _tenant(conn: Conn, name: str) -> UUID:
    tenant = await find_tenant(conn, name)
    if tenant is None:
        raise Refused(f"there is no tenant {name!r}")
    return tenant


# --- evaluation --------------------------------------------------------------


def _add_evaluation(commands: Any) -> None:
    evals = commands.add_parser("eval", help="replay, score and compare on RE2-OB").add_subparsers(
        required=True
    )

    freeze = evals.add_parser("freeze", help="record the code that the locked split will be held to")
    freeze.add_argument("--note", required=True, help="what was settled on the dev split")
    freeze.set_defaults(run=_freeze)

    export = evals.add_parser("export", help="turn the RE2-OB archive into blind cases and a sealed key")
    export.add_argument("--archive", type=Path, default=REPO / ".data/raw/re2-ob/RE2-OB.zip")
    export.set_defaults(run=_export)

    run = evals.add_parser("run", help="predict every case of a split with one arm")
    run.add_argument(
        "--reason", help="required on the locked split if the arm, or other code, ran there before"
    )
    run.set_defaults(run=_run)

    scoring = evals.add_parser("score", help="score the latest run of each arm against the sealed key")
    scoring.set_defaults(run=_score)

    for command in (export, run, scoring):
        command.add_argument("--split", choices=["dev", "locked"], default="dev")
        command.add_argument("--data", type=Path, default=REPO / ".data")
    run.add_argument("--arm", choices=sorted(ARMS), required=True)
    scoring.add_argument("--arm", choices=sorted(ARMS), action="append", required=True)


def _freeze(args: argparse.Namespace) -> None:
    record = Guard().freeze(args.note, models={})
    print(f"froze source {record['fingerprint'][:12]} at commit {record['commit'][:12]}")


def _export(args: argparse.Namespace) -> None:
    ids = export_split(args.archive, args.data, args.split, guard=Guard())
    print(f"exported {len(ids)} blind cases to {args.data / 'blind' / args.split}")


def _run(args: argparse.Namespace) -> None:
    path = asyncio.run(run_split(args.arm, args.split, args.data, guard=Guard(), reason=args.reason))
    print(f"wrote {path}")


def _score(args: argparse.Namespace) -> None:
    guard = Guard()
    guard.require(args.split)
    runs = [read_predictions(latest_run(args.data, args.split, arm)) for arm in args.arm]
    history = guard.locked_runs({p.run_id for run in runs for p in run}) if args.split == "locked" else []
    key = load_key(args.data, args.split)  # not before it is clear that these runs may be scored
    cards = [score(run, key) for run in runs]
    print(render(cards))
    if history:
        print("Runs on the locked split so far:\n")
    for run in history:
        reason = f"; reason: {run['reason']}" if run["reason"] else ""
        outcome = run["outcome"] or "did not finish"
        print(f"- {run['started_at']}: {run['arm']} on source {run['fingerprint'][:12]}, {outcome}{reason}")
    for card in cards:
        for case in card.cases:
            if not case.correct:
                print(f"{card.arm} missed {case.case_id} ({case.group}): said {case.predicted or case.state}")


if __name__ == "__main__":
    raise SystemExit(main())
