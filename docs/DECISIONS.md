# Decision log

Choices the spec leaves open, or where the data forced one. `docs/SPEC.md` stays the source of truth; this file
says how v1 reads it. Section numbers refer to the spec.

## 1. Evaluation protocol

### 1.1 The split was registered before any telemetry was opened
`evals/split.py` derives it from the md5 Zenodo publishes for `RE2-OB.zip`, a value nobody here chose. Groups are
(service, fault), so all three repeats stay on one side. Dev is 10 groups (30 cases), locked is 20 (60 cases).

### 1.2 The locked 60 can be spent once
Exporting, running or scoring a locked case needs a freeze record whose hash matches the code, prompts, weights and
model ids in the working tree. `sre-agent eval freeze --note TEXT` writes it, and only for source that is committed.
Until a live-model run is authorised, the locked gate is reported as **not measured**.

Every locked run is appended to a ledger before it starts, so aborted runs show too. The rest follows from "once":

- A run needs a reason if the same arm, or any arm on other code, has run before. Whoever has seen one locked result
  and then changes something is no longer blind, whichever arm runs next.
- A run needs a complete export that the frozen code made. Otherwise the one run could be spent on half the cases, or on
  files an older exporter wrote.
- Only runs that the ledger knows, made by the frozen code, are scored. The score lists every locked run so far with its
  reason, and that list is published with the numbers.

The guard stops mistakes, not intent: files edited by hand, or a key that somebody opens, are out of its reach.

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

### 1.6 The same rules for every arm
- An arm that abstains or crashes names no service, so a guess cannot count as right and as an abstention at once. A
  crash is a miss, it takes the time it took, and the other cases go on.
- A source that answered with nothing to compare is a missing source for the baseline too (section 5.1).
- The exporter refuses what it cannot read, and names the case, the file and the kind of error, never the path in the
  archive, which is the label. It does not fill gaps: a status it cannot read would turn failed calls into unknown ones.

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
| a status on every span | none on the frontend's server spans | whether it fails by itself is unknown, and said to be |
| calls tied to their request | no parent for any call from checkoutservice to currencyservice | checkoutservice's own processing time is withheld, and said to be |
| spans from every service | none from adservice, cartservice, shippingservice and redis | they are judged by their callers' spans, metrics and logs |

Archive files that could reveal the answer (`inject_time.txt`, `cluster_info.json`, `metrics_postprocess.log`,
`pod-node-*.csv`, directory names) never enter the blind export.

### 2.3 The incident window is bounded by the data
Every tool result carries `data_until`. A window that ends early is flagged stale or partial with its bucket counts, and
so is every sum over such a window. One dev case has only 209 s of telemetry after injection, so this path is exercised
by real data.

A minute without data is a gap. Only logs can be silent for a good reason, which takes three rules:

- A minute counts once the source has got to its last quarter. A minute that is cut short has too few lines, not few
  errors. If it already has too many, it counts at once.
- Whoever writes ten or more lines a minute does not fall silent by chance. If such a service writes nothing, lines are
  missing or it no longer runs, and neither means "no errors". The report says that it fell silent.
- Anybody else's silence is a real zero, as long as the source as a whole was heard in that minute.

## 3. Window comparison (§8.1)

Buckets are 60 s, anchored at the alert onset. Baseline is up to 30 buckets before it, the incident window is up to 10
after. A deviation is sustained when at least 3 consecutive usable buckets exceed the baseline median by **both** the
relative margin and the absolute floor, and the run touches the incident window. The run extends back past the alert
onset for as long as it is unbroken, because alerts fire late. Unusable buckets break a run.

A deviation lasts until its last abnormal bucket, and has no end if that is the newest one. A short dip does not end it.
A later rise belongs to it if fewer than three normal buckets lie between, or if that rise is sustained itself. A single
spike after the recovery does not make it look as if it were still running.

`healthy` is a claim too and takes as much: three usable buckets of the incident window whose median is within the
margin, and a newest bucket that is not outside it. Whatever lies between the two verdicts is `insufficient`, such as a
fault that is only seen through gaps, or a rise in the last minute.

Straight after an alert there are no three such buckets yet. Then the three newest ones are judged, in both directions,
and the result is marked partial. If only deviations could be seen that early, the service with the most signals would
look the guiltiest. Data that ended more than three minutes before the alert says nothing about it. The exception holds
only while the source has nothing newer for anybody. A service that fell silent while others are still heard is not
healthy: nobody knows how it is.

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
  deviates, logs when its own error lines rise, traces when its own processing fails or at least half of its measured
  paths do. A failing edge has two ends, so a single one points at neither. A source that failed is not counted as
  silent.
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

