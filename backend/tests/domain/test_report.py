"""Report and model-call invariants at the domain boundary."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from sre_agent.domain.model_call import ModelCallRecord
from sre_agent.domain.report import FaultInterval, Hypothesis, NextCheck, Provenance, Report


def make_report(**changes: Any) -> Report:
    values = {
        "state": "complete",
        "suspected_service": "payment",
        "failure_mode": "application_error",
        "hypothesis": "Payment returned an application error.",
        "fault_interval": FaultInterval(),
        "evidence_ids": ("ev_0001",),
        "counter_evidence_ids": (),
        "alternatives": ("Check the latest deploy.",),
        "next_check": None,
        "failed_sources": (),
        "provenance": Provenance(wall_time_ms=1),
    } | changes
    return Report(**values)


def make_abstention(**changes: Any) -> Report:
    values = {
        "state": "insufficient_evidence",
        "suspected_service": None,
        "failure_mode": None,
        "evidence_ids": (),
        "alternatives": (),
        "next_check": NextCheck(
            tool="search_logs", service="payment", query="Which payment errors were logged?", args={}
        ),
    } | changes
    return make_report(**values)


def make_call(**changes: Any) -> ModelCallRecord:
    values = {
        "operation": "plan",
        "model_id": "model",
        "model_revision": "revision",
        "prompt_revision": "prompt-v1",
        "status": "ok",
    } | changes
    return ModelCallRecord(**values)


def test_a_complete_report_accepts_a_supported_diagnosis() -> None:
    report = make_report()
    assert report.state == "complete"
    assert report.suspected_service == "payment"
    assert report.evidence_ids == ("ev_0001",)


@pytest.mark.parametrize(
    "changes",
    [
        {"suspected_service": None},
        {"evidence_ids": ()},
        {"alternatives": (), "next_check": None},
    ],
)
def test_a_diagnosis_requires_a_service_evidence_and_an_alternative_or_check(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="diagnosis"):
        make_report(**changes)


def test_an_abstention_with_a_concrete_next_check_is_valid() -> None:
    report = make_abstention()
    assert report.state == "insufficient_evidence"
    assert report.suspected_service is None
    assert report.next_check is not None
    assert report.next_check.tool == "search_logs"


HYPOTHESIS = Hypothesis(
    rank=1,
    service="payment",
    statement="Payment failed.",
    confidence_band="high",
    fault_interval=FaultInterval(),
    evidence_ids=("ev_0001",),
    counter_evidence_ids=(),
    alternative_or_missing_check="Check the deploy.",
)


@pytest.mark.parametrize(
    "changes",
    [
        {"suspected_service": "payment"},
        {"next_check": None},
        {"hypotheses": (HYPOTHESIS,)},
    ],
)
def test_an_abstention_rejects_a_suspect_hypotheses_or_a_missing_next_check(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="abstention"):
        make_abstention(**changes)


def test_a_partial_report_requires_a_cut_short_reason() -> None:
    assert make_report(state="partial", cut_short="time_budget").cut_short == "time_budget"
    with pytest.raises(ValidationError, match="partial means"):
        make_report(state="partial")


def test_a_complete_report_rejects_a_cut_short_reason() -> None:
    with pytest.raises(ValidationError, match="partial means"):
        make_report(cut_short="time_budget")


def test_an_abstention_may_record_why_the_investigation_was_cut_short() -> None:
    report = make_abstention(cut_short="time_budget")
    assert report.state == "insufficient_evidence"
    assert report.cut_short == "time_budget"


def test_report_rejects_unknown_fields() -> None:
    with pytest.raises(ValidationError) as refused:
        make_report(unexpected="value")
    assert refused.value.errors()[0]["type"] == "extra_forbidden"


def test_report_is_frozen() -> None:
    report = make_report()
    with pytest.raises(ValidationError, match="frozen"):
        report.state = "partial"


def test_model_call_usage_and_cost_default_to_zero() -> None:
    call = make_call()
    assert (call.input_tokens, call.output_tokens, call.cost_usd) == (0, 0, Decimal(0))


@pytest.mark.parametrize(
    "changes",
    [
        {"input_tokens": -1},
        {"output_tokens": -1},
        {"cost_usd": Decimal("-0.000001")},
    ],
)
def test_model_call_rejects_negative_usage_or_cost(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        make_call(**changes)


def test_model_call_accepts_the_citation_limit() -> None:
    call = make_call(invalid_citation_ids=tuple(f"ev_{number:04d}" for number in range(320)))
    assert len(call.invalid_citation_ids) == 320


def test_model_call_rejects_citations_above_the_limit() -> None:
    with pytest.raises(ValidationError):
        make_call(invalid_citation_ids=tuple(f"ev_{number:04d}" for number in range(321)))
