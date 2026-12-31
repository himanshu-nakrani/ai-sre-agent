"""SPEC §11.4-11.5: abstentions are misses, every submitted case counts, small classes stay small."""

import json
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from sre_agent.evals.predictions import Prediction, read_predictions
from sre_agent.evals.score import ScoringError, load_key, render, score

KEY = {
    "c1": {"service": "cart", "fault": "cpu", "repeat": 1},
    "c2": {"service": "cart", "fault": "cpu", "repeat": 2},
    "c3": {"service": "email", "fault": "loss", "repeat": 1},
    "c4": {"service": "email", "fault": "loss", "repeat": 2},
}


def said(
    case_id: str,
    service: str | None,
    *,
    cost: str = "0.01",
    ms: int = 1000,
    also: tuple[str, ...] = (),
    concurrency: int = 1,
) -> Prediction:
    names = [n for n in (service, *also) if n]
    return Prediction(
        case_id=case_id,
        arm="x",
        run_id="r",
        state="complete" if service else "insufficient_evidence",
        suspected_service=service,
        candidates=[{"service": n, "score": 1.0} for n in names],  # type: ignore[list-item]
        tool_calls=4,
        trajectory=[
            {"tool": tool, "round": 1}
            for tool in ("metric_window", "trace_sample", "search_logs", "list_changes")
        ],  # type: ignore[list-item]
        concurrency=concurrency,
        wall_ms=ms,
        cost_usd=Decimal(cost),
    )


def test_top_one_counts_abstentions_as_misses_over_everything_submitted() -> None:
    card = score([said("c1", "cart"), said("c2", None), said("c3", "cart"), said("c4", "email")], KEY)
    assert (card.correct, card.submitted, card.abstained) == (2, 4, 1)
    assert card.interval[0] < 0.5 < card.interval[1]
    assert {f.fault: (f.correct, f.submitted) for f in card.by_fault} == {"cpu": (1, 2), "loss": (1, 2)}


def test_an_abstention_is_a_miss_even_when_its_ranking_was_right() -> None:
    card = score([said("c1", None, also=("cart",)), *[said(c, "x") for c in ("c2", "c3", "c4")]], KEY)
    assert card.correct == 0
    assert card.top3 == 0


@pytest.mark.parametrize("state", ["insufficient_evidence", "failed"])
def test_whoever_gives_no_answer_names_no_service(state: str, tmp_path: Path) -> None:
    """Otherwise a guess could be counted as right and reported as an abstention at the same time."""
    answer = said("c1", "cart").model_dump(mode="json")
    with pytest.raises(ValidationError, match="may not name a service"):
        Prediction.model_validate(answer | {"state": state})
    (tmp_path / "run.jsonl").write_text(json.dumps(answer | {"state": state}) + "\n")
    with pytest.raises(ValidationError, match="may not name a service"):
        read_predictions(tmp_path / "run.jsonl")


def test_a_missing_prediction_is_an_error_and_not_a_smaller_denominator() -> None:
    with pytest.raises(ScoringError, match="c4"):
        score([said("c1", "cart"), said("c2", "cart"), said("c3", "email")], KEY)
    with pytest.raises(ScoringError, match="twice"):
        score([said(c, "cart") for c in ("c1", "c1", "c2", "c3", "c4")], KEY)
    with pytest.raises(ScoringError, match="c9"):
        score([said(c, "cart") for c in ("c1", "c2", "c3", "c4", "c9")], KEY)


def test_cost_covers_the_wrong_answers_too() -> None:
    card = score([said(c, "cart", cost="0.10", ms=i * 1000) for i, c in enumerate(KEY, 1)], KEY)
    assert card.cost_per_correct == pytest.approx(0.20)
    assert card.p95_ms == 4000


def test_invalid_references_preserve_repeated_attempts_without_inferring_policy_errors() -> None:
    predictions = [said(c, "cart") for c in KEY]
    assert predictions[0].invalid_citations == 0
    predictions[0] = predictions[0].model_copy(
        update={"invalid_citation_ids": ["missing", "missing", "counter-missing"]}
    )
    predictions[1] = predictions[1].model_copy(update={"invalid_citation_ids": ["e3"]})
    predictions[2] = predictions[2].model_copy(
        update={"evidence_ids": ["stored-but-unexposed"], "available_evidence_ids": []}
    )

    assert predictions[0].invalid_citations == 3
    assert predictions[2].invalid_citations == 0
    assert score(predictions, KEY).invalid_citations == 4


