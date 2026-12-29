"""Baseline 1 end to end on a synthetic case, and what a prediction may contain."""

from pathlib import Path

from sre_agent.evals.guard import Guard
from sre_agent.evals.predictions import read_predictions
from sre_agent.evals.run import run_split
from tests.builders import log, logs, metrics, span, spans
from tests.telemetry.cases import write_case


def slow_cart(folder: Path) -> Path:
    """web calls cart; from the onset on, cart is busy and the call takes longer."""
    points, calls = [], []
    for t in range(0, 40 * 60, 10):
        bad = t >= 30 * 60
        points += [(t, "cart", "cpu", 90.0 if bad else 5.0), (t, "web", "cpu", 5.0)]
        points += [(t, "web", "latency", 400.0 if bad else 50.0)]
    for i in range(800):
        t = i * 3
        ms = 300 if t >= 30 * 60 else 5
        calls += [
            span(f"t{i}", "a", "web", at=t, ms=ms + 20),
            span(f"t{i}", "b", "web", parent="a", kind="client", peer="cart", at=t, ms=ms + 10),
            span(f"t{i}", "c", "cart", parent="b", at=t, ms=ms),
        ]
    lines = [log(s, "ok", at=t) for t in range(0, 40 * 60, 30) for s in ("web", "cart")]
    return write_case(folder, metrics=metrics(*points), spans=spans(*calls), logs=logs(*lines))


async def test_baseline_one_names_the_service_without_ever_seeing_a_label(tmp_path: Path) -> None:
    for name in ("case_a", "case_b"):
        slow_cart(tmp_path / "blind" / "dev" / name)
    path = await run_split("deviation", "dev", tmp_path, guard=Guard(tmp_path))
    found = read_predictions(path)
    assert [p.case_id for p in found] == ["case_a", "case_b"]
    for p in found:
        assert (p.state, p.suspected_service, p.arm) == ("complete", "cart", "deviation")
        assert p.tool_calls == 4
        assert p.failed_sources == []
        assert p.cost_usd == 0
    assert not (tmp_path / "sealed").exists(), "running never opens the key"


async def test_baseline_one_abstains_only_when_nothing_deviates(tmp_path: Path) -> None:
    write_case(
        tmp_path / "blind" / "dev" / "case_a",
        metrics=metrics(*[(t, "cart", "cpu", 5.0) for t in range(0, 2400, 10)]),
    )
    [p] = read_predictions(await run_split("deviation", "dev", tmp_path, guard=Guard(tmp_path)))
    assert (p.state, p.suspected_service) == ("insufficient_evidence", None)
    assert p.failed_sources == ["search_logs", "trace_sample"]
