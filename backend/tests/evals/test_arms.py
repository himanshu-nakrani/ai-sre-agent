"""Synthetic evaluation arms, including the real Postgres/MCP worker path with a fake model."""

from __future__ import annotations

import asyncio
import json
import re
from collections import Counter
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import pytest
from pydantic import BaseModel, SecretStr

from sre_agent.agent.planning import InvestigationPlan
from sre_agent.agent.synthesis import (
    CitationReview,
    ClaimReview,
    HypothesisWording,
    ReviewResponse,
    SynthesisResponse,
)
from sre_agent.db.pool import connect, fetch_all, fetch_one
from sre_agent.domain.model_call import CallStatus, ModelCallRecord
from sre_agent.domain.steps import Call, Evidence
from sre_agent.evals import arms
from sre_agent.evals import run as run_module
from sre_agent.evals.arms import (
    ArmContext,
    EvalConfigError,
    SingleModelCandidate,
    SingleModelResponse,
)
from sre_agent.evals.guard import Guard, LockedSplitError
from sre_agent.evals.predictions import Prediction, TrajectoryCall, read_predictions
from sre_agent.evals.run import run_split
from sre_agent.evals.trajectory import DEFAULT_COLLECTORS, trajectory_errors
from sre_agent.model.factory import model_map
from sre_agent.model.types import ModelRequest, ModelResult
from sre_agent.settings import ModelSettings
from tests.claims import numbered, obs
from tests.evals.test_run import slow_cart
from tests.telemetry.cases import write_case

Reply = Callable[[ModelRequest[Any]], BaseModel | None]


class FakeModel:
    def __init__(
        self,
        reply: Reply,
        *,
        model_id: str = "deterministic-fake",
        model_revision: str = "fake-revision-1",
        gateway_identity: str = "https://api.anthropic.com",
        invalid_citation_ids: tuple[str, ...] = (),
    ) -> None:
        self.reply = reply
        self.model_id = model_id
        self.model_revision = model_revision
        self.gateway_identity = gateway_identity
        self.invalid_citation_ids = invalid_citation_ids
        self.requests: list[ModelRequest[Any]] = []

    async def complete[ModelT: BaseModel](self, request: ModelRequest[ModelT]) -> ModelResult[ModelT]:
        self.requests.append(request)
        value = self.reply(request)
        status: CallStatus = "ok" if value is not None else "invalid"
        return ModelResult(
            value=cast(ModelT, value),
            record=ModelCallRecord(
                operation=request.operation,
                model_id=self.model_id,
                model_revision=self.model_revision,
                served_model=self.model_revision,
                prompt_revision=request.prompt_revision,
                status=status,
                input_tokens=11,
                output_tokens=7,
                cost_usd=Decimal("0.02"),
                error_code=None if value is not None else "invalid_response",
                invalid_citation_ids=self.invalid_citation_ids,
            ),
        )


def settings_for(model: FakeModel, base_url: str | None = None) -> ModelSettings:
    return ModelSettings(
        model_id=model.model_id,
        model_revision=model.model_revision,
        model_api_key=SecretStr("synthetic"),
        model_base_url=base_url or model.gateway_identity,
        model_input_cost_per_million=Decimal("0.01"),
        model_output_cost_per_million=Decimal("0.02"),
    )


async def test_single_model_makes_one_bounded_call_and_preserves_bad_citation_attempts(
    tmp_path: Path,
) -> None:
    slow_cart(tmp_path / "blind" / "dev" / "case_a")

    def reply(request: ModelRequest[Any]) -> BaseModel:
        assert request.operation == "synthesis"
        context = json.loads(request.prompt)
        ids = [observation["evidence_id"] for observation in context["observations"]]
        return SingleModelResponse(
            candidates=(
                SingleModelCandidate(
                    service="cart",
                    failure_mode="saturation",
                    evidence_ids=(ids[0], "ev_9999", "not-a-persistent-id"),
                    counter_evidence_ids=(ids[1],),
                ),
            )
        )

    model = FakeModel(reply)
    path = await run_split("single_model", "dev", tmp_path, guard=Guard(tmp_path), model=model)
    [prediction] = read_predictions(path)

    assert len(model.requests) == 1
    request = model.requests[0]
    prompt = json.loads(request.prompt)
    assert len(prompt["observations"]) <= 20
    assert max(Counter(o["source"] for o in prompt["observations"]).values()) <= 5
    assert request.max_tokens == 2_048
    assert (prediction.state, prediction.suspected_service) == ("partial", "cart")
    assert prediction.evidence_ids == [
        prompt["observations"][0]["evidence_id"],
        "ev_9999",
        "not-a-persistent-id",
    ]
    assert set(prediction.invalid_citation_ids) == {"ev_9999", "not-a-persistent-id"}
    assert prediction.invalid_citations == 2
    assert prediction.served_models == ["fake-revision-1"]
    assert prediction.available_evidence_ids
    assert all(
        re.fullmatch(r"ev_[0-9]{4,}", evidence_id) for evidence_id in prediction.available_evidence_ids
    )
    assert (prediction.input_tokens, prediction.output_tokens, prediction.cost_usd) == (
        11,
        7,
        Decimal("0.02"),
    )
    assert [call.tool for call in prediction.trajectory] == list(DEFAULT_COLLECTORS)
    assert trajectory_errors(prediction) == []