**Propagated symptoms.** A service can owe all its symptoms to another one, and not only latency and errors: whoever
retries a dead dependency uses more CPU, opens more sockets and logs failed orders. Another service explains everything
seen at this one when its own processing is not failing and

- the failing paths that touch it lead to one neighbour, and that one is worse off, meaning that a smaller share of its
  paths is healthy. On a tie the callee explains the caller, since it is the one that was asked to do the work. Or
- its callers fail and so does exactly one of its callees, and that callee is worse off. Or
- no failing path touches it, but one exists further down among the services it calls.

If the service is also strained (short of a resource, or logging errors of its own), one thing more is needed: its own
processing was measured, in time and in errors, and is healthy. Otherwise the strain may be what does the harm. Should
such a service lead the ranking, nobody is named (§5.1).

An explained service gets no earliness, no corroboration and no supporting evidence. Its symptoms count as
counter-evidence, and it ranks after every service that is not explained. Without traces none of this can be decided,
which is what makes a missing trace source load-bearing (SRE-03 AC1).

A log line reporting a failed RPC says a dependency failed. It never corroborates the service that wrote it.

A change scores zero. It becomes part of the leading explanation only when an observation links it: the changed service
deviates after the change, or errors carry only the new version (SRE-02 AC4).

**Failure mode.** The first of these that fits what counts for the service itself:

| Mode | When |
|---|---|
| `connectivity` | callers cannot connect to it, or it cannot connect to any service it calls. Not if its own processing fails for another reason |
| `saturation` | CPU, memory, disk I/O or sockets left the baseline |
| `connectivity` | it cannot connect to some of the services it calls, with the same exception, or to something that is no service of the inventory, such as its database |
| `application_error` | its requests, its calls or its log lines report errors |
| `latency` | only time left the baseline. A call that ran out of time belongs here |

### 4.1 Where an error or a delay is counted
A ranking is as good as the blame for each single failure, so spans are read by fixed rules. Each one has a test in
`backend/tests/evidence/test_attribution.py`.

| What was seen | Where it counts |
|---|---|
| a failed call whose server span failed as well | the callee returned it: it began there or further down |
| a failed call whose callee was still busy when the caller gave up | the same, because the answer came too late. Either the code says that time ran out and the callee took at least 90% of the wait, or there is no code and it took longer than the wait |
| any other failed call | the edge between the two |
| a request that a wrong address brought to another service | the edge between the caller and the service it meant. The one that answered has never heard of such requests and is not at fault. If it passes them on, it is a proxy and simply on the way |
| a failed request that made a failed call to a named service | not inside this service, provided that requests mostly fail along with that call, or at least twice as often as when it works. Otherwise the call is retried or ignored, and explains nothing |
| any other failed request | inside the service. A failed call to something that is not in the inventory belongs here |
| a failed request, while failed calls lost their parent span | inside the service only if there are clearly more failed requests than such calls |
| a request or a call without a recorded status | nowhere. It is neither a success nor a failure, and rates leave it out |
| the time a call takes beyond its server span | the edge |
| the time of a call to something that is not in the inventory | inside the service that makes it, like the failures of such a call |
| the time inside the server span | the callee or further down. What its caller sees of it is context |
| the time of a call that has no server span | the edge, once such calls became more common or nothing else can be measured. A callee that hangs never finishes its span |
| a call that goes on after the answer was sent | only the time before the answer is waiting |

**What is not in the inventory** has no line in the ranking, because a hypothesis may only name approved services
(§10 of the spec). The tool applies this to the spans of every adapter before anything is counted: spans that other
services recorded are left out, and the name of an unknown callee is kept as an address and not as a service. Its own
database or a card network is then reported in a claim of its own, `outside_calls`, one for each address, or for each
operation if no address was recorded. The claim is context and never scores. When the leading service's own work went
wrong and such calls went wrong no later, the report says that the cause may lie outside the inventory, cites the
claim, and proposes to search that service's log lines for the host.

**Why something failed** is one of three: no connection, out of time, or an answer of the application. The status code
decides if it says so, and otherwise the words of the message (`ECONNREFUSED`, `Unable to connect`, `Read timed out`).
When a request fails inside a service, what failed while it was being worked on counts for more than what the service
answered, because `no order placed` may hide a refused connection to the database. That holds only for steps that
requests mostly fail along with, by the same rule as for calls to named services. A service that answers `UNAVAILABLE`
does not say why, so that code counts for a call and not for a service's own answer.

