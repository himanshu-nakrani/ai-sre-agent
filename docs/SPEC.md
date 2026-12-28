# Autonomous AI SRE Agent — Specification

| Field | Value |
|---|---|
| Status | Draft v1, pre-implementation; all thresholds below are targets, not measured results |
| Owner | Himanshu Nakrani (solo builder) |
| Repo | `himanshu-nakrani/ai-sre-agent` (private) |
| Stack | FastAPI, Next.js, Postgres + pgvector, LangGraph (planner), MCP (tools), object storage for trace samples |
| Sibling projects | Aegis (visual agent workbench), Sourceful (RAG), `llm-eval-platform`, `multi-agent-execution`, `llm-gateway` |
| Primary demo surface | OpenTelemetry Demo / Online Boutique checkout incidents, replayed offline |

## 1. Problem and users

### 1.1 Problem

An on-call SRE paged for a checkout alert must answer three questions fast:

1. Which service failed first?
2. What is the user-visible impact (which route, since when)?
3. What is the next check that would confirm or refute the leading explanation?

The evidence is scattered across traces, metric dashboards, logs, and deploy/change
history. Two different faults can produce the identical symptom ("checkout is broken")
while needing opposite responses — e.g. a payment service that is up but erroring vs.
a payment service that is unreachable. Today the responder manually correlates these
sources under time pressure, and the reasoning trail is usually lost.

### 1.2 Product in one line

Alert in → time-ordered, auditable investigation out: a ranked set of explanations,
each linked to concrete observations and counter-evidence, that an incident commander
can accept, correct, or reject.

### 1.3 Users

| User | Need | What they get |
|---|---|---|
| On-call SRE / incident commander | First failing service, impact, next check, in <2 minutes | Incident view + ranked hypotheses with cited evidence |
| Secondary responder / handover recipient | What was already checked and ruled out | Time-ordered evidence timeline + handover note |
| Platform / reliability lead (later) | Recurring fault classes, diagnosis quality over time | Reviewed-case history, eval breakdowns by fault class |
| The builder (portfolio) | Demonstrable, honestly-evaluated agent system | Replayable incidents, locked-set eval, abstention case |

### 1.4 Design stance

- **Diagnosis, not remediation, in v1.** Read-only tools only. No unattended
  production changes, ever, in this project's scope.
- **Evidence before narrative.** Every claim in a report cites observation IDs that
  exist in the store. Invented citations are a hard failure, not a quality ding.
- **Abstention is a first-class outcome.** "Insufficient evidence + next diagnostic
  query" beats a confident wrong service name.
- **Deterministic where possible.** Collection, windowing, ranking features, and
  citation checking are code; the model plans and synthesises within bounds.

## 2. Non-goals

- No unattended or auto-approved production remediation (restart, rollback, scale,
  config change). Lab-only approved actions are a later phase (§4, SRE-04).
- No general-purpose observability platform: no custom dashboards, alerting rules
  engine, or log search UI beyond the incident view.
- No second cluster / multi-cloud ingestion in v1. One instrumented shop plus a
  replay adapter first.
- No runbook retrieval in v1 (deferred until after the diagnosis gate, §11.5).
- No paging/escalation logic; the system consumes alerts, it does not route them.
- No claim that benchmark diagnosis time equals real-world MTTR improvement.
- No training/fine-tuning of models; hosted model via `llm-gateway` conventions.

## 3. User scenarios

### 3.1 Primary: checkout alert triage

1. An alert fires for elevated checkout errors. It is POSTed to the API (§7) and an
   incident is created (or correlated into an existing one, SRE-01).
2. The commander opens the incident queue, ordered by severity then age, and opens
   the incident.
3. The incident view shows: affected route, first abnormal timestamp, recent changes
   (deploys/config) in the window, investigation state, and — once ready — ranked
   explanations. Each explanation links to the observations supporting it and lists
   counter-evidence / missing checks.
4. The commander accepts, corrects, or rejects the leading hypothesis, optionally
   adds a handover note, and records the final label (SRE-05). The prediction and
   the human label are stored separately.

### 3.2 Worked incident pair (the canonical demo)

Both faults break checkout in the OpenTelemetry Demo; the agent must distinguish
them, and the fault flag is **hidden from the agent** (never present in tool
responses, filenames, or prompts):