async def test_single_model_validates_services_without_hiding_citations(tmp_path: Path) -> None:
    write_case(tmp_path / "blind" / "dev" / "case_a")

    def reply(request: ModelRequest[Any]) -> BaseModel:
        return SingleModelResponse(
            candidates=(
                SingleModelCandidate(
                    service="not-approved", failure_mode="unknown", evidence_ids=("fabricated",)
                ),
                SingleModelCandidate(service="cart", failure_mode="unknown"),
            )
        )

    model = FakeModel(reply)
    path = await run_split("single_model", "dev", tmp_path, guard=Guard(tmp_path), model=model)
    [prediction] = read_predictions(path)

    assert len(model.requests) == 1
    assert (prediction.state, prediction.suspected_service, prediction.candidates) == (
        "insufficient_evidence",
        None,
        [],
    )
    assert prediction.evidence_ids == ["fabricated"]
    assert prediction.invalid_citation_ids == ["fabricated"]
    assert "invalid_service" in (prediction.error or "")


async def test_stored_unexposed_duplicate_and_conflicting_ids_are_policy_not_fabrication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_case(tmp_path / "blind" / "dev" / "case_a")
    observations = numbered([obs("metric", "cpu", "cart", "deviating") for _ in range(6)])
    calls = tuple(Call(tool, 1, {}, "ok", None, None) for tool in DEFAULT_COLLECTORS)

    async def fake_evidence(case: Any) -> Evidence:
        return Evidence(calls=calls, observations=observations)

    monkeypatch.setattr(arms, "_default_evidence", fake_evidence)

    def reply(request: ModelRequest[Any]) -> BaseModel:
        exposed = {o["evidence_id"] for o in json.loads(request.prompt)["observations"]}
        assert exposed == {f"ev_{number:04d}" for number in range(1, 6)}
        return SingleModelResponse(
            candidates=(
                SingleModelCandidate(
                    service="cart",
                    failure_mode="saturation",
                    evidence_ids=("ev_0006", "ev_0006", "ev_0001"),
                    counter_evidence_ids=("ev_0001",),
                ),
            )
        )

    model = FakeModel(reply)
    path = await run_split("single_model", "dev", tmp_path, guard=Guard(tmp_path), model=model)
    [prediction] = read_predictions(path)

    assert prediction.invalid_citation_ids == []
    assert prediction.invalid_citations == 0
    assert prediction.evidence_ids == ["ev_0006", "ev_0006", "ev_0001"]
    errors = trajectory_errors(prediction)
    assert any("stored but was not exposed" in error and "ev_0006" in error for error in errors)
    assert any("duplicate supporting citation 'ev_0006'" in error for error in errors)
    assert any("both supporting and counter evidence" in error and "ev_0001" in error for error in errors)


