# Slice 4: Model Investigation, Synthesis and Citation Review

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add bounded model planning, wording, and citation review without giving the model control of ranking, tool arguments, remediation, or report metadata.

**Architecture:** One typed `ModelClient` sits behind planning, synthesis, and review. Default collectors always run. Focused checks are validated against inventory and the comparison grid. A named executable next check can add round two within eight calls/two rounds. Model attempts and invalid citation occurrences are stored in Postgres before the report.

**Tech Stack:** Python 3.13, Anthropic SDK 2.25, LangGraph, Postgres, Pydantic, pytest.

**Spec:** `docs/SPEC.md` SRE-02, SRE-03, SRE-07, §5.3, §8.4-8.6, §9-10, §12 week 4.

## Global Constraints

- Deterministic ranking, service, fault interval, and confidence band do not change.
- Only post-storage `Observation.evidence_id` values are citable; `source_event_id` is never a citation.
- Model text is bounded and quoted. Alert-controlled fields are redacted. Citation IDs in prose are forbidden.
- Alternatives and missing-check text receive reviewer coverage.
- Invalid output gets one retry; citation failure gets one regeneration, then abstention.
- A recorded attempt is never repeated on resume. Re-entry saves a deterministic partial or abstaining report.
- Exact served model revision must match configuration. Gateway credentials and URL secrets are forbidden.
- No real provider call or locked-split access is needed for the test suite.

### Task 1: Typed provider adapter and configuration

**Files:** `model/types.py`, `model/execute.py`, `model/anthropic.py`, `model/factory.py`, `settings.py`.

- [x] Typed structured output, exact revision, timeout, token usage, and six-decimal cost accounting.
- [x] Family/revision/gateway freeze identity and actual served-model verification.
- [x] HTTPS for remote gateways; no URL userinfo, queries, or fragments; secrets hidden from representations.
- [x] Stable call identity and duplicate suppression before provider I/O.

### Task 2: Validated planning and adaptive collection

**Files:** `agent/planning.py`, `agent/graph.py`, `agent/collect.py`.

- [x] Default four collectors always run; at most two focused checks are semantically validated.
- [x] Metric, trace, and log calls stay on the comparison grid; unapproved services and tools are refused.
- [x] Only an executable named next check triggers round two; eight-call/two-round limits remain enforced.
- [x] Alert fingerprints/routes are redacted and an absent route remains `null`.
- [x] Planner history prevents a second provider call on resume.

### Task 3: Bounded synthesis and citation review

**Files:** `agent/synthesis.py`, `agent/wording.py`.

- [x] At most five observations per source, with safe quoted summaries and no raw payloads.
- [x] Model wording cannot change rank, service, interval, band, or deterministic ranking.
- [x] Structured citations are checked against prompt-supplied, post-storage IDs.
- [x] Top-level and hypothesis claims, alternatives, and missing checks have exact reviewer coverage.
- [x] Reviewer-invented IDs and repeated invalid attempts are preserved in provenance.
- [x] Report top-level citations exactly match the reviewed rank-one citations.

### Task 4: Durable provenance and failure behavior

**Files:** `db/model_calls.py`, `db/reports.py`, `db/investigations.py`, `db/migrations/0003_model_and_audit.sql`, `worker/main.py`.

- [x] Model attempts survive restart and obey the same lease fence as evidence writes.
- [x] Logical call insertion is idempotent and emits only one audit event.
- [x] Reports snapshot configured and served model identities, prompt revisions, tokens, cost, and invalid attempts.
- [x] Report persistence rejects citations outside the same investigation.
- [x] Timeout/repeated-failure paths skip new model calls and save deterministic partial reports.
- [x] Tool calls record worker actor and trace ID.

### Task 5: Verification

- [x] SDK adapter: 12 focused tests passed.
- [x] Synthesis/review: 14 focused tests passed before integration regressions were added.
- [x] Real-worker model integration: accepted prose, round two, provenance, and fabrication abstention passed.
- [x] Independent-review repair checkpoint: **84 passed in 3.90 s**, including redaction, prose/reviewer citations, resume, served-model identity, freeze identity, and database idempotency.
- [x] Scoped Ruff and mypy checks passed after the repair checkpoint.
