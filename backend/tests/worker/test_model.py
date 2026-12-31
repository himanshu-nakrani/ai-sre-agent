"""Scripted models through the real worker, graph, MCP tools, and Postgres ledger."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any, cast
from uuid import UUID

from pydantic import BaseModel

from sre_agent.agent.planning import InvestigationPlan
from sre_agent.agent.synthesis import (
    CitationReview,
    ClaimReview,
    HypothesisWording,
    ReviewResponse,
    SynthesisResponse,
)
from sre_agent.domain.model_call import ModelCallRecord
from sre_agent.model.types import ModelRequest, ModelResult
from sre_agent.worker.main import Worker
from tests.worker.conftest import Shop


class ScriptedModel:
    model_id = "scripted"
    model_revision = "scripted-v1"

    def __init__(self, *, fabricate: bool = False) -> None:
        self.fabricate = fabricate
        self.requests: list[ModelRequest[Any]] = []

    async def complete[ModelT: BaseModel](self, request: ModelRequest[ModelT]) -> ModelResult[ModelT]:
        self.requests.append(request)
        value: BaseModel
        if request.operation == "plan":
            value = InvestigationPlan(checks=())
        elif request.operation == "synthesis":
            value = _synthesis(request.prompt, self.fabricate)
        else:
            value = _review(request.prompt)
        return ModelResult(
            value=cast(ModelT, value),
            record=ModelCallRecord(
                operation=request.operation,
                model_id=self.model_id,
                model_revision=self.model_revision,
                served_model=self.model_revision,
                prompt_revision=request.prompt_revision,
                status="ok",
                input_tokens=11,
                output_tokens=7,
                cost_usd=Decimal("0.01"),
            ),
        )


def _synthesis(prompt: str, fabricate: bool) -> SynthesisResponse:
    payload = json.loads(prompt)
    observations = payload["observations"]

    def supporting(rank: int) -> tuple[str, ...]:
        if rank == 1 and fabricate:
            return ("ev_9999",)
        chosen = next(
            item
            for item in observations
            if item["signal"] != "unmatched_calls" and item["verdict"] != "insufficient"
        )
        return (chosen["evidence_id"],)

    return SynthesisResponse(
        hypothesis="Scripted top-level diagnosis",
        hypotheses=tuple(
            HypothesisWording(
                rank=rank,
                statement=f"Scripted explanation for rank {rank}",
                evidence_ids=supporting(rank),
                counter_evidence_ids=(),
                alternative_or_missing_check="Check another independent source",
            )
            for rank in payload["required_hypothesis_ranks"]
        ),
        alternatives=("Another service remains possible",),
    )


def _review(prompt: str) -> ReviewResponse:
    payload = json.loads(prompt)
    return ReviewResponse(
        verdicts=tuple(
            ClaimReview(
                claim_id=claim["claim_id"],
                supported=True,
                citations=tuple(
                    CitationReview(evidence_id=evidence_id, role=role, relevant=True)
                    for role in ("supporting", "counter")
                    for evidence_id in claim[role]
                ),
            )
            for claim in payload["claims"]
        )
    )


async def run_model(shop: Shop, model: ScriptedModel) -> UUID:
    incident = await shop.alert()
    worker = Worker(shop.settings, open_tools=shop.tools.open, name="w1", model=model)
    await shop.run(worker, lambda: shop.ended(incident))
    return incident


async def test_model_worker_preserves_provenance_citations_and_round_two(shop: Shop) -> None:
    incident = await run_model(shop, ScriptedModel())
    found = await shop.read(incident)
    report = found["report"]
    made = report["provenance"]

    assert (report["state"], report["suspected_service"]) == ("complete", "payment")
    assert made["model_id"] == "scripted"
    assert made["model_revision"] == "scripted-v1"
    assert made["served_model"] == "scripted-v1"
    assert made["prompt_revision"].startswith("synthesis-v1-")
    assert made["token_usage"] == {"input": 33, "output": 21}
    assert made["cost_usd"] == Decimal("0.03")
    assert [call["operation"] for call in made["model_calls"]] == ["plan", "synthesis", "review"]
    assert report["evidence_ids"] == report["hypotheses"][0]["evidence_ids"]
    assert set(report["evidence_ids"]) <= {o["evidence_id"] for o in found["observations"]}

    rounds = await shop.all("SELECT round, count(*) AS n FROM tool_calls GROUP BY round ORDER BY round")
    assert rounds == [{"round": 1, "n": 4}, {"round": 2, "n": 1}]
    actors = await shop.all("SELECT DISTINCT actor, trace_id FROM tool_calls")
    assert actors == [{"actor": "w1", "trace_id": "trace-1"}]
    calls = await shop.all("SELECT operation, status FROM model_calls ORDER BY seq")
    assert calls == [
        {"operation": "plan", "status": "ok"},
        {"operation": "synthesis", "status": "ok"},
        {"operation": "review", "status": "ok"},
    ]


async def test_fabricated_citations_abstain_but_remain_in_provenance(shop: Shop) -> None:
    incident = await run_model(shop, ScriptedModel(fabricate=True))
    report = (await shop.read(incident))["report"]
    made = report["provenance"]

    assert (report["state"], report["suspected_service"]) == ("insufficient_evidence", None)
    assert report["cut_short"] == "model_unavailable"
    assert report["hypotheses"] == []
    assert report["evidence_ids"] == []
    assert "Citation review failed after one regeneration" in report["warnings"][-1]
    assert [call["operation"] for call in made["model_calls"]] == ["plan", "synthesis", "synthesis"]
    synthesized = [call for call in made["model_calls"] if call["operation"] == "synthesis"]
    assert all(call["invalid_citation_ids"] == ["ev_9999"] for call in synthesized)
    stored = await shop.all(
        "SELECT invalid_citation_ids FROM model_calls WHERE operation = 'synthesis' ORDER BY seq"
    )
    assert stored == [{"invalid_citation_ids": ["ev_9999"]}, {"invalid_citation_ids": ["ev_9999"]}]