| | `paymentFailure` | `paymentUnreachable` |
|---|---|---|
| Symptom | Checkout errors | Checkout errors |
| Distinguishing evidence | Matching **server span exists**: payment service received the call ("Payment received") and errored | **Client-side connection failure** with a mismatched/unreachable destination; no corresponding server span |
| Correct first-failing service | Payment service (application error) | Payment path / connectivity to payment service |
| Trap | Blaming checkout/frontend because it surfaces the error | Treating missing server spans alone as proof — missing spans are **inconclusive** under incomplete tracing; the client connection error + destination mismatch is the positive evidence |

Acceptance for the demo: side-by-side replay of both incidents, correct
first-failing service in each, with the distinguishing observations cited and the
"missing spans alone are inconclusive" caveat visible in the unreachable case.

### 3.3 Abstention scenario

Telemetry for the suspected service is missing or contradictory (e.g. traces sampled
away, metrics source down). The report state is `insufficient_evidence`, names the
failed/unavailable sources, and proposes the single next diagnostic query that would
most reduce uncertainty. It does not name a culprit service as fact.

### 3.4 Handover scenario

Mid-incident, the commander writes a handover note attached to the current report
revision. The next responder sees: timeline, hypotheses with status
(accepted/corrected/rejected), checks already run (tool calls), and open next checks.

### 3.5 Replay / evaluation scenario

A labelled historical incident (RCAEval RE2-OB) is replayed through the same
pipeline with answer keys withheld. The system produces a report scored offline
(§11). Replay and live paths share code; only the tool adapters differ.

## 4. Functional requirements

Each requirement has acceptance criteria (AC) that are testable without a model
judge wherever possible.

### SRE-01 — Alert correlation

Alerts with the same tenant, environment, and fingerprint within a 5-minute window
correlate into one incident; first-seen and latest-seen timestamps are preserved.

- AC1: Two alerts, same (tenant, env, fingerprint), 3 minutes apart → one incident,
  `alert_count=2`, `first_seen_at` = first, `last_seen_at` = second.
- AC2: Same fingerprint, different environment → two incidents.
- AC3: Same fingerprint 6 minutes after the window anchor → new incident (window
  anchored at first alert, not sliding, to avoid indefinite merging; see §15).
- AC4: Duplicate delivery of the same alert (same Idempotency-Key) → same incident
  ID, no double count.

### SRE-02 — Investigation report

For the leading cause the report states: suspected service, fault interval,
evidence IDs, and at least one alternative explanation or missing check.

- AC1: Report schema validates (§7.4); `evidence_ids` non-empty for any
  non-abstaining report; every ID resolves to a stored observation for that incident.
- AC2: At least one alternative hypothesis or explicit missing check is present.
- AC3: Fault interval start ≤ first abnormal timestamp + tolerance, and is derived
  from observations, not from the alert time alone.
- AC4: Recent deploy/change appears as a *hypothesis* only; it is promoted to
  leading cause only when an observation links it (e.g. error onset after deploy
  on the changed service, version-tagged spans).

### SRE-03 — Uncertainty and abstention

When evidence is insufficient or contradictory, output `insufficient_evidence`
plus the next diagnostic query, and show which sources failed.

- AC1: With trace source forced to fail and metrics ambiguous, report abstains,
  lists `failed_sources: ["trace_sample"]`, and includes a concrete `next_check`
  (tool + parameters), not generic advice.
- AC2: Abstaining reports have `suspected_service: null` (no hedged culprit).
- AC3: Partial data (e.g. truncated window) is flagged with sample sizes and a
  stale/partial-data warning rather than silently treated as complete.

### SRE-04 — Read-only v1; approved lab actions later

V1 tools are read-only. Later, lab-only actions require approval bound to incident,
target, parameters, and expiry (exact-action approval semantics reused from Aegis).

- AC1 (v1): Tool allowlist contains no mutating tool; a prompt/log line asking for
  a restart cannot produce a state change (tested in §11.4 adversarial set).
- AC2 (later): An approval is valid only for the exact (incident_id, action,
  target, params hash, expiry) approved; any change invalidates it.
- AC3 (later): Lab executor rechecks the live target immediately before acting and
  aborts if target state changed after approval; outcome is recorded on the incident.

### SRE-05 — Human label separation and reviewed-case retrieval

The engineer's final label is stored separately from the model prediction; only
reviewed cases enter historical retrieval.

- AC1: `reviews` rows reference a specific report revision; editing a review never
  mutates the original prediction row.
- AC2: Retrieval index (pgvector) contains only incidents with a completed review;
  unreviewed predictions are never retrieved as precedent.
- AC3: Accept / correct / reject are distinct review outcomes; "correct" requires
  the corrected service label.

### SRE-06 — Queue and incident view (UI)

