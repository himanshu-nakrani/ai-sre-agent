"""A small repository of its own, so no test can freeze, spend or read the real one."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest


def git(root: Path, *words: str) -> None:
    who = ("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false")
    subprocess.run(["git", "-C", str(root), *who, *words], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    source = root / "backend" / "src" / "sre_agent"
    (source / "domain").mkdir(parents=True)
    (source / "domain" / "ranking.py").write_text("WEIGHTS = 1\n")
    (source / "prompts").mkdir()
    (source / "prompts" / "plan.md").write_text("Plan.\n")
    (root / "backend" / "uv.lock").write_text("lock\n")
    git(root, "init", "-q")
    save(root)
    return root


def save(root: Path) -> None:
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "work")
