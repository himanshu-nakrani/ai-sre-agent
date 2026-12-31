"""Keeps the locked split honest (SPEC §11.2): freeze first, run once, leave a trace either way."""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from sre_agent.evals.split import SplitName

REPO = Path(__file__).resolve().parents[4]
SOURCE = Path("backend/src/sre_agent")  # code and prompts
LOCKFILE = Path("backend/uv.lock")


class LockedSplitError(RuntimeError):
    """Raised when something would touch the locked cases without the protocol being met."""


@dataclass(frozen=True, slots=True)
class Guard:
    root: Path = REPO

    @property
    def _freeze_file(self) -> Path:
        return self.root / "evals" / "freeze.json"

    @property
    def _ledger(self) -> Path:
        return self.root / "evals" / "ledger.jsonl"

    def fingerprint(self) -> str:
        """Hash of everything that can change a result: all package source, all prompts, all dependencies."""
        files = [p for p in (self.root / SOURCE).rglob("*") if p.is_file() and _counts(p)]
        digest = hashlib.sha256()
        for path in sorted([*files, self.root / LOCKFILE]):
            digest.update(path.relative_to(self.root).as_posix().encode() + b"\0")
            digest.update(hashlib.sha256(path.read_bytes()).digest())
        return digest.hexdigest()

    def freeze(self, note: str, *, models: Mapping[str, str]) -> dict[str, Any]:
        """Record the state the locked run will be held to. Refuses uncommitted source."""
        if self._git("status", "--porcelain", "--", str(SOURCE), str(LOCKFILE)):
            raise LockedSplitError("commit the source before freezing it")
        record = {
            "fingerprint": self.fingerprint(),
            "commit": self._git("rev-parse", "HEAD"),
            "frozen_at": _now(),
            "models": dict(models),
            "note": note,
        }
        self._freeze_file.parent.mkdir(parents=True, exist_ok=True)
        self._freeze_file.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
        return record

    def require(self, split: SplitName, *, models: Mapping[str, str] | None = None) -> None:
        """Raise unless ``split`` may be touched right now. Dev always may."""
        if split == "dev":
            return
        if not self._freeze_file.exists():
            raise LockedSplitError("the code is not frozen: run `sre-agent eval freeze` first")
        record = json.loads(self._freeze_file.read_text())
        if record["fingerprint"] != self.fingerprint():
            raise LockedSplitError("source, prompts or dependencies changed since the freeze")
        if models is not None and record["models"] != dict(models):
            raise LockedSplitError(f"the freeze is for models {record['models']}, not {dict(models)}")

    def open_run(
        self,
        split: SplitName,
        arm: str,
        *,
        models: Mapping[str, str] | None = None,
        reason: str | None = None,
    ) -> str:
        """Write the run to the ledger before it starts, so an aborted attempt shows up too.

        Only the first run of each arm, all on the same code, goes without a reason. Whoever has seen one
        locked result and then changes something is no longer blind, whichever arm runs next.
        """
        run_id = uuid4().hex[:12]
        if split == "dev":
            return run_id
        self.require(split, models=models)
        reason, now = (reason or "").strip() or None, self.fingerprint()
        if reason is None and any(e["arm"] == arm or e["fingerprint"] != now for e in self._runs()):
            raise LockedSplitError(
                f"{arm!r} already ran on the locked split, or other code did: running it again needs a reason"
            )
        self._append(
            {
                "run_id": run_id,
                "split": split,
                "arm": arm,
                "started_at": _now(),
                "fingerprint": now,
                "commit": self._git("rev-parse", "HEAD"),
                "models": dict(models or {}),
                "reason": reason,
            }
        )
        return run_id

    def close_run(self, run_id: str, outcome: str) -> None:
        if any(e.get("run_id") == run_id for e in self._entries()):
            self._append({"run_id": run_id, "finished_at": _now(), "outcome": outcome})

    def locked_runs(self, scored: Collection[str]) -> list[dict[str, Any]]:
        """Every locked run so far, with its outcome if it has one.

        Raises unless each of the ``scored`` runs is among them and was made by the frozen code.
        """
        runs, now = self._runs(), self.fingerprint()
        if strays := sorted(set(scored) - {run["run_id"] for run in runs if run["fingerprint"] == now}):
            raise LockedSplitError(f"not in this ledger as a run of the frozen code: {', '.join(strays)}")
        ends = {e["run_id"]: e["outcome"] for e in self._entries() if "outcome" in e}
        return [run | {"outcome": ends.get(run["run_id"])} for run in runs]

    def _runs(self) -> list[dict[str, Any]]:
        return [e for e in self._entries() if "arm" in e]

    def _entries(self) -> list[dict[str, Any]]:
        if not self._ledger.exists():
            return []
        return [json.loads(line) for line in self._ledger.read_text().splitlines() if line.strip()]

    def _append(self, entry: Mapping[str, Any]) -> None:
        self._ledger.parent.mkdir(parents=True, exist_ok=True)
        with self._ledger.open("a") as f:
            f.write(json.dumps(entry, sort_keys=True) + "\n")

    def _git(self, *args: str) -> str:
        done = subprocess.run(  # noqa: S603 - fixed arguments, no user input
            ["git", "-C", str(self.root), *args],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
        )
        if done.returncode != 0:
            raise LockedSplitError(f"git {args[0]} failed: {done.stderr.strip()}")
        return done.stdout.strip()


def _counts(path: Path) -> bool:
    return "__pycache__" not in path.parts and path.name != ".DS_Store" and path.suffix != ".pyc"


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