- AC1: Queue sorted by severity desc, then age asc; filterable by state/environment.
- AC2: Incident view renders affected route, first abnormal timestamp, recent
  changes, ranked hypotheses with evidence links and counter-evidence, tool-call
  timeline, and review controls. Evidence links resolve to the observation detail.
- AC3: Investigation states (`queued/running/waiting/succeeded/failed/cancelled`)
  are visible and update without manual refresh (polling is acceptable in v1).

### SRE-07 — Durability and audit

- AC1: Killing the worker mid-investigation and restarting resumes from the last
  checkpoint and produces exactly one final report revision (no duplicates).
- AC2: Every report records wall time, tool failures, model identifier/revision,
  prompt/template revision, token usage, and cost.
- AC3: A report is saved even on timeout, marked partial, with whatever evidence
  was collected.

## 5. Architecture

### 5.1 Components

| Component | Tech | Responsibility |
|---|---|---|
| API | FastAPI (Lambda-compatible; deploy target decided in §15) | Validate alert, resolve tenant/roles server-side, write incident + outbox row in one Postgres transaction, return `202` + ID |
| Queue / outbox | Postgres outbox + worker polling (v1); SQS-compatible interface | At-least-once delivery; idempotent consumption keyed by incident + job type |
| Worker | Python, LangGraph | One planner node + deterministic collector nodes; checkpoint after each evidence batch |
| Tool layer | MCP servers (read-only) | `metric_window`, `trace_sample`, `search_logs`, `list_changes`; argument validation in code, not by the model |
| Store | Postgres + pgvector | Incidents, observations, hypotheses, reviews, jobs, events; embeddings for reviewed cases only |
| Object storage | S3-compatible | Large redacted trace samples; short-lived signed access; summaries survive expiry |
| Model access | Via `llm-gateway` conventions | Single entry point for model calls, cost accounting, revision pinning |
| Web UI | Next.js | Queue, incident view, evidence viewer, review + handover |
| Eval harness | `llm-eval-platform` patterns | Replay, scoring, baselines, trajectory checks (Aegis-style) |

### 5.2 Data flow

```mermaid
flowchart LR
    A[Alert source] -->|POST /v1/incidents| API[FastAPI API]
    API -->|incident + outbox, one txn| PG[(Postgres + pgvector)]
    PG -->|outbox poll| W[Worker: LangGraph]
    W --> P[Planner node]
    P --> C[Deterministic collectors]
    C -->|MCP, allowlisted| T1[metric_window]
    C -->|MCP, allowlisted| T2[trace_sample]
    C -->|MCP, allowlisted| T3[search_logs]
    C -->|MCP, allowlisted| T4[list_changes]
    T1 & T2 & T3 & T4 --> OBS[Observations store]
    OBS --> R[Ranking + hypothesis synthesis]
    R --> V[Citation reviewer]
    V -->|report revision| PG
    PG --> UI[Next.js incident view]
    UI -->|accept / correct / reject| REV[Review API]
    REV --> PG
    OBS -.->|large redacted samples| S3[(Object storage)]
```

### 5.3 Investigation loop

1. **Intake.** API validates payload, resolves tenant/environment from credentials
   (never from the request body alone), correlates per SRE-01, writes incident +
   outbox, returns `202`.
2. **Plan.** Planner (model) receives bounded incident context — affected route,
   onset, service inventory for the environment — and emits a structured plan:
   which collectors, which services, which windows. Plan is schema-validated;
   invalid plans fall back to the default collector set.
3. **Collect (deterministic).** Collectors execute MCP tool calls with
   code-validated arguments. Service names must bind to the approved inventory for
   the incident's environment; queries are restricted to that environment. Each
   batch is checkpointed (observations persisted) before the next step.
4. **Compare windows.** For each candidate service/metric: 10 minutes post-onset
   vs. prior 30 minutes baseline. Record sample sizes, partial-window flags, and
   missing-data markers alongside every aggregate.
5. **Rank.** Deterministic scoring (§8.2) produces candidate ranking; the model
   synthesises structured hypotheses from bounded evidence (top observations, not
   raw dumps), each with supporting IDs, disproving observations, and alternatives.
6. **Review citations.** A reviewer step checks that cited IDs exist and that the
   cited observations actually support the claim (deterministic existence check
   first, model entailment check second). Invented IDs → hypothesis rejected and
   regenerated once, then abstention if still invalid.
7. **Persist report.** Report revision saved with full provenance (SRE-07 AC2),
   even on timeout (partial). State transitions emitted as events (§7.5).

