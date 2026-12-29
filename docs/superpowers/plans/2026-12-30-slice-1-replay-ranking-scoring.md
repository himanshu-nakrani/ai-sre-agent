# Slice 1: Replay, Ranking and Scoring Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Score baseline 1 (deviation ranking, no model) end to end on the 30 dev cases of RE2-OB.

**Architecture:** An exporter turns each RE2-OB case into canonical parquet with the label sealed elsewhere. A replay
backend serves those files behind the same protocol the live adapters will use. Pure functions summarise telemetry,
compare windows and rank services. A runner writes label-free predictions, and a separate scorer joins them to the key.

**Tech Stack:** Python 3.13, polars, pydantic, pytest, hypothesis.

**Spec:** `docs/SPEC.md` §5.4, §8.1, §8.2, §11.1-11.5; readings of it in `docs/DECISIONS.md` §1-4.

## Global Constraints

- Baseline 30 min pre-onset, incident window 10 min post-onset, 1-minute buckets, sustained means ≥3 consecutive buckets.
- Every aggregate records its sample size; insufficient buckets are partial and excluded from "sustained" claims.
- Score is `w1*earliness + w2*path_coverage + w3*corroboration - w4*counter_evidence`; a change contributes zero.
- 30 dev / 60 locked. Locked cases are never exported, run or scored without a matching freeze record.
- No label, fault name, archive path or injection time inside `.data/blind/`.
- Nothing outside `sre_agent.evals` and `sre_agent.cli` imports `sre_agent.evals`.
- Commit each task as it lands, on `build/v1`. Nothing is pushed unless the owner asks.

## Review Focus

- A case whose telemetry stops early (`checkoutservice_cpu/2`, 209 s after injection): flagged partial, no crash.
- A service with no `_error` column: error rate is missing, never 0%.
- A zero baseline (disk I/O 0 → 1e10): deviates, with no division by zero and no infinite ratio in JSON.
- A slow network on the caller (`recommendationservice_delay`): the caller is ranked first, not its callee.
- Two export runs over the same archive: byte-identical alerts and keys.

---

### Task 1: Canonical records and window comparison

**Files:** Create `src/sre_agent/telemetry/records.py`, `src/sre_agent/domain/windows.py`; Test `tests/domain/test_windows.py`

**Interfaces — Produces:**
- `records.METRICS | SPANS | LOGS | CHANGES: pl.Schema`, `records.SIGNALS: tuple[str, ...]`
- `WindowSpec(onset: int, step: int = 60, baseline: int = 30, incident: int = 10)` with `.start`, `.end`, `.index(ts)`
- `Margin(relative: float, absolute: float)`, `MARGINS: Mapping[str, Margin]`
- `compare(values: Sequence[float | None], samples: Sequence[int], spec, margin, *, min_samples: int) -> Comparison`
- `Comparison(verdict: Literal["deviating","healthy","insufficient"], baseline, incident, peak, first: int | None, last: int | None, run: int, baseline_buckets, incident_buckets, samples, partial: bool, notes: tuple[str, ...])`

- [ ] **Step 1: Tests**: three consecutive exceedances deviate and two do not; an unusable bucket breaks a run; a run
  may start before the onset but must touch the incident window; relative and absolute margins are both required; zero
  baseline; fewer than 5 baseline or 3 incident buckets is `insufficient`; 14 of 30 baseline buckets is `partial`;
  hypothesis: scaling a flat series never deviates, and adding a decrease never deviates.
- [ ] **Step 2:** `uv run pytest tests/domain/test_windows.py` fails on import.
- [ ] **Step 3:** Implement. **Step 4:** tests pass.

### Task 2: Telemetry summaries (shared by replay and live)

**Files:** Create `src/sre_agent/telemetry/backend.py`, `src/sre_agent/tools/results.py`, `src/sre_agent/tools/summarise.py`; Test `tests/tools/test_summarise.py`

**Interfaces — Produces:**
- `TelemetryBackend` protocol: `metrics(services, signals, start, end)`, `spans(services, start, end)`,
  `logs(services, start, end)`, `changes(services, start, end)`; raises `SourceUnavailable(reason)`