Log lines are told apart by their words. One that reports a failed call, in the words of the usual runtimes
(`rpc error`, `ECONNRESET`, `no healthy upstream`), speaks about somebody else. An exit code, or a status that the
writer returns itself, does not. Lines of level error and above are failures. A warning, or a line without a level
anybody knows, is one only if it says so.

The failure behind a rise is the one that grew most beyond its usual share of the calls. It need not be the most common
one: declined cards are always there.

**One caller among many.** A few slow requests do not move a p95, and a few failed ones not a rate. A service whose
work as a whole looks as good as ever is therefore judged again for each of its callers, and a claim is made only for
a caller whose requests went wrong. It says whose requests they are, since what is special about them may be the reason.
Still out of sight is a slowdown that hits fewer than one in twenty requests of a service and of every caller. It shows
in the example traces only.

A look at one service makes the same claims as a look at all of them. Only the services asked about are reported, with
the calls that touch them. Whatever else those traces contain is a selection of somebody's traffic, and no rate of it
would be right.

## 5. What a report may claim (SRE-02, SRE-03)

`agent/assess.py` decides all of this in code. A model may word the result. It cannot change it.

### 5.1 When nobody is named

| Reason | When |
|---|---|
| `nothing_deviates` | no service has a sustained deviation or a failing path |
| `cause_or_victim` | traces are missing, and the leader shows only latency or errors, which it may be passing on. Or a neighbour would explain the leader, but it is strained and its own processing was not measured (§4) |
| `unseen_suspect` | the leader is slow and nothing else, and a service that appears in no trace ran short of a resource at most a minute later. Databases rarely write spans, and waiting for one looks like the caller's own time |
| `missing_source` | a source is missing, and the leader is ahead by less than that source's vote (0.1) |
| `too_close` | the leader and its rival are less than half a vote (0.05) apart, whatever the sources |
| citations | still invalid after one regeneration (§5.3 step 6) |

One vote is what a score gains when one more source agrees: the corroboration weight, 0.3, over three sources.
The rival is the next service that no other one explains. Without traces, one that shows only latency or errors does not
count either.

A source is missing when none of its calls succeeded, or when what came back supports no comparison at all
(`no_data`). A truncated window is not a missing source. It adds a warning with sample sizes, or every RE2-OB case
would abstain.

Checked on the 30 dev cases by removing sources. No wrong service was named:

| Removed | Named correctly | Named wrongly | Abstained |
|---|---|---|---|
| none | 30 | 0 | 0 |
| metrics | 27 | 0 | 3 |
| traces | 24 | 0 | 6 |
| logs | 30 | 0 | 0 |
| metrics and logs | 27 | 0 | 3 |
| traces and logs | 24 | 0 | 6 |
| metrics and traces | 0 | 0 | 30 |

The rule was written with these cases in view, so the table shows that it does what it says. It is not evidence for the
locked gate.

### 5.2 Confidence band
`low` when a source is missing, fewer than two sources agree, or the lead is under one vote. `high` when the lead is
two votes or more. `medium` in between.

### 5.3 Fault interval and first abnormal time
The first abnormal time is the earliest sustained deviation at the alerting service or anything it reaches. The fault
starts then or when the suspected service first deviated, whichever is earlier: a cause starts no later than its first
effect. It has no end while it is still going on.

### 5.4 When a change is part of the explanation
Being recent is not enough. A change is linked when it is on the suspected service, inside the comparison window, and
happened before the fault's first bucket was over. For a connectivity fault the caller's changes count too, since
either end can hold a wrong address. Errors that carry only the newest version are a link by themselves. Every other
change is listed as an alternative with nothing but its timing against it.

### 5.5 `partial` and `warnings`
`state` is `partial` when the *investigation* was cut short: out of time, model failure, repeated crashes. Gaps in the
*data* are `warnings`. These also name every comparison that could not be judged. Leaving it out would read as healthy.

### 5.6 Model identity, citation meaning, and resume
Every model attempt has a `call_key` drawn from its operation, attempt number, prompt-template revision, and bounded
input. A partial unique index makes recording that logical call idempotent. Once synthesis or review has a recorded
attempt, re-entry does not call the provider again: the worker saves a deterministic partial report, or abstains when
the recorded failure was citation-related. This favors a safe report over duplicated cost or an unbounded retry budget.