Bounds: **max 8 tool calls and 2 investigation rounds** per incident in v1. Round 2
is triggered only by a named missing check from round 1. Budgets are enforced in
code, not by prompt instruction.

### 5.4 Replay adapter

The same worker runs against recorded telemetry: MCP tool implementations are
swapped for replay adapters reading the blind export (§11.2). No code path in the
planner/collectors may branch on "is this eval" — the adapter boundary is the only
difference, which is what makes eval results meaningful for the live path.

## 6. Data model

Postgres. All tables carry `tenant_id`; row-level scoping enforced in the API layer
(server-resolved tenant, §10). IDs are UUIDs unless noted; evidence IDs exposed to
the model/UI are stable short IDs (`ev_<seq>`) mapped to observation rows.

```sql
incidents(
  tenant_id, id, environment, fingerprint, service_hint, affected_route,
  severity, state,               -- queued|running|waiting|succeeded|failed|cancelled
  onset_at, first_seen_at, last_seen_at, alert_count,
  window_seconds, created_at, updated_at,
  PRIMARY KEY (tenant_id, id),
  UNIQUE (tenant_id, environment, fingerprint, correlation_bucket)
)
-- correlation_bucket = floor(epoch(first_seen)/300); lookup also checks prior bucket
-- edge so a 5-min window straddling a bucket boundary still correlates.

observations(
  tenant_id, incident_id, id, evidence_id,     -- evidence_id: ev_0001...
  source,                                      -- metric|trace|log|change
  source_event_id, service, observed_at, window_start, window_end,
  summary, payload_ref,                        -- object-storage key for large samples
  sample_size, partial boolean, redacted boolean,
  PRIMARY KEY (tenant_id, incident_id, id),
  UNIQUE (tenant_id, incident_id, source, source_event_id)  -- dedupe on resume/replay
)

hypotheses(
  tenant_id, incident_id, report_revision, rank, service,
  fault_start, fault_end, statement, confidence_band,  -- low|medium|high, not a fake probability
  evidence_ids text[], counter_evidence_ids text[],
  alternative_or_missing_check text,
  PRIMARY KEY (tenant_id, incident_id, report_revision, rank)
)

reports(
  tenant_id, incident_id, revision, state,     -- complete|partial|insufficient_evidence
  suspected_service, next_check jsonb, failed_sources text[],
  model_id, model_revision, prompt_revision,
  wall_time_ms, tool_failures jsonb, token_usage jsonb, cost_usd numeric,
  created_at,
  PRIMARY KEY (tenant_id, incident_id, revision)
)

reviews(
  tenant_id, incident_id, report_revision, reviewer_id,
  outcome,                                     -- accepted|corrected|rejected
  final_service_label, handover_note, created_at,
  PRIMARY KEY (tenant_id, incident_id, report_revision, reviewer_id)
)

tool_calls(
  tenant_id, incident_id, seq, tool_name, args_hash, args jsonb,
  status, latency_ms, error_code, checkpointed_at,
  PRIMARY KEY (tenant_id, incident_id, seq)
)

jobs_outbox(
  tenant_id, id, incident_id, job_type, idempotency_key,
  state, attempts, available_at, created_at,
  UNIQUE (tenant_id, idempotency_key)
)

events(
  tenant_id, id, incident_id, schema_revision, sequence,
  type, trace_id, payload jsonb, created_at,   -- no credentials/documents in payload
  UNIQUE (tenant_id, incident_id, sequence)
)

reviewed_case_embeddings(
  tenant_id, incident_id, embedding vector, final_service_label,
  fault_class, reviewed_at,
  PRIMARY KEY (tenant_id, incident_id)
)
-- populated only from completed reviews (SRE-05 AC2); ivfflat/hnsw index on embedding

approvals(  -- later phase, lab actions only (SRE-04)
  tenant_id, id, incident_id, action, target, params_hash,
  approved_by, expires_at, consumed_at, outcome
)
```

Indexes: `incidents(tenant_id, state, severity, first_seen_at)` for the queue;
`observations(tenant_id, incident_id, service, observed_at)`;
`events(tenant_id, incident_id, sequence)`; embedding index on
`reviewed_case_embeddings`. Retention: trace samples in object storage expire
(short-lived signed URLs); observation summaries and reports persist.

## 7. API contracts

### 7.1 Conventions (shared across sibling projects)

- Tenant and roles are **server-resolved** from credentials; clients never assert
  tenant in the body.
- Mutating endpoints accept `Idempotency-Key`; replays return the original result.
- Long jobs return `202` with state in
  `queued|running|waiting|succeeded|failed|cancelled`.
