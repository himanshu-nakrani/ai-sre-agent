"""Command line entry point."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

from sre_agent.evals.export import export_split
from sre_agent.evals.guard import REPO, Guard, LockedSplitError
from sre_agent.evals.predictions import latest_run, read_predictions
from sre_agent.evals.run import ARMS, run_split
from sre_agent.evals.score import load_key, render, score


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        return int(args.run(args))
    except (LockedSplitError, FileNotFoundError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sre-agent")
    commands = parser.add_subparsers(required=True)
    evals = commands.add_parser("eval", help="replay, score and compare on RE2-OB").add_subparsers(
        required=True
    )

    export = evals.add_parser("export", help="turn the RE2-OB archive into blind cases and a sealed key")
    export.add_argument("--archive", type=Path, default=REPO / ".data/raw/re2-ob/RE2-OB.zip")
    export.set_defaults(run=_export)

    run = evals.add_parser("run", help="predict every case of a split with one arm")
    run.add_argument("--reason", help="required to run an arm on the locked split a second time")
    run.set_defaults(run=_run)

    scoring = evals.add_parser("score", help="score the latest run of each arm against the sealed key")
    scoring.set_defaults(run=_score)

    for command in (export, run, scoring):
        command.add_argument("--split", choices=["dev", "locked"], default="dev")
        command.add_argument("--data", type=Path, default=REPO / ".data")
    run.add_argument("--arm", choices=sorted(ARMS), required=True)
    scoring.add_argument("--arm", choices=sorted(ARMS), action="append", required=True)
    return parser


def _export(args: argparse.Namespace) -> int:
    ids = export_split(args.archive, args.data, args.split, guard=Guard())
    print(f"exported {len(ids)} blind cases to {args.data / 'blind' / args.split}")
    return 0


def _run(args: argparse.Namespace) -> int:
    path = asyncio.run(run_split(args.arm, args.split, args.data, guard=Guard(), reason=args.reason))
    print(f"wrote {path}")
    return 0


def _score(args: argparse.Namespace) -> int:
    Guard().require(args.split)
    key = load_key(args.data, args.split)
    cards = [score(read_predictions(latest_run(args.data, args.split, arm)), key) for arm in args.arm]
    print(render(cards))
    for card in cards:
        for case in card.cases:
            if not case.correct:
                print(f"{card.arm} missed {case.case_id} ({case.group}): said {case.predicted or case.state}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
