"""What an arm said about a case. Written without the label; the scorer adds that later."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, model_validator


class RankedService(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    service: str
    score: float
    terms: dict[str, float] = {}
    propagated_from: str | None = None


class TrajectoryCall(BaseModel):
    """One attempted collector call, in execution order."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tool: str
    round: int


class Prediction(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: str
    arm: str
    run_id: str
    state: Literal["complete", "partial", "insufficient_evidence", "failed"]
    suspected_service: str | None
    failure_mode: str | None = None
    candidates: list[RankedService] = []
    evidence_ids: list[str] = []
    counter_evidence_ids: list[str] = []
    available_evidence_ids: list[str] = []
    invalid_citation_ids: list[str] = []
    served_models: list[str] = []
    policy_errors: list[str] = []
    failed_sources: list[str] = []
    tool_calls: int = 0
    trajectory: list[TrajectoryCall] = []
    rounds: int = 1
    concurrency: int = 1
    wall_ms: int
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: Decimal = Decimal(0)
    error: str | None = None

    @model_validator(mode="after")
    def _names_a_service_only_as_an_answer(self) -> Self:
        if self.state in ("insufficient_evidence", "failed") and self.suspected_service is not None:
            raise ValueError(f"{self.state} may not name a service")
        return self

    @property
    def invalid_citations(self) -> int:
        """One entry per fabricated citation attempt, including repeated attempts.

        Arms append final-report invalid IDs when they are not already present in model-call history.
        Valid-but-unexposed IDs and citation-policy conflicts are trajectory errors, not fabrication.
        """
        return len(self.invalid_citation_ids)


def append_prediction(path: Path, prediction: Prediction) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        f.write(prediction.model_dump_json() + "\n")


def read_predictions(path: Path) -> list[Prediction]:
    return [Prediction.model_validate_json(line) for line in path.read_text().splitlines() if line.strip()]


def latest_run(data_dir: Path, split: str, arm: str) -> Path:
    runs = sorted((data_dir / "runs" / split / arm).glob("*.jsonl"))
    if not runs:
        raise FileNotFoundError(f"arm {arm!r} has not been run on the {split} split")
    return runs[-1]