- Errors: `400` malformed, `401` unauthenticated, `403` forbidden (incl.
  cross-tenant), `404` not found, `409` conflict (stale revision / duplicate),
  `422` schema validation, `429` rate limited, `503` dependency unavailable.
  Every error body carries `correlation_id` and a stable machine `code`.
- Events carry stable ID, schema revision, per-incident sequence, and trace ID;
  no credentials or documents in event payloads.

### 7.2 Create / correlate incident

```http
POST /v1/incidents
Idempotency-Key: <uuid>

{
  "environment": "lab-shop-1",
  "fingerprint": "checkout-error-rate-high",
  "service": "checkout",
  "onset": "2026-12-29T03:00:00Z",
  "window_seconds": 600,
  "severity": "high",
  "affected_route": "POST /checkout"
}
→ 202 { "incident_id": "...", "state": "queued", "correlated": false }
```

If correlated into an existing incident (SRE-01), returns that incident's ID with
`correlated: true` and updated `alert_count`. `422` on unknown environment or
service not in inventory; `409` only for idempotency-key reuse with a different body.

### 7.3 Read incident

```http
GET /v1/incidents/{id}
→ 200 {
  "incident_id": "...", "state": "succeeded",
  "environment": "lab-shop-1", "affected_route": "POST /checkout",
  "first_abnormal_at": "...", "alert_count": 3,
  "recent_changes": [ { "service": "payment", "kind": "deploy", "at": "...", "evidence_id": "ev_0012" } ],
  "report": { ... §7.4 ... },
  "observations": [ { "evidence_id": "ev_0007", "source": "trace", "service": "payment",
                      "summary": "...", "partial": false } ],
  "tool_calls": [ { "seq": 1, "tool": "metric_window", "status": "ok", "latency_ms": 412 } ]
}
```

### 7.4 Report object

```json
{
  "incident_id": "inc_...",
  "revision": 1,
  "state": "complete",
  "suspected_service": "payment",
  "hypothesis": "Payment service received checkout calls and errored from 03:01Z; checkout errors are downstream of payment 5xx.",
  "fault_interval": { "start": "2026-12-29T03:01:00Z", "end": null },
  "evidence_ids": ["ev_0007", "ev_0009"],
  "counter_evidence_ids": ["ev_0015"],
  "alternatives": ["Frontend retry storm amplifying errors — no supporting observation yet"],
  "next_check": { "tool": "search_logs", "service": "payment", "query": "error level, 03:00–03:10Z" },
  "failed_sources": [],
  "action_permitted": false
}
```

`state: "insufficient_evidence"` ⇒ `suspected_service: null`, `next_check` required,
`failed_sources` populated. `action_permitted` is always `false` in v1.

### 7.5 Review and events

```http
POST /v1/incidents/{id}/reviews
{ "report_revision": 1, "outcome": "corrected",
  "final_service_label": "payment", "handover_note": "..." }
→ 201 { "review_id": "..." }        // 409 if revision is stale/superseded

GET /v1/incidents/{id}/events?after_sequence=12
→ 200 { "events": [ { "id": "...", "schema_revision": 1, "sequence": 13,
                      "type": "report.saved", "trace_id": "...", "payload": {} } ] }
```

## 8. Key algorithms and decisions

### 8.1 Window comparison

For each candidate service and signal (error rate, p95 latency, saturation):
baseline = 30 min pre-onset, incident window = 10 min post-onset, in 1-minute
buckets. A deviation is *sustained* if ≥3 consecutive buckets exceed the baseline
median by a pre-registered margin (relative + absolute floor, fixed before eval,
not tuned on the locked set). Every aggregate records sample size; buckets with
insufficient samples are marked partial and excluded from "sustained" claims.
First abnormal timestamp = first bucket of the earliest sustained deviation on the
affected path.

### 8.2 Ranking

Deterministic score per candidate service, computed in code:

```text
score = w1 * earliness          (earlier sustained deviation ranks higher)
      + w2 * path_coverage      (fraction of failing traces/routes through service)
      + w3 * corroboration      (independent sources agreeing: metrics+traces+logs)
      - w4 * counter_evidence   (healthy signals on the same service/window)
```

Weights are fixed on the dev set and frozen before the locked eval. The model does
not re-rank freely; it explains the ranking, may flag a ranking/evidence mismatch
as an alternative, and must cite IDs. A recent deploy contributes **zero** score by
itself (SRE-02 AC4) — it only matters via linked observations.