def test_a_supplied_invalid_citation_count_is_not_a_legacy_fallback() -> None:
    answer = said("c1", "cart").model_dump(mode="json")
    with pytest.raises(ValidationError, match="invalid_citations"):
        Prediction.model_validate(answer | {"invalid_citations": 99})


def test_every_rate_in_the_table_has_its_denominator_and_its_own_column() -> None:
    crashed = said("c4", None, concurrency=3).model_copy(update={"state": "failed"})
    said_so = [
        said("c1", "cart", concurrency=3),
        said("c2", "email", also=("cart",), concurrency=3),
        said("c3", None, concurrency=3),
        crashed,
    ]
    said_so[0] = said_so[0].model_copy(
        update={"evidence_ids": ["missing", "missing"], "invalid_citation_ids": ["missing"]}
    )
    report = render([score(said_so, KEY)])
    arm, faults = [line for line in report.splitlines() if line.startswith("| x ")]
    assert arm == (
        "| x | 1/4 (25%) | 5% to 70% | 2/4 | 1/4 | 1/4 | 1 | 0 | 3 | 1.0 s | $0.0400 | $0.0400 |"
    )
    assert faults == "| x | 1/2 | 0/2 |"
    assert "p95 is replay/arm wall time at the recorded concurrency" in report
    assert "not the real API alert-to-report gate" in report


def test_trajectory_errors_are_summed_and_rendered() -> None:
    predictions = [said(c, "cart") for c in KEY]
    predictions[1] = predictions[1].model_copy(update={"tool_calls": 5})
    predictions[2] = predictions[2].model_copy(update={"tool_calls": 0, "trajectory": []})
    predictions[3] = predictions[3].model_copy(update={"policy_errors": ["citation policy"]})

    card = score(predictions, KEY)

    assert card.trajectory_errors == 3
    report = render([card])
    assert "Trajectory errors" in report
    assert "zero alone does not establish a gate pass" in report


def test_pairwise_report_aligns_cases_and_resamples_their_groups() -> None:
    card_a = score(
        [said(c, "email" if c == "c4" else None).model_copy(update={"arm": "a"}) for c in KEY], KEY
    )
    card_b = score(
        [said(c, "email" if c == "c3" else None).model_copy(update={"arm": "b"}) for c in KEY], KEY
    )
    card_c = score([said(c, None).model_copy(update={"arm": "c"}) for c in KEY], KEY)
    card_a = replace(card_a, cases=tuple(reversed(card_a.cases)))

    report = render([card_a, card_b, card_c])

    assert (
        "| Arm A | Arm B | Aligned cases | Top-1 difference (A−B) | "
        "95% paired interval | McNemar exact p |" in report
    )
    assert "| a | b | 4 | +0.0 pp | +0.0 pp to +0.0 pp | 1.0000 |" in report
    pair_rows = [
        line
        for line in report.splitlines()
        if line.startswith(("| a | b |", "| a | c |", "| b | c |"))
    ]
    assert {tuple(cell.strip() for cell in line.split("|")[1:3]) for line in pair_rows} == {
        ("a", "b"),
        ("a", "c"),
        ("b", "c"),
    }
    assert report == render([card_a, card_b, card_c])


def test_mixed_replay_concurrency_is_not_misreported_as_one_run_condition() -> None:
    predictions = [said(c, "cart", concurrency=2 if c == "c1" else 1) for c in KEY]
    with pytest.raises(ScoringError, match="mix replay concurrency"):
        score(predictions, KEY)


def test_the_key_is_read_from_the_sealed_file(tmp_path: Path) -> None:
    (tmp_path / "sealed").mkdir()
    (tmp_path / "sealed" / "dev.json").write_text(json.dumps({"split": "dev", "cases": KEY}))
    assert load_key(tmp_path, "dev") == KEY