- pydantic results `MetricWindow`, `TraceSample`, `LogSearch`, `ChangeList`, each with `start, end, step, data_until`
- `summarise_metrics`, `summarise_spans`, `summarise_logs`: pure, frame in, result out

- [ ] **Step 1: Tests** on hand-built frames: per-bucket sample counts; gap = client − matched server duration; an error
  is counted at the deepest errored span; a client error with no errored server span is an edge error; self time is
  withheld when the service has parentless client spans; unmatched calls are counted; log templates mask ids and numbers;
  RPC-failure lines are classed `dependency`.
- [ ] **Step 2:** fails on import. **Step 3:** Implement. **Step 4:** passes.

### Task 3: Observations and ranking

**Files:** Create `src/sre_agent/domain/observation.py`, `src/sre_agent/evidence/observe.py`, `src/sre_agent/domain/ranking.py`; Test `tests/domain/test_ranking.py`, `tests/evidence/test_observations.py`

**Interfaces — Consumes:** Task 1 `compare`, Task 2 results. **Produces:**
- `Observation(source, source_event_id, service, peer, signal, verdict, first, last, summary, sample_size, partial, data)`
- `observe(result, spec) -> list[Observation]` for each of the four result types
- `Weights(earliness, path_coverage, corroboration, counter_evidence)`, `WEIGHTS`
- `rank(observations, spec, *, failed_sources=frozenset(), weights=WEIGHTS) -> list[Candidate]`
- `Candidate(service, score, terms, first, supporting, counter, propagated_from, failure_mode)`

- [ ] **Step 1: Tests**: the shared vertex of failing edges wins over its callees; a caller whose only failing edge is to
  the culprit is propagated; payment error origin beats checkout and frontend; a change adds 0 to every score; a service
  with no deviation is not a candidate; ranking does not depend on observation order (hypothesis).
- [ ] **Step 2:** fails. **Step 3:** Implement. **Step 4:** passes.

### Task 4: Blind export and sealed key

**Files:** Create `src/sre_agent/evals/export.py`, `src/sre_agent/evals/guard.py`; Test `tests/evals/test_export.py`, `tests/evals/test_guard.py`

**Interfaces — Produces:**
- `.data/blind/{split}/{case_id}/{metrics,spans,logs}.parquet` and `alert.json`; `.data/sealed/{split}.json`
- `export_split(archive, out, split)`; `alert_for(case_id, inject_time) -> dict`
- `guard.require(split)`, `guard.freeze(note)`, `guard.record_run(split, arm)`; `LockedSplitError`

- [ ] **Step 1: Tests** against a tiny synthetic archive: stray `multi-source-data` is ignored; null `time` rows are
  dropped; missing `_error`, `_diskio` and `log_template` columns are tolerated; no blind file contains a fault name, the
  injection time or an archive path; locked export raises `LockedSplitError` without a freeze and after a source change.
- [ ] **Step 2:** fails. **Step 3:** Implement. **Step 4:** passes. **Step 5:** export dev and check 30 cases.

### Task 5: Replay backend, runner and scorer

**Files:** Create `src/sre_agent/telemetry/replay.py`, `src/sre_agent/evals/run.py`, `src/sre_agent/evals/score.py`, `src/sre_agent/cli.py`; Test `tests/telemetry/test_replay.py`, `tests/evals/test_score.py`, `tests/test_boundaries.py`

**Interfaces — Produces:**
- `ReplayBackend(root: Path)` implementing `TelemetryBackend`
- `sre-agent eval export|run|score --split dev --arm deviation`
- predictions JSONL `{case_id, arm, suspected_service, state, candidates, wall_ms}`; the scorer adds labels

- [ ] **Step 1: Tests**: an absent file raises `SourceUnavailable`; abstention scores as a miss and stays in the
  denominator; a missing prediction is an error, not a skip; Wilson interval and per-fault denominators are reported;
  no module outside `evals` and `cli` imports `evals`.
- [ ] **Step 2:** fails. **Step 3:** Implement. **Step 4:** passes.
- [ ] **Step 5:** `uv run sre-agent eval run --split dev --arm deviation && uv run sre-agent eval score --split dev --arm deviation`
  prints a 30-case table. This is the slice's exit criterion.