The freeze identity includes model family, exact revision, gateway origin, and a hash of the full gateway URL. The
provider's `served_model` must equal the configured exact revision; a mismatch is recorded and rejected. Fabrication
means an ID absent from the observation store. A real ID omitted from a bounded prompt, a duplicate, or a
supporting/counter conflict is a citation-policy error instead. Invalid attempts remain an occurrence list, so repeats
are not hidden by set union. Citation IDs in prose are forbidden; alternatives and missing-check text are reviewed.

## 6. Missing spans are never proof (§3.2)

`connectivity` needs positive client-side evidence: a connection-class error on the client span, or a dialled address
that is wrong. Calls with no matching server span are reported as inconclusive, along with how often they matched in the
baseline. If such calls also take longer than calls used to, that wait is evidence.
It speaks of a slow callee, not of an unreachable one.

An address is wrong if it is not registered for the callee, new, still in use since the alert, and most calls to it
fail. The spec asks for the connection error **and** the mismatch, and each of these conditions keeps an innocent case
out: a service that moved and works there, a list that nobody updated, a mistake that was undone before the alert, and a
new address that worked until something else broke. In all of them the address is context, and the report says how many
calls to it failed.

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
hash, one error envelope with a correlation id, a sequenced event log, and a bounded MCP client. The reviewed-case
vector schema is reserved, but population and tenant-predicated vector queries remain deferred until the diagnosis gate.

## 9. Intake, queue and worker (SRE-01, SRE-07)

### 9.1 Correlation goes by when the server received an alert
The window is `[first receipt, first receipt + 300 s)`. The onset in the alert is the sender's claim, and repeats of one
alert often carry the same onset. Lookups go by time, so the edge of a `correlation_bucket` never splits a window. The
bucket stays as the unique key that stops two simultaneous alerts from opening two incidents.

### 9.2 Tables beyond §6
`tenants`, `api_keys` (hash only), `rate_windows`, `idempotency_keys`, `environments` and `services`. The spec's tables
have extra columns for the lease, for the investigation a row belongs to, and for what the ranking needs from an
observation. There is no `approvals` table, because v1 has nothing to approve. `events`, `tool_calls`, `observations`,
`reports` and `hypotheses` refuse updates and deletes with a trigger. Idempotency keys are not pruned in v1.

### 9.3 One lease, one writer
Claiming a job raises its fence number. Every write of a worker first locks the job row and compares the fence, so a
worker that slept through its lease can change nothing. Locks are always taken in the order job, incident.

### 9.4 Attempts and time
- An attempt may take 75 s (`SRE_WALL_BUDGET_SECONDS`), plus 15 s to write the report. Out of time means a `partial`
  report from what is stored.
- After a crash or an error the job comes back with a growing delay, five times. The sixth attempt calls no tools and
  only writes up what is stored. If that fails too, the incident is `failed`.
- `wall_time_ms` runs from the start of the first attempt, so it includes the time between a crash and the next try.
- A cancelled job stops at its next write or heartbeat, which can take a third of the lease (10 s).

### 9.5 Evidence is stored once
- A tool call and its observations commit together, one call per step, at most eight steps.
- An observation's `source_event_id` starts with the investigation and the round. Investigating again never touches
  earlier evidence, and evidence ids are never reused.
- Within a round the first answer to a question stands. A later round is stored when it says something else, and the
  report then uses the later answer. Both stay readable.

### 9.6 Checkpoints hold the plan and nothing else
The evidence lives in its own tables, so there is one copy of it. LangGraph's checkpoint says which steps were planned,
and the tables say which are done. Checkpoints are deleted once the report is saved.

### 9.7 Where it runs (§15, question 2)
The API holds no state and fits Lambda. The worker does not: it polls, renews leases and may work for 90 s, so it runs as
a long-lived process on a small VM or container next to managed Postgres.

## 10. Tools, redaction and samples (SRE-04, §10)

### 10.1 The worker reaches its tools over MCP, in its own process
Each investigation gets a server that is bound to its environment's telemetry and inventory before anything is asked.
`sre-agent mcp` serves the same four tools to other MCP clients over stdio. The worker refuses a tool outside the list
before anything is sent, and the server refuses it again. An error arrives as JSON text with `code`, `message` and
`retryable`, because the output schema describes answers and not errors.