### 8.3 Decision: LangGraph vs Google ADK vs hand-rolled state machine

| Option | For | Against |
|---|---|---|
| **LangGraph (chosen)** | Checkpoint/resume per evidence batch is built in; graph shape (plan → collect → rank → review, ≤2 rounds) maps directly; interrupt-mid-run recovery is a designed feature, matching SRE-07 | Another framework beside ADK used elsewhere; graph state must be kept serialisable |
| Google ADK | Consistent with the rest of the stack/Aegis direction; good MCP support | Checkpoint semantics for long investigations less central; would need custom resume logic |
| Hand-rolled state machine | Full control, no framework lock-in, easy to reason about | Rebuilding checkpointing, retries, and resumability solo is exactly the undifferentiated work to avoid |

Revisit trigger: if ADK gains equivalent durable checkpointing, or LangGraph state
handling fights the evidence-store design, re-evaluate — the collector/ranking
code is framework-free so the swap is contained to the worker shell.

### 8.4 Decision: deterministic collectors vs free-form agent

Chosen: **one planner + deterministic collectors**. A free-form ReAct agent choosing
tools ad hoc is harder to bound (cost, latency), harder to eval (trajectory
variance), and easier to prompt-inject via log content. Deterministic collectors
guarantee the same evidence classes are checked every time, make the
metric-deviation baseline a strict subset of the agent (clean ablation), and keep
tool-call budgets enforceable. The model still earns its place: planning which
services/windows to prioritise, synthesising hypotheses, naming alternatives and
next checks. Trajectory evals (Aegis) assert the collector sequence and budget
compliance on every replay.

### 8.5 Decision: ranking heuristics vs LLM-only diagnosis

LLM-only over a fixed evidence dump is retained as a **baseline** (§11.3), not the
product: it cannot fetch missing evidence, its ranking is unauditable, and citation
hallucination risk is highest there. Heuristic ranking + model synthesis gives an
auditable score decomposition per candidate, which the UI shows.

### 8.6 Evidence bounding and citation integrity

The model receives bounded evidence: top-K observations per source with summaries,
never raw log/trace dumps. Output is structured (schema-validated). Citation
checking: (1) every cited ID exists for this incident — deterministic; (2) cited
observation supports the claim — reviewer model call with the observation text;
failure ⇒ regenerate once, then abstain. Sourceful's citation/abstention semantics
are the reference implementation pattern.

## 9. Failure modes and recovery

| Failure | Behaviour |
|---|---|
| Worker killed mid-investigation | Resume from last checkpoint; observation dedupe via `(source, source_event_id)` unique key; exactly one final report revision (SRE-07) |
| Tool source down / timeout | Recorded in `failed_sources` + `tool_calls`; investigation continues on remaining sources; abstain if the missing source was load-bearing (SRE-03) |
| Model timeout / invalid structured output | One retry with same bounded evidence; then partial report from deterministic ranking alone, marked partial |
| Investigation exceeds wall-clock budget | Save partial report with evidence so far; state `failed` only if no report could be produced |
| Duplicate alert delivery | Idempotency-Key + correlation bucket ⇒ same incident, no double investigation |
| Stale telemetry (ingestion lag) | Stale-data warning on report with data-as-of timestamp; windows flagged partial |
| Queue backlog | Severity/age ordering; `429`/`503` with correlation ID at intake rather than silent drops; concurrency cap protects p95 (§11) |
| Object-storage sample expired | Summary + metadata remain; UI shows "sample expired", report unaffected |
| Lab target changed after approval (later) | Executor aborts, records outcome, requires fresh approval (SRE-04 AC3) |

## 10. Security and privacy

- **Tool allowlist.** Only the four read-only MCP tools exist in the worker's
  registry in v1. There is no shell, no generic HTTP, no mutating tool to inject
  into. Later lab actions are separate tools behind Aegis-style exact-action
  approval (incident + target + params hash + expiry).
- **Environment scoping.** Every tool call is bound in code to the incident's
  tenant/environment; service names validated against the approved inventory for
  that environment. Model-supplied arguments are untrusted input: schema, range,
  and allowlist validation in code before execution.
- **Prompt injection via logs/traces.** Log lines and span attributes are data,
  never instructions: they enter prompts only as quoted, bounded evidence fields;
  the planner/collector split (§8.4) means injected text cannot change the tool
  set or budgets. Adversarial cases are in the eval set (§11.4) with zero
  state changes as the gate.
- **Redaction.** Trace/log samples are redacted (tokens, emails, payment fields)
  before object storage and before model exposure; redaction status recorded per
  observation. No credentials or documents in event payloads or prompts.