async def test_single_model_post_response_failure_preserves_usage_and_audits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_case(tmp_path / "blind" / "dev" / "case_a")
    observations = numbered([obs("metric", "cpu", "cart", "deviating") for _ in range(6)])
    calls = tuple(Call(tool, 1, {}, "ok", None, None) for tool in DEFAULT_COLLECTORS)

    async def fake_evidence(case: Any) -> Evidence:
        return Evidence(calls=calls, observations=observations)

    monkeypatch.setattr(arms, "_default_evidence", fake_evidence)

    def reply(request: ModelRequest[Any]) -> BaseModel:
        return SingleModelResponse(
            candidates=(
                SingleModelCandidate(
                    service="cart",
                    failure_mode="saturation",
                    evidence_ids=("ev_9999", "ev_9999", "ev_0001"),
                    counter_evidence_ids=("ev_0001",),
                ),
            )
        )

    model = FakeModel(reply, invalid_citation_ids=("ev_9998", "ev_9998"))
    real_build = arms._build_single_model_prediction

    def fail_after_response(*args: Any, **kwargs: Any) -> Prediction:
        real_build(*args, **kwargs)
        raise RuntimeError("after provider response")

    monkeypatch.setattr(arms, "_build_single_model_prediction", fail_after_response)
    path = await run_split("single_model", "dev", tmp_path, guard=Guard(tmp_path), model=model)
    [prediction] = read_predictions(path)

    assert (prediction.state, prediction.error) == ("failed", "RuntimeError")
    assert len(model.requests) == 1
    assert prediction.invalid_citation_ids == ["ev_9998", "ev_9998", "ev_9999", "ev_9999"]
    assert prediction.invalid_citations == 4
    assert (prediction.input_tokens, prediction.output_tokens, prediction.cost_usd) == (
        11,
        7,
        Decimal("0.02"),
    )
    assert prediction.served_models == ["fake-revision-1"]
    assert any("duplicate supporting citation 'ev_9999'" in error for error in prediction.policy_errors)
    assert any(
        "both supporting and counter evidence" in error and "ev_0001" in error
        for error in prediction.policy_errors
    )
    assert prediction.tool_calls == len(prediction.trajectory) == 4
    assert [call.tool for call in prediction.trajectory] == list(DEFAULT_COLLECTORS)
    assert prediction.wall_ms > 0


async def test_model_arms_refuse_missing_config_before_opening_a_run(tmp_path: Path, repo: Path) -> None:
    guard = Guard(repo)
    guard.freeze("v1", models={})
    model = FakeModel(lambda request: None)

    with pytest.raises(EvalConfigError, match="single_model requires"):
        await run_split("single_model", "locked", tmp_path, guard=guard)
    with pytest.raises(EvalConfigError, match="agent requires database_url"):
        await run_split("agent", "locked", tmp_path, guard=guard, model=model)

    assert guard.locked_runs(set()) == []
    assert model.requests == []


async def test_a_locked_model_run_requires_freeze_identity_settings(tmp_path: Path, repo: Path) -> None:
    model = FakeModel(lambda request: None)
    settings = settings_for(model)
    guard = Guard(repo)
    guard.freeze("v1", models=model_map(settings))

    with pytest.raises(EvalConfigError, match="model_settings"):
        await run_split("single_model", "locked", tmp_path, guard=guard, model=model)

    assert guard.locked_runs(set()) == []
    assert model.requests == []


async def test_a_gateway_change_cannot_bypass_the_locked_freeze(tmp_path: Path, repo: Path) -> None:
    first_url = "https://gateway-one.example.test/v1"
    model = FakeModel(lambda request: None, gateway_identity=first_url)
    settings = settings_for(model)
    guard = Guard(repo)
    guard.freeze("v1", models=model_map(settings))

    with pytest.raises(LockedSplitError, match="export"):
        await run_split(
            "single_model", "locked", tmp_path, guard=guard, model=model, model_settings=settings
        )

    second_url = "https://gateway-two.example.test/v1"
    changed = settings.model_copy(update={"model_base_url": second_url})
    with pytest.raises(EvalConfigError, match="opened model identity"):
        await run_split(
            "single_model", "locked", tmp_path, guard=guard, model=model, model_settings=changed
        )

    changed_model = FakeModel(lambda request: None, gateway_identity=second_url)
    with pytest.raises(LockedSplitError, match="freeze is for models"):
        await run_split(
            "single_model",
            "locked",
            tmp_path,
            guard=guard,
            model=changed_model,
            model_settings=changed,
        )

    assert guard.locked_runs(set()) == []
    assert model.requests == []
    assert changed_model.requests == []


