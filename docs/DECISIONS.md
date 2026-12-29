# Decision log

Choices the spec leaves open, or where the data forced one. `docs/SPEC.md` stays the source of truth; this file
says how v1 reads it. Section numbers refer to the spec.

## 1. Evaluation protocol

### 1.1 The split was registered before any telemetry was opened
`evals/split.py` derives it from the md5 Zenodo publishes for `RE2-OB.zip`, a value nobody here chose. Groups are
(service, fault), so all three repeats stay on one side. Dev is 10 groups (30 cases), locked is 20 (60 cases).

### 1.2 The locked 60 can be spent once
Exporting, running or scoring a locked case needs a freeze record whose hash matches the code, prompts, weights and
model ids in the working tree. Every locked run is appended to a ledger before it starts, so aborted runs show too.
Until a live-model run is authorised, the locked gate is reported as **not measured**.

### 1.3 Alerts for RE2-OB are synthetic, and their onset comes from the label
RE2-OB ships an injection time and no alert. Each case is replayed as one constant storefront alert whose onset is
`inject_time + 30 + (sha256(case_id) mod 91)` seconds: 30 to 120 s late, as a real alert would be. The rule was fixed
before scoring and is identical for every arm. Several faults barely move the storefront, so a real alert might never
have fired for them. RCAEval's own methods are given the injection time in the same way.

### 1.4 What baseline 1 can and cannot show
§8.2 forbids the model from re-ranking. The agent's suspected service is therefore the deterministic ranking's top
candidate, unless round-2 evidence changes the ranking or the agent abstains. Abstentions count as misses. The
"≥ +5 points over the stronger baseline" clause can only be met if round 2 changes answers for the better, and a
baseline near 100% leaves no room for it. That is a property of the gate, and it is reported, not tuned around.

### 1.5 Candidates are the whole inventory
All 11 Online Boutique services are ranked. Restricting candidates to the five that were ever faulted would leak the
label distribution.

## 2. Telemetry

### 2.1 One canonical shape, produced by adapters
Adapters return normalised metric points, spans, log lines and changes (`telemetry/records.py`). Everything after that
is shared by replay and live: bucketing, edge analysis, templates, redaction. The environment row picks the adapter.
There is no "is this an eval" branch anywhere (§5.4), and nothing outside `evals/` may import it.

### 2.2 What RE2-OB does not have
| Spec asks for | RE2-OB has | What v1 does |
|---|---|---|
| p95 latency | metric p50 and p90 only | the metric source reports p90 and says so; p95 comes from spans |
| 30 min baseline | 12 min before injection | uses what exists and flags the window partial |
| deploys and config changes | nothing | `list_changes` answers `coverage: not_recorded`, which is neither a failure nor "no changes" |
| error rate for every service | `_error` columns only where errors were seen | an absent column is missing data, never zero |
| span kind and peer | parentage and RPC names | both are derived once, in the export |

Archive files that could reveal the answer (`inject_time.txt`, `cluster_info.json`, `metrics_postprocess.log`,
`pod-node-*.csv`, directory names) never enter the blind export.

### 2.3 The incident window is bounded by the data
Every tool result carries `data_until`. A window that ends early is flagged stale or partial with its bucket counts.
One dev case has only 209 s of telemetry after injection, so this path is exercised by real data.

## 3. Window comparison (§8.1)

Buckets are 60 s, anchored at the alert onset. Baseline is up to 30 buckets before it, the incident window is up to 10
after. A deviation is sustained when at least 3 consecutive usable buckets exceed the baseline median by **both** the
relative margin and the absolute floor, and the run touches the incident window. The run extends back past the alert
onset for as long as it is unbroken, because alerts fire late. Unusable buckets break a run.

| Signal | Relative | Absolute floor | Unit |
|---|---|---|---|
| error rate | 1.0 | 0.01 | fraction of requests |
| latency (metric quantile, span p95, network gap) | 0.5 | 10 | ms |
| cpu | 0.5 | 5 | percent of one core |
| memory | 0.5 | 5,000,000 | bytes |
| disk I/O | 1.0 | 1,000,000 | bytes/s |
| sockets | 0.5 | 5 | open sockets |
| error log lines | 1.0 | 2 | lines per minute |

The metric margins were checked for noise on the pre-injection minutes of the 30 dev cases: 0 sustained exceedances in
1,488 healthy series. Only increases count. Falls in integer socket counts and traffic dips are common and harmless.