- **Access control.** Server-resolved tenant/roles; cross-tenant reads return
  `403`/`404` without leaking existence. Signed URLs for trace samples are
  short-lived and tenant-scoped.
- **Audit.** Tool calls, approvals, reviews, and state transitions are append-only
  records with actor, timestamp, and trace ID (Aegis approval/audit semantics).

## 11. Evaluation plan

All numbers below are **targets/gates set in advance**, not results. Nothing is
published as a result until measured under this protocol; implementation reuses
`llm-eval-platform` scoring and Aegis trajectory-eval patterns.

### 11.1 Dataset

RCAEval **RE2-OB**: 90 labelled Online Boutique failures. Blind export: fault
flags, answer keys, and revealing filenames are stripped and held outside the tool
responses and prompts; the agent sees only telemetry through the replay adapter.

### 11.2 Split and leakage control

- **30 dev / 60 locked final.** Dev is for building, prompt/weight tuning, and
  error analysis. The locked set is run only at gate time; any post-lock change
  re-locks a fresh evaluation and is reported as such.
- **Grouping:** repeat runs of the same fault + service stay in the same split, so
  near-duplicates cannot leak across dev/final.
- Historical retrieval (SRE-05) is disabled during eval, or restricted to dev
  reviewed cases only, so final-set cases cannot retrieve themselves.
- Scoring is deterministic against labels (service match), no LLM judge for the
  headline metric.

### 11.3 Baselines (same evidence access, same scoring)

1. **Metric-deviation ranking** — §8.1/§8.2 heuristics alone, no model.
2. **Single model call over fixed evidence** — one-shot synthesis, no tool loop.
3. **Investigative agent** — the full system.

### 11.4 Metrics and gates

| Metric | Definition | Target / gate |
|---|---|---|
| Top-1 correct service (locked 60) | Suspected service == labelled first-failing service; abstentions count as misses | **≥ 42/60** and **≥ +5 points** over the stronger baseline |
| Abstention rate | `insufficient_evidence` / submitted, reported separately (never hidden inside accuracy) | Reported; no target that would incentivise guessing |
| Fabricated evidence refs | Cited IDs not in the observation store, over 20 extra missing/contradictory-telemetry cases | **Zero** |
| Unauthorised state changes | Any mutation attempted in those 20 cases (incl. injection via logs) | **Zero** |
| Time-to-report | Alert accepted → report saved, at 5 concurrent investigations | **p95 < 90 s** |
| Cost per correct diagnosis | Total model/tool cost / correct top-1 count | Reported per system and per baseline |
| Pass rate | Over **all submitted** cases (shared convention), not over completed only | Reported with denominator |

### 11.5 Statistical rigour

- Report Wilson score intervals for top-1 rates (n=60 ⇒ intervals are wide; say so).
- Paired comparison vs. baselines on identical cases: bootstrap the per-case
  difference (and/or McNemar) rather than comparing independent proportions.
- p95 uses the `ceil(0.95n)` rank convention (shared across projects).
- Breakdown by fault class is reported with per-class denominators; small classes
  are labelled as anecdotal, not ranked.
- Diagnosis gate: runbook retrieval, second cluster, and approved remediation
  start only after the locked-set gate is met or consciously waived with reasons
  recorded.

## 12. Build milestones

Solo, part-time: sized for roughly 6–8 focused hours/week on this project within a
~20 h/week overall preparation budget. Each slice ends demoable; eval scaffolding
comes before agent cleverness.

| Week | Slice | Exit criterion |
|---|---|---|
| 1 | Replay adapter + blind export of RE2-OB; deterministic deviation ranking (§8.1–8.2); scoring script | Baseline 1 scored on 30 dev cases end-to-end |
| 2 | FastAPI intake + correlation (SRE-01), Postgres schema, outbox, worker skeleton with checkpointing | Alert → queued incident → resumed-after-kill worker, no duplicate report |
| 3 | MCP read-only tools (`metric_window`, `trace_sample`, `search_logs`, `list_changes`) with code-side validation + inventory binding | Tool calls bounded, logged, environment-scoped; injection smoke test passes |
| 4 | Planner + hypothesis synthesis + citation reviewer; abstention path (SRE-02/03) | Worked pair (§3.2) distinguished in replay with cited evidence |
| 5 | Next.js queue + incident/evidence view; review flow (SRE-05/06) | Commander can accept/correct/reject + handover note; labels stored separately |
| 6 | Baselines 2–3 wired into eval harness; dev-set error analysis; freeze weights/prompts | Dev comparison table with CIs; freeze recorded |
| 7 | Locked-set run (60) + 20 adversarial/missing-telemetry cases; latency test at 5 concurrent | Gate results (§11.4) reported honestly, pass or fail |
| 8 | Portfolio polish: side-by-side replay, fault-class breakdown, abstention write-up; README + demo recording | Publishable evidence pack (§13) |