class AgentReplies:
    def __init__(self, *, invalid_review: bool = False) -> None:
        self.invalid_review = invalid_review
        self.synthesis_attempts = 0
        self.review_attempts = 0

    def __call__(self, request: ModelRequest[Any]) -> BaseModel:
        context = json.loads(request.prompt)
        if request.operation == "plan":
            return InvestigationPlan(checks=())
        if request.operation == "synthesis":
            self.synthesis_attempts += 1
            if self.synthesis_attempts == 1:
                evidence_id = "ev_9999"
            else:
                evidence_id = next(
                    observation["evidence_id"]
                    for observation in context["observations"]
                    if observation["verdict"] == "deviating" and observation["signal"] != "unmatched_calls"
                )
            return SynthesisResponse(
                hypothesis="Synthetic model explanation",
                hypotheses=tuple(
                    HypothesisWording(
                        rank=rank,
                        statement=f"Synthetic explanation for rank {rank}",
                        evidence_ids=(evidence_id,),
                        counter_evidence_ids=(),
                        alternative_or_missing_check="Inspect the named service logs",
                    )
                    for rank in context["required_hypothesis_ranks"]
                ),
                alternatives=("Inspect the named service logs",),
            )
        assert request.operation == "review"
        self.review_attempts += 1
        verdicts = [
            ClaimReview(
                claim_id=claim["claim_id"],
                supported=True,
                citations=tuple(
                    CitationReview(evidence_id=evidence_id, role=role, relevant=True)
                    for role, field in (("supporting", "supporting"), ("counter", "counter"))
                    for evidence_id in claim[field]
                ),
            )
            for claim in context["claims"]
        ]
        if self.invalid_review and self.review_attempts == 1:
            first = verdicts[0]
            verdicts[0] = first.model_copy(
                update={
                    "citations": (
                        *first.citations,
                        CitationReview(evidence_id="ev_9999", role="supporting", relevant=True),
                    )
                }
            )
        return ReviewResponse(verdicts=tuple(verdicts))