### 10.2 What is taken out of telemetry (§15, question 6)
Redaction runs once, as data arrives from an adapter. Search, clipping, summaries, samples and prompts all come later, so
none of them has seen the original. An observation that shows a placeholder is marked `redacted`.

| Removed | How it is recognised |
|---|---|
| tokens and passwords | a telling name before the value, `Bearer`, JWTs, private keys, logins in URLs, common vendor prefixes |
| emails | the address pattern, also with an encoded `@` |
| payment fields | card number, CVV, expiry, holder and account number by name; any number with a card's grouping and a valid check digit |

- "Invalid token" and "visa ending 0454" stay. The first is the key evidence of the worked pair, the second names no card.
- Ids, addresses and timestamps stay, because the investigation needs them.
- Names, street addresses and phone numbers are not recognised. An environment that logs them needs its own rule.
- Anyone who can cause a log line chooses the text these rules run on, so none of them can take quadratic time.

### 10.3 Trace samples expire, what was concluded from them does not
- The redacted answer of `trace_sample` is kept in S3, or in a folder when everything runs on one machine
  (`SRE_SAMPLES`). It is stored before the observations that point at it. If that fails, only the link is missing.
- Samples are kept for 7 days (`SRE_SAMPLE_DAYS`). After that the API says `expired`. In S3 a lifecycle rule deletes them,
  and it should name the same number of days. The worker cleans a folder itself.
- A link opens one sample for five minutes and needs no credential. It is only given to readers of that tenant's
  observation. S3 signs its own links. A folder's links are signed with a key that is created in the folder.
- MinIO is not part of the setup, because its community edition is no longer maintained. Any S3-compatible service works
  through `AWS_ENDPOINT_URL_S3`.

### 10.4 Live telemetry of the demo shop
The adapter `otel_demo` reads version 3 of the OpenTelemetry Demo, in docker compose or in Kubernetes. It was written from
the demo's sources and the documentation of the four systems, and its tests use made-up answers in their formats.
**It has not been tried on a running shop.** Settings to start from are in `deploy/otel-demo`.

| Source | What it gives | What to know |
|---|---|---|
| Prometheus | error rate, p95 and traffic from span metrics, and CPU, memory, disk and sockets from the containers | values arrive once a minute, so an onset can show a minute late. Compose has no socket metric |
| Jaeger | up to 200 whole traces a minute | a minute that is full counts as a sample. Callers written in Go record no address when a connection fails, so a wrong address shows as failed connections and not as a mismatch |
| OpenSearch | up to 2,000 lines a minute | looked up by when a line arrived, placed by when it was written. Over the limit, the most severe lines are kept |
| Kubernetes | rollouts and scaling, from ReplicaSets and events | changed settings are given by name only, since their values can be passwords. A rollback gets the latest time it can have had |

- An error rate or a p95 needs ten requests a minute. The demo's own load is lower than that on some calls, so give its
  load generator more users.
- Not seen are edits of ConfigMaps, StatefulSets and DaemonSets, and scaling that is older than the cluster keeps events
  (an hour by default). Compose does not record changes at all, and the report says so.
- Each source fails alone, also when only a permission, a token or a certificate is missing. The database holds the place
  of a token and never the token. That place is read where the worker runs.
- The demo reports every fault switch it reads. Whoever sees one has been told the answer, so nothing about them leaves
  the package. For the same reason `kubernetes-access.yaml` grants no right to read ConfigMaps.

### 10.5 Text from telemetry is quoted, never obeyed
Whoever can make a service log a line can write to the investigator.

- No such text decides what is called. The one way it gets into a call is the name of an outside host, as words to search
  the logs for.
- In a sentence it stands in quotes, on one line, with at most 160 characters. It cannot end the quote, and characters that
  do not show are removed. A name, such as an address or a version, goes without quotes only if it cannot be read as a
  sentence.
- `tests/worker/test_injection.py` puts an order into every field that a stranger may fill, and compares the run with one
  that has harmless texts. Both make the same calls and change no row but their own. Outside of the quotes, both reports
  say the same word for word.

### 10.6 Model gateways and alert-controlled text
Remote model gateways require HTTPS; loopback HTTP is allowed for local development. Gateway URLs reject userinfo,
queries, and fragments, and the endpoint is hidden from settings representations. Alert fingerprints and affected
routes are redacted before planner prompts, while an absent route remains JSON `null`. Model prompts contain bounded,
quoted evidence rather than raw telemetry or credentials.