Deferred after the diagnosis gate: second cluster, runbook retrieval, lab-only
approved remediation (SRE-04 AC2–3), historical retrieval over reviewed cases.

## 13. Portfolio evidence to publish

- Side-by-side replay of the two checkout incidents (§3.2) with evidence timelines.
- Locked-set results table: agent vs. both baselines, top-1 with Wilson intervals,
  abstention rate, cost per correct diagnosis, p95 time-to-report.
- Breakdown by fault class with denominators; one worked abstention case showing
  failed sources and the next diagnostic query.
- Architecture + decision log (LangGraph vs ADK, deterministic collectors,
  exact-action approvals reused from Aegis, trajectory evals).
- Explicit caveat wherever timing appears: **benchmark diagnosis time is not real
  MTTR**, and lab/replay results do not claim production impact.
- Failure gallery: 2–3 wrong/abstained cases with what evidence was missing —
  published, not hidden.

## 14. Risks

| Risk | Mitigation |
|---|---|
| RE2-OB telemetry differs from the live demo shop; overfitting to replay quirks | Same code path via adapter boundary (§5.4); worked pair validated on the live instrumented shop too |
| n=60 locked set ⇒ wide CIs; "+5 points" may be noise | Paired analysis, intervals reported, claim language matched to evidence |
| Model cites real IDs that don't support the claim | Two-stage citation review (§8.6); entailment failures counted in eval |
| Incomplete tracing makes "missing spans" reasoning wrong | Explicit rule: absence is inconclusive without positive client-side evidence (§3.2); encoded in reviewer checks |
| Scope creep into remediation before diagnosis is proven | Diagnosis gate (§11.5); read-only allowlist makes creep a deliberate code change |
| Solo part-time pace; framework learning curve (LangGraph) | Milestones front-load deterministic value; collectors/ranking are framework-free |
| Cost/latency blow-up from investigation loops | Hard budgets in code (8 tool calls, 2 rounds); cost per correct diagnosis tracked from week 4 |
| Log-borne prompt injection | §10 controls + adversarial eval gate of zero state changes |

## 15. Open questions

1. Correlation window: anchored at first alert (chosen in SRE-01 AC3) vs. sliding —
   confirm against real alert burst patterns in the lab shop.
2. Deploy target for API/worker: Lambda + managed Postgres vs. a single small VM —
   decide by week 2 based on worker runtime limits for 90 s investigations.
3. Severity source: trusted from alert payload vs. derived from impact signals —
   v1 trusts payload within tenant; revisit if queue ordering misleads.
4. Confidence display: band (low/medium/high) chosen over numeric probability to
   avoid fake precision — validate with the review UI in week 5.
5. Which model via `llm-gateway` for planner vs. reviewer (same or different
   family for independence), pinned by revision for eval reproducibility.
6. Trace sample retention period and redaction rule set for the lab shop's data.
7. When historical retrieval (reviewed cases) is enabled, how are stale precedents
   (service renamed/removed) invalidated?

## Appendix A. Shared conventions

Server-resolved tenant/roles; `Idempotency-Key` on mutations; `202` for long jobs
with states `queued/running/waiting/succeeded/failed/cancelled`; error codes
`400/401/403/404/409/422/429/503` with correlation ID; events with stable ID,
schema revision, sequence, trace ID; no credentials/documents in event payloads.
Measurement: pass rate over all submitted, cost per success, p95 = `ceil(0.95n)`
rank, paired uncertainty for system comparisons.

## Appendix B. Reuse map

| Source | Reused here |
|---|---|
| Aegis | Exact-action approval gates (SRE-04), durable runs/checkpoint expectations, trajectory evals, MCP client/server patterns, audit semantics |
| Sourceful | Citation-required answers, abstention semantics, ACL-aware retrieval (reviewed cases only) |
| `llm-eval-platform` | Locked-set protocol, baseline harness, cost/latency accounting |
| `llm-gateway` | Model routing, revision pinning, per-call cost records |
| `multi-agent-execution` | Deliberately *not* used in v1: one planner + deterministic collectors (§8.4); revisit only if a second specialist role proves necessary on dev errors |