async def test_agent_shares_resources_and_uses_the_public_worker_path(
    tmp_path: Path, dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("case_a", "case_b"):
        slow_cart(tmp_path / "blind" / "dev" / name)
    model = FakeModel(AgentReplies())
    migrate_calls = graph_calls = attempt_calls = 0
    job_ids: list[UUID] = []
    real_migrate, real_build_graph = arms.migrate, arms.build_graph
    real_begin, real_attempt = arms.begin, arms.worker_main.run_attempt

    async def counted_migrate(url: str) -> list[str]:
        nonlocal migrate_calls
        migrate_calls += 1
        return await real_migrate(url)

    def counted_graph(*args: Any, **kwargs: Any) -> Any:
        nonlocal graph_calls
        graph_calls += 1
        return real_build_graph(*args, **kwargs)

    async def targeted_begin(
        pool: Any, worker: str, lease_seconds: float, *, job_id: UUID | None = None
    ) -> Any:
        assert job_id is not None
        job_ids.append(job_id)
        return await real_begin(pool, worker, lease_seconds, job_id=job_id)

    async def counted_attempt(*args: Any, **kwargs: Any) -> None:
        nonlocal attempt_calls
        attempt_calls += 1
        await real_attempt(*args, **kwargs)

    monkeypatch.setattr(arms, "migrate", counted_migrate)
    monkeypatch.setattr(arms, "build_graph", counted_graph)
    monkeypatch.setattr(arms, "begin", targeted_begin)
    monkeypatch.setattr(arms.worker_main, "run_attempt", counted_attempt)

    path = await run_split(
        "agent",
        "dev",
        tmp_path,
        guard=Guard(tmp_path),
        model=model,
        database_url=dsn,
        concurrency=2,
    )
    predictions = read_predictions(path)

    assert [prediction.case_id for prediction in predictions] == ["case_a", "case_b"]
    assert all(prediction.state == "complete" for prediction in predictions)
    assert all(prediction.concurrency == 2 and prediction.wall_ms > 0 for prediction in predictions)
    assert all(prediction.available_evidence_ids for prediction in predictions)
    assert all(prediction.input_tokens > 0 and prediction.cost_usd > 0 for prediction in predictions)
    assert sum(prediction.invalid_citations for prediction in predictions) == 1
    assert all(prediction.served_models == ["fake-revision-1"] for prediction in predictions)
    assert all(trajectory_errors(prediction) == [] for prediction in predictions)
    assert (migrate_calls, graph_calls, attempt_calls) == (1, 1, 2)
    assert len(set(job_ids)) == 2

    async with await connect(dsn) as conn:
        row = await fetch_one(
            conn,
            "SELECT (SELECT count(*) FROM reports) AS reports, "
            "(SELECT count(*) FROM jobs_outbox WHERE state = 'succeeded') AS succeeded, "
            "(SELECT count(*) FROM tenants WHERE left(name, 5) = 'eval-') AS tenants, "
            "(SELECT count(*) FROM checkpoints.checkpoints) AS checkpoints",
        )
    assert row is not None
    assert dict(row) == {"reports": 2, "succeeded": 2, "tenants": 2, "checkpoints": 0}


async def test_agent_preserves_repeated_synthesis_and_review_fabrication(
    tmp_path: Path, dsn: str
) -> None:
    slow_cart(tmp_path / "blind" / "dev" / "case_a")
    model = FakeModel(AgentReplies(invalid_review=True))

    path = await run_split("agent", "dev", tmp_path, guard=Guard(tmp_path), model=model, database_url=dsn)
    [prediction] = read_predictions(path)

    assert prediction.state == "insufficient_evidence"
    assert prediction.invalid_citation_ids == ["ev_9999", "ev_9999"]
    assert prediction.invalid_citations == 2
    assert prediction.served_models == ["fake-revision-1"]
    async with await connect(dsn) as conn:
        rows = await fetch_all(
            conn, "SELECT operation, invalid_citation_ids FROM model_calls ORDER BY seq"
        )
    assert any(
        row["operation"] == "review" and row["invalid_citation_ids"] == ["ev_9999"] for row in rows
    )


async def test_failed_agent_preserves_all_incurred_history(
    tmp_path: Path, dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow_cart(tmp_path / "blind" / "dev" / "case_a")

    def reply(request: ModelRequest[Any]) -> BaseModel | None:
        return InvestigationPlan(checks=()) if request.operation == "plan" else None

    model = FakeModel(reply, invalid_citation_ids=("ev_9999",))
    real_attempt = arms.worker_main.run_attempt

    async def fail_after_report(*args: Any, **kwargs: Any) -> None:
        await real_attempt(*args, **kwargs)
        raise RuntimeError("post-report failure")

    monkeypatch.setattr(arms.worker_main, "run_attempt", fail_after_report)
    path = await run_split("agent", "dev", tmp_path, guard=Guard(tmp_path), model=model, database_url=dsn)
    [prediction] = read_predictions(path)

    assert (prediction.state, prediction.error) == ("failed", "RuntimeError")
    assert len(model.requests) == 3
    assert prediction.invalid_citation_ids == ["ev_9999", "ev_9999", "ev_9999"]
    assert prediction.invalid_citations == 3
    assert (prediction.input_tokens, prediction.output_tokens, prediction.cost_usd) == (
        33,
        21,
        Decimal("0.06"),
    )
    assert prediction.served_models == ["fake-revision-1"]
    assert prediction.available_evidence_ids
    assert prediction.tool_calls == len(prediction.trajectory) >= 4
    assert prediction.wall_ms > 0
    assert trajectory_errors(prediction) == []


def controlled_prediction(context: ArmContext) -> Prediction:
    return Prediction(
        case_id=context.case_id,
        arm="controlled",
        run_id=context.run_id,
        state="insufficient_evidence",
        suspected_service=None,
        tool_calls=4,
        trajectory=[TrajectoryCall(tool=tool, round=1) for tool in DEFAULT_COLLECTORS],
        wall_ms=0,
    )


async def test_bounded_concurrency_finishes_out_of_order_but_appends_in_input_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    active = most = 0
    finished: list[str] = []

    async def controlled(context: ArmContext) -> Prediction:
        nonlocal active, most
        active += 1
        most = max(most, active)
        try:
            await asyncio.sleep(0.15 if context.case_id == "case_a" else 0.01)
            finished.append(context.case_id)
            return controlled_prediction(context)
        finally:
            active -= 1

    monkeypatch.setattr(run_module, "ARMS", {"controlled": controlled})
    for name in ("case_a", "case_b"):
        write_case(tmp_path / "blind" / "dev" / name)
    predictions = read_predictions(
        await run_split("controlled", "dev", tmp_path, guard=Guard(tmp_path), concurrency=2)
    )

    assert finished == ["case_b", "case_a"]
    assert [prediction.case_id for prediction in predictions] == ["case_a", "case_b"]
    assert most == 2
    assert all(prediction.concurrency == 2 for prediction in predictions)


async def test_outer_wall_time_includes_semaphore_queue_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def controlled(context: ArmContext) -> Prediction:
        await asyncio.sleep(0.06)
        return controlled_prediction(context)

    monkeypatch.setattr(run_module, "ARMS", {"controlled": controlled})
    for name in ("case_a", "case_b"):
        write_case(tmp_path / "blind" / "dev" / name)
    first, second = read_predictions(
        await run_split("controlled", "dev", tmp_path, guard=Guard(tmp_path), concurrency=1)
    )

    assert first.wall_ms >= 50
    assert second.wall_ms >= 100, "the second case includes its queue wait as well as its own call"