A failing condition that never moves a signal past its margin is not found. That is the intended trade.

## 4. Ranking (§8.2)

The four terms are the spec's. Each is in [0, 1]:

- **earliness**: 1 for the earliest own deviation, falling linearly to 0 across the incident window.
- **path_coverage**: share of failing call paths that touch the service. A path is a caller-to-callee edge, or a
  service's own processing. An edge fails when time or errors arise *on the edge*; errors passed up from a callee are
  counted where they started.
- **corroboration**: share of available sources that point at the service. Metrics do when any signal of its own
  deviates, logs when its own error lines rise, traces when at least half of its measured paths fail. A source that
  failed is not counted as silent.
- **counter_evidence**: healthy share of the service's signals, averaged per source, so ten healthy metrics cannot
  drown out one failing path.

Weights are 0.2, 0.3, 0.3 and 0.2, in that order. They were chosen by reasoning about the terms and then checked on dev.
They were not grid-searched: with a 30-case dev set that would mostly fit noise. They also barely matter there. Checked
once on dev, every one of the 256 combinations of 0.1, 0.2, 0.3 and 0.4 gives the same 30/30, so the structure of the
terms does the work. Removing a source costs more: 29/30 without metrics, 28/30 without traces, 30/30 without logs.
Dev results describe the data the rules were written against. They are not evidence for the locked gate.

Why edges and not traces: when `recommendationservice` has a slow network, the largest client-side delay is on its calls
to `productcatalogservice`. Counting traces blames the callee. Counting edges shows the callee is healthy from every
other caller, while everything touching `recommendationservice` is slow.

**Propagated symptoms.** Latency and error rate can be passed on by something a service calls. They are not counted as
the service's own when its own processing is not failing and either

- every failing path that touches it leads to one and the same neighbour, and that neighbour looks no healthier, or
- no failing path touches it, but one exists further down among the services it calls.

Such a service gets no earliness and no corroboration, and its symptoms count as counter-evidence. Without traces this
cannot be decided, which is what makes a missing trace source load-bearing (SRE-03 AC1).

A log line reporting a failed RPC says a dependency failed. It never corroborates the service that wrote it.

A change scores zero. It becomes part of the leading explanation only when an observation links it: the changed service
deviates after the change, or errors carry only the new version (SRE-02 AC4).

## 5. Abstention (SRE-03)

Decided in code, not by the model:
1. no service has a sustained deviation or failing path, or
2. a failed source could change the leader: the runner-up's best case with that source beats the leader's worst case, or
3. citations are still invalid after one regeneration (§5.3 step 6).

A truncated window adds a warning. It does not force abstention by itself, or every RE2-OB case would abstain.

`state` is `partial` when the *investigation* was cut short (timeout, model failure). Truncated *data* is reported
through `warnings` with sample sizes.

## 6. Missing spans are never proof (§3.2)

`connectivity` needs positive client-side evidence: a connection-class error on the client span, or a dialled address
that is not one of the callee's known addresses. Calls with no matching server span are reported as inconclusive, along
with how often they matched in the baseline.

## 7. Names

Product name for `paymentUnreachable`: suspected service `payment` with `failure_mode: connectivity`. The spec's
"payment path / connectivity to payment service" needs both halves, so the report has one extra field.

## 8. What the reuse map promised and what is there

Appendix B says to reuse four sibling projects. Reading them on 2026-12-29 showed that several of those parts do not
exist, so v1 builds them:

| Appendix B says | Found | v1 |
|---|---|---|
| Aegis: trajectory evals | none in the repo | `evals/trajectory.py` is written here |
| Aegis: exact-action approvals | an approval has no target, stored expiry, approver, single use or audit row | not needed in v1; do not copy it for SRE-04 AC2 |
| Aegis: durable runs | no worker lease or heartbeat | the outbox here has a lease with a fencing check |
| Sourceful: citation-required answers | cited ids are never validated, and the verifier is off by default and fails open | the citation check here is mandatory and fails closed |
| `llm-gateway`, `llm-eval-platform` | specs only, no code | v1 follows their written contracts and conventions |

Patterns that did carry over: `FOR UPDATE SKIP LOCKED` with status-guarded updates, idempotency receipts with a request
hash, one error envelope with a correlation id, a sequenced event log, a bounded MCP client, and tenant predicates
inside the vector query.
