"""SPEC §5.4: nothing outside the harness can tell a replay from a live incident."""

import ast
from pathlib import Path

import pytest

import sre_agent

ROOT = Path(sre_agent.__file__).parent
MODULES = sorted(p for p in ROOT.rglob("*.py"))
HARNESS = ("evals", "cli.py")
# Only the place that builds an adapter from an environment row may know that replay exists.
ADAPTER_FACTORY = ("telemetry",)


def part(path: Path) -> str:
    return path.relative_to(ROOT).parts[0]


def imports(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
            found |= {f"{node.module}.{a.name}" for a in node.names}
    return found


@pytest.mark.parametrize("path", [p for p in MODULES if part(p) not in HARNESS], ids=lambda p: str(p.name))
def test_the_product_never_imports_the_harness(path: Path) -> None:
    assert not [m for m in imports(path) if m.startswith("sre_agent.evals")]


@pytest.mark.parametrize(
    "path", [p for p in MODULES if part(p) not in (*HARNESS, *ADAPTER_FACTORY)], ids=lambda p: str(p.name)
)
def test_no_other_module_names_the_replay_adapter(path: Path) -> None:
    """Neither as a name nor in a string, such as the class name of an adapter."""
    tree = ast.parse(path.read_text())
    texts = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    assert not [t for t in texts if "replay" in t.lower()]
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    names |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    names |= imports(path)
    assert not [n for n in names if "replay" in n.lower()]


@pytest.mark.parametrize("path", [p for p in MODULES if part(p) == "domain"], ids=lambda p: str(p.name))
def test_the_domain_depends_on_nothing_but_itself(path: Path) -> None:
    ours = {m for m in imports(path) if m.startswith("sre_agent")}
    assert all(m.startswith("sre_agent.domain") for m in ours)
    assert not {m.split(".")[0] for m in imports(path)} & {"polars", "psycopg", "langgraph", "mcp", "fastapi"}
