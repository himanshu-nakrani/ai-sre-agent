# Comprehensive test plan

## Status and scope

- **Plan created before any new test file:** 2026-12-31, at commit `eb8c69a`.
- **Objective:** close measurable P0/P1 gaps in the existing suite without changing production behavior.
- **Starting point:** 1,268 collected backend tests and 51 collected frontend tests.
- **Production code:** must remain unchanged. A product bug found by a test will be retained as an expected failure with a reason and documented here, not silently fixed.
- **Existing tests:** must not be weakened, deleted, or rewritten. New coverage will be added in new files unless a small additive case is clearly safer in an existing parametrized test; any such addition will be flagged in the final summary.
- **Scope decision:** the repository is large and already well tested. This pass completes targeted P0/P1 gaps rather than adding shallow tests to every module. P2 items remain explicit follow-ups.

## 1. Repository map

| Boundary | Languages / frameworks | Entry points and public surfaces | External boundaries |
|---|---|---|---|
| `backend/src/sre_agent/domain` | Python 3.13, Pydantic, dataclasses | Alerts, inventory, observations, ranking, windows, reports, model-call records | Pure domain logic; no I/O by architectural rule |
| `backend/src/sre_agent/api` | FastAPI, Starlette, Pydantic | `/v1/me`, `/v1/environments`, incident intake/query/detail/observations/events, reviews, cancel/re-investigate, health/readiness, signed samples | PostgreSQL, request headers/body, signed filesystem links |
| `backend/src/sre_agent/db` | Psycopg 3, PostgreSQL/pgvector | Tenants/keys, incident correlation, outbox jobs, leases/fencing, evidence, reports, reviews, events, model calls, migrations | PostgreSQL transactions, advisory locks, row locks, repeatable-read snapshots |
| `backend/src/sre_agent/agent` | LangGraph, deterministic assessment | Plan → collect → assess → conclude graph, focused planning, synthesis, citation review, wording | Model protocol, MCP tool protocol, durable ledger/checkpoints |
| `backend/src/sre_agent/worker` | Async Python, LangGraph Postgres checkpoints | `sre-agent worker`, leased job loop, retry/timeout/cancel/recovery | PostgreSQL, telemetry tools, model provider, sample store |
| `backend/src/sre_agent/tools` | MCP SDK, Pydantic | Four read-only tools: `metric_window`, `trace_sample`, `search_logs`, `list_changes` | Telemetry backends, argument schemas, redaction, bounded result models |
| `backend/src/sre_agent/telemetry` | Polars, HTTPX, replay/live adapters | Replay files; OpenTelemetry Demo, Prometheus, Jaeger, OpenSearch, Kubernetes | Parquet/filesystem, HTTP APIs, token/CA files, live cluster APIs |
| `backend/src/sre_agent/model` | Anthropic SDK, typed protocol | `ModelClient.complete`, `execute`, model factory and identity map | Anthropic-compatible HTTPS gateways, token/cost accounting |
| `backend/src/sre_agent/samples.py` | Filesystem, boto3 | Folder and S3 sample stores, signed short-lived links, retention cleanup | Local filesystem, S3-compatible object storage |
| `backend/src/sre_agent/evals` | Standard library, Hypothesis-facing pure logic | Dev/locked export guards, three eval arms, run/score/latency, statistics and trajectories | Blinded data folders, sealed keys, real API only in explicit latency harness |
| `backend/src/sre_agent/cli.py` | Argparse | `migrate`, `api`, `worker`, `mcp`, `demo pair`, tenant/key/environment administration, `eval freeze/export/run/score/latency` | Environment variables, filesystem, database, network |
| `frontend/app` | Next.js 16, React 19, TypeScript | `/`, `/login`, `/incidents/[incidentId]`, `/replay`, `/api/session`, `/api/backend/[...path]` | Browser cookies/origin/body, same-origin backend proxy |
| `frontend/lib/server` | Node.js, Web Crypto/Node crypto | Encrypted per-user sessions, CSRF/origin checks, bounded bodies, upstream proxy | Encrypted HTTP-only cookies, internal FastAPI URL |
| `frontend/lib` | TypeScript, React hooks | API client, queue pagination, event polling, formatting, review validation, replay verification, principal cache/session events | Browser fetch/storage/events, backend JSON contracts |
| `frontend/components` | React, Tailwind CSS 4, lucide-react | Queue, incident/evidence/report/review panels, replay comparison, responsive navigation | Browser rendering, accessible controls, responsive layout |
| `deploy` | Compose, Docker, Python harness | PostgreSQL, migrate, API, worker, frontend, real dev latency harness | pgvector 16, volumes, env/secrets, optional live OTEL/Kubernetes |

## 2. Existing tests, tooling, and conventions

### Backend

- **Runner:** pytest 9.2 with `asyncio_mode=auto`; tests live under `backend/tests`, mirroring package boundaries.
- **Current collected total:** 1,268 tests.
- **Database integration:** one embedded PostgreSQL server per run and a freshly cloned/migrated database per test. API tests use ASGI transport, a controlled clock, and source/viewer/commander credentials. Worker tests use real replay telemetry and interceptable tool boundaries.
- **Other fakes:** HTTPX transport fakes for live telemetry, Moto for S3, fake model SDKs/clients, temporary filesystems, and subprocesses for kill/resume tests.
- **Property testing:** Hypothesis is already a dev dependency. New property tests will use an explicit `@seed(...)`.
- **Markers:** `pg`, `data`, and `slow`; strict markers are enabled.
- **Static checks:** Ruff with a 110-character line length and strict mypy.
- **Documented baseline:** the evidence pack records 1,263 passing tests before the latest five tests; collection now finds 1,268.

### Frontend

- **Runner:** Vitest 3.2.7 in a Node environment; discovery is `lib/__tests__/**/*.test.ts`, with `restoreMocks: true`.
- **Current collected total:** 51 tests in eight files.
- **Conventions:** behavioral tests of pure helpers and route handlers using real `Request`/`Response`, mocked `fetch`, fake timers, and temporary environment variables. No production module is mocked when it is the unit under test.
- **Static checks:** `tsc --noEmit`, ESLint, and the Next.js production build.
- **Not present:** jsdom, Testing Library, a component test renderer, Playwright configuration, or a checked-in browser suite. Recent responsive behavior was verified manually against a real stack, but is not yet automated in the repository.

### CI and coverage

- No `.github` workflows, GitLab CI, or other repository CI configuration was found.
- Neither backend coverage.py/pytest-cov nor frontend `@vitest/coverage-v8` is installed or locked.
- No backend random-order plugin is installed. Vitest supports `--sequence.shuffle` and `--sequence.seed`.
- Coverage baseline and final measurements will be recorded below before/after the new tests.

## 3. Critical paths and recent risk

1. **Tenant and permission isolation:** credential parsing, constant-style refusal behavior, role permissions, tenant-scoped reads/writes, per-user frontend sessions.
2. **Exactly-once behavior:** idempotency keys, alert correlation, queue capacity, job leases/fencing, report uniqueness, review creation/editing, model-call resume keys.
3. **Evidence and report integrity:** stable evidence IDs, citation ownership, counter-evidence, abstention, immutable predictions versus mutable human labels, append-only event sequence numbers.
4. **Concurrency:** simultaneous alerts/reviews/events, capacity locks, report-versus-review revision locks, repeatable-read queue/detail snapshots, worker takeover.
5. **Security boundaries:** CSRF/origin checks, 64 KiB body limits, encrypted/tamper-evident cookies, correlation IDs, redaction, signed sample URLs, read-only MCP tools, upstream path construction.
6. **Partial failure and time:** source/model timeouts, retryable failures, abstention, expired samples/sessions, timezone-aware onset/window boundaries, polling aborts.
7. **Recently changed code:** queue-capacity and report/review locks (`2a0b1e0`), report-less evidence reads, environment aliases, principal-scoped polling, attempt-scoped review keys, inventory-aware replay, custom queue pagination, and the three responsive UI commits (`caaccf3`, `858a528`, `eb8c69a`). Existing regressions for these will be retained; new tests will focus on adjacent uncovered boundaries rather than duplicate them.

## 4. Module/surface test matrix

“Existing” means meaningful coverage was found during exploration. “Add” identifies this pass’s targeted work. Priorities: **P0** critical, **P1** important, **P2** nice-to-have/follow-up.

| Module / surface | What to test | Type | Priority | Risk covered | Disposition |
|---|---|---|---|---|---|
| Domain alert | Default/min/max windows, invalid bounds, extra fields, null route, onset grid | Unit, boundary | P1 | Wrong investigation window or accepted malformed alert | Add direct contract tests |
| Domain inventory | Empty inventory, canonical/alias resolution, case/whitespace, duplicates, unicode, unknown names | Unit, property-based | P1 | Cross-service alias ambiguity or unauthorized service selection | Add direct contract/property tests |
| Domain observation/steps | Identity, hashing, source mapping, call/round budgets, invalid status | Unit, boundary | P1 | Duplicate evidence or budget bypass | Existing indirect coverage; P2 direct additions only |
| Domain windows/ranking | Sustained runs, missing buckets, zero baselines, margins, propagation, counter-evidence | Unit, property-based | P0 | False root cause or false recovery | Strong existing coverage; no duplicate additions |
| Domain report/model-call | Diagnosis versus abstention invariants, partial flags, citation limits, non-negative token/cost records | Unit, contract | P0 | Unsupported culprit, invalid abstention, corrupt cost/provenance | Add direct invariant tests |
| API auth/schemas | Every route authenticated, role matrix, tenant anonymity, field lengths/types/timezone/unicode | Integration, contract | P0 | Auth bypass, existence leak, malformed input | Strong existing coverage; add only measured gaps |
| API errors/idempotency | Stable envelopes, correlation IDs, malformed JSON, key boundaries, body conflicts, concurrent reuse, failed-work retry | Integration, contract, concurrency | P0 | Duplicate mutation, wrong receipt, leaked internals | Add concurrent different-body and direct key-boundary tests |
| API incident/read/events | Filters/pagination, revisions, report-less evidence, event cursor, cross-tenant 404 | Integration | P0 | Stale/inconsistent data or tenant leak | Strong existing coverage; add snapshot/race tests below |
| API reviews | Outcome labels, original reviewer, latest revision, idempotent replay, immutable report | Integration, concurrency | P0 | Corrupt human label or stale write | Strong recent coverage; no duplicate additions |
| API samples | Signed link expiry/tamper, tenant isolation, unavailable store, direct S3 delivery | Integration, contract | P0 | Data leak or broken evidence access | Strong existing coverage; no duplicate additions |
| DB tenants/incidents/jobs | Key expiry/revocation, correlation window, severity, capacity, lease/fencing/retry/cancel | Integration, concurrency | P0 | Duplicate/lost work or cross-tenant access | Strong existing coverage; no duplicate additions |
| DB investigations/reports/evidence | Fencing, exactly one report, citation ownership, stable IDs/order, resume | Integration, concurrency, crash | P0 | Duplicate/corrupt diagnosis after failure | Strong existing coverage; no duplicate additions |
| DB reviews | Revision races, reviewer ownership, label rules, event append | Integration, concurrency | P0 | Stale review overwrites newer report | Strong recent coverage; no duplicate additions |
| DB events | Atomic contiguous sequences under concurrent append, cursor reads, payload/actor/trace integrity | Integration, concurrency | P0 | Audit gaps, duplicate sequence numbers | Add concurrent append test |
| DB read snapshots | Repeatable-read consistency while another transaction commits | Integration, concurrency | P1 | Queue rows and count from different moments | Add snapshot isolation test |
| DB model calls/migrations/pool | Logical call deduplication, history order, migration checksum/idempotency, UTC/schema settings | Integration | P1 | Lost provenance or non-repeatable deployment | Existing coverage; P2 race/soak follow-ups |
| Agent assessment/collection/wording | Ranking, missing data, citation wording, abstention, bounded collection | Unit, integration | P0 | Unsupported or misleading diagnosis | Strong existing coverage; no duplicate additions |
| Agent planning/synthesis/graph | Argument binding, citation review, retry/resume, round/call budgets | Unit, integration, fake model | P0 | Prompt injection, fabricated citation, unbounded loop | Strong existing coverage; add execute-level identity tests below |
| Model execute | Duplicate resume without I/O, attempt/prompt/revision identity, provider exception containment, record key assignment | Unit, fake provider | P0 | Repeated cost, wrong resume result, provider crash | Add direct behavioral tests |
| Model Anthropic/factory/settings | Exact revision, usage/cost, timeout/API/validation errors, secret safety, gateway identity | Contract, fake SDK | P0 | Wrong model/cost or leaked credentials | Strong existing coverage; no duplicate additions |
| Worker | Concurrency limit, retries, timeout/cancel, kill/resume, late-worker fencing, sample cleanup | Integration, crash, slow | P0 | Duplicate report or fleet stall | Strong existing coverage; retain slow tests |
| MCP tools/service/redaction | Four read-only tools, schemas, inventory binding, invalid args, source errors, secret redaction | Unit, integration, contract | P0 | Mutating tool, unauthorized service, secret leak | Strong existing coverage; no duplicate additions |
| Telemetry replay/records/adapters | Parquet conformance, missing files, time grids, adapter selection/config | Unit, integration | P1 | Wrong window or silent telemetry corruption | Existing coverage; P2 malformed-large-file follow-up |
| Live telemetry sources | HTTP status/malformed/large answers, timeouts, tokens/CA, Prometheus/Jaeger/OpenSearch/Kubernetes mapping | Contract, HTTP fake | P1 | Partial answer treated as healthy, credential leak | Strong existing coverage; no real external calls |
| Samples filesystem/S3 | Exact body, key traversal, shared signing key, expiry/cleanup, S3 endpoint/presigning | Integration, Moto/filesystem fake | P0 | Arbitrary file read, stale data, wrong object access | Strong existing coverage; no duplicate additions |
| Evals arms/run/score/predictions | Three arms, fake models, citation accounting, abstention, cost, matched cases | Unit, integration, fake provider | P1 | Misleading evaluation or cost result | Strong existing coverage; no duplicate additions |
| Evals export/guard/split | Blinding, sealed-key separation, freeze fingerprint, repeat-run reason, missing data refusal | Integration, filesystem fake | P0 | Locked-set leakage or unblinded comparison | Strong existing coverage; locked data remains excluded |
| Evals stats/trajectory/latency | Wilson/p95/McNemar/bootstrap, invalid counts, trajectory budgets, partial latency failures | Unit, property-based | P1 | Incorrect gate or hidden failed cases | Strong existing coverage; P2 extra numeric extremes |
| CLI | Help/errors without secrets, migrate/admin commands, demo/eval validation, real synthetic workflow | Integration, subprocess | P1 | Credential leak or unsafe operator action | Strong existing coverage; no duplicate additions |
| Frontend session crypto | Unicode keys/secrets, exact expiry, wrong key, malformed/tampered tokens, cookie parsing | Unit, contract | P0 | Session forgery, expiry bypass, login corruption | Add direct boundary tests |
| Frontend request security | Correlation IDs, forwarded protocol, origin variants, safe/mutation methods, exact/streamed body limits | Unit, contract | P0 | CSRF, cookie Secure downgrade, unbounded body | Add direct helper branch tests |
| Frontend proxy/session routes | Per-user key forwarding, no cookie/asserted identity forwarding, login/logout, upstream failure | Integration, mocked fetch | P0 | Cross-user credential leak or login CSRF | Strong existing coverage; no duplicate additions |
| Frontend upstream | Base paths, query strings, encoded unicode/reserved characters, protocol allowlist, dot segments | Unit, contract | P0 | Wrong upstream route or path normalization | Add tests plus BUG-001 expected failure |
| Frontend API client | Network/abort/malformed responses, query encoding, pagination termination/deduplication/offset | Unit, contract | P1 | Infinite/partial queue, wrong incident/evidence target | Add edge tests |
| Frontend formatting | Severity/age ordering, UTC, relative-time boundaries, score sign, sample expiry/link delivery | Unit | P1 | Misleading time/severity or unsafe sample navigation | Existing coverage; add only measured gaps |
| Frontend review/replay | Outcome validation, attempt keys, adapter/mode/suspect/evidence verification, partial column failure | Unit, contract | P0 | Wrong human label or mislabeled replay | Strong recent coverage; no duplicate additions |
| Frontend principal/session events | Cache-key isolation, storage failure, matching storage events, unsubscribe | Unit, browser fake | P1 | Cross-account data display or stale session | Add direct event tests |
| Frontend polling/event hooks | Key changes, abort, visibility, error retention/discard, event cursor/deduplication | Hook/integration | P1 | Stale data, duplicate events, render loops | Generic polling covered; event hook is P2 without a renderer |
| Frontend components/routes | Accessible names, keyboard flow, loading/error/empty states, responsive queue/detail/replay | Component + browser e2e | P1 | Blocked workflow or inaccessible/mobile regression | Manual real-browser coverage exists; automated component/e2e is P2 tooling follow-up |
| Deploy/config | Compose service dependencies, env validation, image build, health checks, non-root/read-only mounts | Config/integration | P2 | Unsafe or unavailable deployment | Static/manual coverage only; cloud deployment excluded |

## 5. Planned new test files

Counts are planning estimates; the final summary will report actual collected counts. Parametrized cases count separately.

| File | Type | Priority | Behaviors |
|---|---|---:|---|
| `backend/tests/domain/test_alert.py` | Unit/boundary | P1 | Default and extreme windows, invalid bounds, frozen/extra-field contract, optional route |
| `backend/tests/domain/test_inventory.py` | Unit/property | P1 | Empty/unknown names, alias canonicalization, duplicates, addresses, unicode, seeded resolution property |
| `backend/tests/domain/test_report.py` | Unit/contract | P0/P1 | Complete/partial/abstaining report invariants, model-call non-negative usage/cost and citation limits |
| `backend/tests/model/test_execute.py` | Unit with fake client | P0 | Success, duplicate resume, prompt/revision/attempt identity, unicode, provider failure containment |
| `backend/tests/evals/test_demo.py` | Contract with MockTransport and temporary replay cases | P1 | Canonical pair metadata, adapter/mode/service verification, missing reports, and HTTP read failures; added after baseline measured 56.25% branch coverage |
| `backend/tests/api/test_idempotency_races.py` | PostgreSQL integration/concurrency | P0/P1 | Concurrent same-key/different-body conflict, scope isolation, visible-ASCII boundaries |
| `backend/tests/db/test_events.py` | PostgreSQL integration/concurrency | P0 | Contiguous unique sequences under concurrent append and tenant isolation |
| `backend/tests/api/test_read_snapshot.py` | PostgreSQL integration/concurrency | P1 | Stable repeatable-read result while another connection commits; placed under `tests/api` to use the existing `api` fixture |
| `frontend/lib/__tests__/request.test.ts` | Unit/contract | P0 | Correlation, protocol/origin variants, safe methods, malformed origins, body boundaries |
| `frontend/lib/__tests__/session-crypto.test.ts` | Unit/contract | P0 | Unicode, exact expiry, wrong keys, malformed/tampered tokens, secret-length boundaries |
| `frontend/lib/__tests__/upstream.test.ts` | Unit/contract | P0/P1 | Base paths, queries, encoding, protocols, and BUG-001 dot-segment expected failures |
| `frontend/lib/__tests__/client-session.test.ts` | Unit with browser fake | P1 | Storage publication/failure, event filtering, unsubscribe, independent subscribers |
| `frontend/lib/__tests__/api-edge.test.ts` | Unit/contract | P1 | Network/abort/malformed responses, query encoding, queue termination/deduplication/offset |

Fixtures will remain explicit and local unless reuse is clear: report/model-request factories, a fake `ModelClient`, incident-summary builders, and Request/cookie helpers. Existing `Api`, `Clock`, `Tenant`, `Shop`, replay-case, HTTP, Moto, and Hypothesis fixtures will be reused.

## 6. Edge-case matrix

| Edge case | Planned coverage |
|---|---|
| Empty/null inputs | Empty inventory, unknown/blank aliases, null route, missing request body/cookie/origin, empty queue page, offset beyond total |
| Boundary values | Window 300/3600 seconds, idempotency key 1/200/201 characters, body exactly 64 KiB and +1 byte, session expiry exact instant, citation list 320/321 |
| Invalid types/shapes | Extra Pydantic fields, malformed JSON/token/origin/protocol, wrong model result, malformed success/error envelopes |
| Large inputs | Existing 64 KiB and telemetry limits retained; new exact-body and citation-limit boundaries; no unbounded soak test in this pass |
| Unicode | Inventory aliases, model prompts, session API keys/secrets, upstream path segments, query encoding, actor/tenant cache keys |
| Time/timezone | Alert window grid, aware API datetimes in existing tests, exact session expiry, UTC formatting in existing tests |
| Retries/timeouts | Existing worker/source/model suites retained; new provider-exception and abort behavior; no real sleeps |
| Partial failures | Existing abstention/source/model/replay tests retained; new queue early-empty/partial and malformed-response behavior |
| Race conditions | Concurrent idempotency conflict, concurrent event append, repeatable-read snapshot, existing capacity/review/job races |
| Permission boundaries | Existing full route/role/tenant matrix retained; new event tenant isolation and session/upstream security contracts |
| Determinism | Fixed clocks/timestamps, explicit UUIDs where possible, seeded Hypothesis, seeded Vitest shuffle, barriers instead of sleeps |

## 7. Tooling additions and justification

Only coverage tooling will be added; no new test framework or browser dependency is needed for the planned tests.

1. **Backend `coverage` (dev-only):** standard lightweight coverage.py runner with branch measurement. It avoids adding a pytest plugin and works with the existing asyncio/PostgreSQL suite. The dev dependency and lockfile will be updated; coverage data will be written outside the repository.
2. **Frontend `@vitest/coverage-v8@3.2.7` (dev-only):** official V8 provider matching the already locked Vitest 3.2.7. It is required for line/branch coverage and will be added only to dev dependencies and the npm lockfile. Reports will be written outside the repository.
3. **No jsdom, Testing Library, Playwright, fast-check, or pytest random-order plugin:** the planned P0/P1 tests need none of them. Vitest’s existing seeded shuffle will be used. Backend property tests will use the existing Hypothesis dependency with explicit seeds; backend tests will be run twice in standard order because no random-order plugin is currently supported.

## 8. Verification and coverage method

1. Install only the justified dev coverage tools after this plan is written.
2. Run the complete pre-change backend and frontend suites with branch coverage; save JSON/summary artifacts under `/tmp` and record per-module line/branch percentages here.
3. Add P0 tests first, then P1 tests. Run each new file as it is added.
4. Run the complete post-change suites normally and with coverage. Save after artifacts under `/tmp` and calculate deltas with the same method.
5. Run every new test file at least twice. Run frontend new tests again with `--sequence.shuffle --sequence.seed=20261231`; run backend new tests twice with seeded Hypothesis cases. No sleeps.
6. Run Ruff on new/changed backend test files and ESLint on new/changed frontend test files; run strict mypy and frontend typecheck/build where applicable.
7. Record durations. Any new test over approximately one second will be listed with its integration/concurrency reason. Existing slow crash tests remain marked `slow`.
8. Report line and branch coverage by package and for every newly targeted file. Coverage percentages will be calculated from covered/total lines and covered/total branches, not from a combined percentage alone.

### Environment note

The embedded `pixeltable-pgserver` previously exited with signal 4 during `CREATE EXTENSION vector` on this host. If that recurs, database tests will run unchanged against a disposable system PostgreSQL 16 + pgvector cluster using a temporary pytest plugin under `/tmp`. This is an environment workaround, not a production-code change or a skipped test.

## 9. Deliberate exclusions and P2 follow-ups

- **Real external services or production data:** no real model provider, S3, Kubernetes, OpenTelemetry Demo, or other external service will be contacted. Existing fakes/Moto/replay files will be used.
- **Locked RE2-OB data and answer keys:** absent and explicitly access-controlled. No export, scoring, or inspection will be attempted.
- **Real provider accuracy/cost/latency and live-cluster validity:** remain unmeasured, as documented in `docs/evidence/README.md`.
- **Automated React component/browser suite:** P2 until a renderer/e2e tool is deliberately selected. Adding jsdom/Testing Library/Playwright now would be a heavy new convention; current real-browser checks are not represented as automated repository tests.
- **Visual snapshots and exact CSS-class assertions:** rejected as brittle. Responsive/accessibility behavior belongs in browser tests, not snapshots.
- **Impossible TypeScript inputs and trusted internal states:** static types and internal constructors are not fuzzed indiscriminately. Runtime validation is tested at public/domain boundaries with meaningful invariants.
- **Direct negative/reversed aggregate `Provenance`/`FaultInterval` hardening:** P2 schema-hardening follow-up. The real worker clamps wall time and sums non-negative model records; no production exploit was established during exploration.
- **Concurrent model-call sequence allocation and large-file/performance soak tests:** P2. Current graph model calls are sequential; existing migration/evidence tests cover normal persistence, but fleet-scale soak remains unmeasured.
- **Cloud deployment and real multi-host chaos:** P2; no cloud resources will be created.
- **Production bug fixes:** explicitly out of scope for this task.

## 10. Bugs and expected failures

### BUG-001 — upstream dot-segment normalization (P1; confirmed helper behavior)

Read-only exploration of the current `buildApiTarget` logic and WHATWG `URL` behavior showed:

- Base: `http://api.internal/root/`
- Input segments: `["v1", "incidents", "..", "admin"]`
- Current result: `http://api.internal/root/v1/admin?x=1`
- Input segments: `["..", "admin"]`
- Current result: `http://api.internal/admin?x=1`

Thus `.`/`..` can change the upstream route instead of being rejected or preserved as data. The route handler passes its `path` array directly to this helper. **Next.js framework exploitability through a real encoded HTTP URL has not been established and will not be overstated.** The planned safe contract is to reject dot segments. A focused expected-failure regression will preserve the repro; production code will not be changed in this task.

### Other bugs

No other product bug is confirmed at plan time. If a new test exposes one, it will be retained with `xfail`, `it.fails`, or a documented skip as appropriate, with the reason and impact added here and in the final summary.

## 11. Results

### Tests added

No existing test file was weakened, deleted, or rewritten. All generated tests are in new files. Two frontend cases are intentional `it.fails` regressions for BUG-001; they are included in the counts below and documented as expected failures rather than hidden.

| New file | Cases | Type | Priority |
|---|---:|---|---|
| `backend/tests/model/test_execute.py` | 8 | Unit with fake provider | P0 |
| `backend/tests/evals/test_demo.py` | 11 | Contract with MockTransport and temporary replay cases | P1 |
| `backend/tests/domain/test_report.py` | 19 | Domain contract | P0 |
| `backend/tests/api/test_idempotency_races.py` | 11 | PostgreSQL integration/concurrency | 1 P0 + 10 P1 |
| `backend/tests/db/test_events.py` | 2 | PostgreSQL integration/concurrency | P0 |
| `backend/tests/domain/test_alert.py` | 14 | Domain contract/boundary | P1 |
| `backend/tests/domain/test_inventory.py` | 17 | 16 unit + 1 seeded property | P1 |
| `backend/tests/api/test_read_snapshot.py` | 1 | PostgreSQL integration/concurrency | P1 |
| `frontend/lib/__tests__/request.test.ts` | 22 | Unit/security contract | P0 |
| `frontend/lib/__tests__/session-crypto.test.ts` | 18 | Unit/crypto contract | P0 |
| `frontend/lib/__tests__/upstream.test.ts` | 13 | Unit/URL contract | 11 P0 + 2 P1 expected failures |
| `frontend/lib/__tests__/client-session.test.ts` | 7 | Unit with browser fake | P1 |
| `frontend/lib/__tests__/api-edge.test.ts` | 10 | API client contract | P1 |
| **Total** | **153** | **84 unit + 54 contract + 1 property + 14 integration** | **81 P0 + 72 P1** |

No new E2E test is claimed. Real-browser checks performed during earlier UI work are not counted as generated automated tests.

### Verification completed

- **Frontend baseline:** 51/51 passed before new tests.
- **Frontend final:** 13 files and 121/121 tests passed, including the two expected BUG-001 failures.
- **Frontend repeat:** all 70 new tests passed again with `--sequence.shuffle --sequence.seed=20261231`.
- **Frontend static checks:** full TypeScript, full ESLint, and the Next.js production build passed.
- **Backend new tests:** all 83 passed. The original 72-test set also passed again in 19.31s; the 11 demo contracts passed repeatedly, including after formatting.
- **Backend repeat:** every new backend file passed at least twice. No random-order plugin is installed, so standard order was used with seeded Hypothesis examples.
- **Backend static checks:** full Ruff lint passed for `tests`, strict mypy passed for all 84 source files, and Ruff formatting passed for every new file.
- **Baseline backend chunks:** all 1,268 original tests passed: A 470, B 465, root/tools 298, and worker 35.
- **Final backend chunks:** all 1,351 tests passed: A 534, B 473, root/tools 298, worker 35, and demo contracts 11. Single-run attempts exceeded host deadlines, so the complete suite was executed in these independent chunks.
- **Production source:** unchanged. Only `TEST_PLAN.md`, new test files, and dev-only coverage manifests/lockfiles changed.

### Frontend coverage delta

The same V8 include/exclude settings were used before and after. Overall line coverage increased from **24.02% to 25.58%** (766/3189 → 816/3189 covered lines, **+1.56 pp**). Branch coverage increased from **79.08% to 87.02%** (242/306 → 295/339, **+7.94 pp**).

| File / package | Lines before | Lines after | Delta | Branches before | Branches after |
|---|---:|---:|---:|---:|---:|
| `lib/api.ts` | 65.07% | 82.53% | +17.46 pp | 60.00% | 88.23% |
| `lib/client-session.ts` | 42.10% | 100.00% | +57.90 pp | 100.00% | 100.00% |
| `lib/server/request.ts` | 95.91% | 100.00% | +4.09 pp | 84.90% | 96.55% |
| `lib/server/session.ts` | 97.56% | 97.56% | +0.00 pp | 85.71% | 96.87% |
| `lib/server/upstream.ts` | 83.33% | 100.00% | +16.67 pp | 40.00% | 100.00% |
| `lib` package | 60.10% | 67.21% | +7.11 pp | 80.56% | 88.02% |
| `lib/server` package | 89.53% | 91.55% | +2.02 pp | 81.65% | 93.28% |
| `components` package | 0.00% | 0.00% | +0.00 pp | N/A | N/A |

V8 reports `100%` branches for some wholly unexecuted files. Branch coverage is therefore marked **N/A** when line coverage is 0%; a provider percentage is not presented as evidence of behavior. `use-incident-events.ts` remains at 0% lines and `use-polling.ts` at 7.50% lines, so their hook behavior remains a risk even where V8 prints a branch percentage.

### Duration and repeatability notes

- The second backend run's slowest new test **call** was the seeded inventory property at **0.55s**. The concurrent idempotency test call took **0.19s**, but its fresh-database setup took **4.96s** under shared-host load. This is the only new case approaching the slow-test threshold in that run, and its cost is PostgreSQL fixture creation rather than a sleep or retry loop.
- New frontend files completed in approximately **0.055–0.338s per file** in the final coverage run. An existing proxy test took 3.481s; it is not a new test.
- No new test uses a sleep. Concurrent tests use barriers and bounded waits; time and randomness are fixed at the boundaries.

### Bugs and expected failures after generation

- **BUG-001:** two `it.fails` cases in `frontend/lib/__tests__/upstream.test.ts` preserve the `.` and `..` repros. They pass only while the current normalization defects remain. No production fix was made, and real Next.js encoded-URL exploitability remains unproven.
- No other product bug was exposed by the generated tests. Early failures were test-fixture errors (UUID mocking, `server-only`, response reuse, fixture scope, and event-count assumptions), all corrected in the new tests.

### Backend coverage delta

Coverage from the four baseline chunks and five final chunks was combined with coverage.py. Overall line coverage increased from **98.10% to 98.30%** (6285/6407 → 6298/6407, **+0.20 pp**). Branch coverage increased from **92.62% to 93.50%** (1154/1246 → 1165/1246, **+0.88 pp**). Line percentage is `covered_lines / num_statements`; branch percentage is `covered_branches / num_branches`. N/A means there are no instrumented branches.

| Package | Lines before | Lines after | Delta | Branches before | Branches after |
|---|---:|---:|---:|---:|---:|
| agent | 97.17% | 97.17% | +0.00 pp | 90.25% | 90.25% |
| api | 98.28% | 98.28% | +0.00 pp | 93.06% | 93.06% |
| db | 99.22% | 99.22% | +0.00 pp | 95.56% | 95.56% |
| domain | 98.92% | 100.00% | +1.08 pp | 95.97% | 100.00% |
| evals | 96.84% | 97.32% | +0.48 pp | 86.86% | 88.98% |
| evidence | 98.40% | 98.40% | +0.00 pp | 96.49% | 96.49% |
| model | 94.44% | 95.06% | +0.62 pp | 75.00% | 78.12% |
| root | 98.00% | 98.00% | +0.00 pp | 92.86% | 92.86% |
| telemetry | 99.78% | 99.78% | +0.00 pp | 99.40% | 99.40% |
| tools | 99.70% | 99.70% | +0.00 pp | 96.59% | 96.59% |
| worker | 91.58% | 92.11% | +0.53 pp | 83.33% | 83.33% |

Targeted files changed as follows:

| File | Lines before | Lines after | Delta | Branches before | Branches after |
|---|---:|---:|---:|---:|---:|
| `domain/inventory.py` | 97.22% | 100.00% | +2.78 pp | 100.00% | 100.00% |
| `domain/report.py` | 94.12% | 100.00% | +5.88 pp | 58.33% | 100.00% |
| `model/execute.py` | 96.00% | 100.00% | +4.00 pp | 75.00% | 100.00% |
| `evals/demo.py` | 88.33% | 96.67% | +8.33 pp | 56.25% | 87.50% |
| `api/idempotency.py` | 100.00% | 100.00% | +0.00 pp | 100.00% | 100.00% |
| `db/events.py` | 100.00% | 100.00% | +0.00 pp | N/A | N/A |
| `db/read.py` | 97.44% | 97.44% | +0.00 pp | 75.00% | 75.00% |
| `domain/alert.py` | 100.00% | 100.00% | +0.00 pp | N/A | N/A |

Some files were already fully covered before this pass; their new tests add behavioral and race evidence rather than a percentage increase. Small changes in other files can reflect test timing and coverage union order, not a production change.

### How to run the suite

```bash
# Backend: normal suite and static checks
cd backend
uv sync
uv run pytest
uv run ruff check tests
uv run mypy

# Backend: line and branch coverage
uv run coverage run --branch --source=sre_agent -m pytest
uv run coverage report -m
uv run coverage json -o /tmp/sre-backend-after.json

# Frontend: normal suite and static checks
npm ci --prefix frontend
npm test --prefix frontend
npm run typecheck --prefix frontend
npm run lint --prefix frontend
npm run build --prefix frontend

# Frontend: coverage with the same scope used for this report
cd frontend
./node_modules/.bin/vitest run --coverage --coverage.all \
  --coverage.include='app/**' --coverage.include='components/**' --coverage.include='lib/**' \
  --coverage.exclude='lib/__tests__/**' --coverage.exclude='**/*.test.ts' \
  --coverage.exclude='**/*.config.ts' --coverage.exclude='next-env.d.ts' \
  --coverage.reportsDirectory=/tmp/sre-frontend-coverage \
  --coverage.reporter=text --coverage.reporter=json-summary

# Frontend: seeded order-independence check for the new files
./node_modules/.bin/vitest run \
  lib/__tests__/request.test.ts lib/__tests__/session-crypto.test.ts \
  lib/__tests__/upstream.test.ts lib/__tests__/client-session.test.ts \
  lib/__tests__/api-edge.test.ts \
  --sequence.shuffle --sequence.seed=20261231
```

On the shared two-CPU host used for this report, the backend suite was run in independent chunks with separate coverage files and then combined using `coverage combine --keep`. The temporary system-PostgreSQL plugin was needed only because the embedded server crashed on this host; it is not required by the test files or by a normal development environment.

### Known failures and expected failures

- **No unexpected final failures:** all 1,351 backend tests and 121 frontend tests passed in the final chunks/runs.
- **BUG-001:** two expected failures (`it.fails`) remain in `frontend/lib/__tests__/upstream.test.ts` for `.` and `..` normalization. They are included in the 121 passing frontend cases and must be converted to normal passing tests when the production contract is fixed.
- **No backend xfail or skip was added.** Earlier single-run timeouts and new-fixture errors were resolved by chunking and test-only corrections; they are not hidden as product failures.

### Top five remaining risk areas

1. **React components and app routes:** automated line coverage remains 0% for `components` and most page/route modules. Loading/error/empty states, keyboard flows, and the recent responsive changes still need a deliberate component/E2E runner; manual browser checks are not a substitute in CI.
2. **Frontend event and polling hooks:** `use-incident-events.ts` remains at 0% lines and `use-polling.ts` at 7.50%. Cursor deduplication, visibility changes, abort handling, and key-change races remain largely untested.
3. **Real external integrations and deployment:** real model providers, live OpenTelemetry/Kubernetes clusters, real S3, cloud deployment, and multi-host chaos remain unmeasured. Fakes and Moto contracts cannot establish provider-specific production behavior.
4. **Remaining backend edge branches:** `evals/latency.py` is 68.18% branches, `model/anthropic.py` 70.83%, `agent/planning.py` 75.00%, `db/read.py` 75.00%, and `worker/main.py` 83.33%. Large-input soak, concurrent model-call sequence allocation, and direct negative/reversed aggregate schema hardening also remain P2 follow-ups.
5. **BUG-001 upstream normalization:** dot segments can still change the upstream route. The helper defect is reproduced, but exploitability through a real encoded Next.js URL and the desired compatibility contract still need an owner decision and production fix.

### Appendix: backend per-file coverage

| Module | Lines before | Lines after | Delta | Branches before | Branches after |
|---|---:|---:|---:|---:|---:|
| `__init__.py` | 100.00% | 100.00% | +0.00 pp | N/A | N/A |
| `agent/__init__.py` | N/A | N/A | N/A | N/A | N/A |
| `agent/assess.py` | 99.49% | 99.49% | +0.00 pp | 98.57% | 98.57% |
| `agent/collect.py` | 100.00% | 100.00% | +0.00 pp | 100.00% | 100.00% |
| `agent/graph.py` | 98.43% | 98.43% | +0.00 pp | 87.50% | 87.50% |
| `agent/planning.py` | 93.10% | 93.10% | +0.00 pp | 75.00% | 75.00% |
| `agent/synthesis.py` | 94.59% | 94.59% | +0.00 pp | 84.21% | 84.21% |
| `agent/wording.py` | 99.24% | 99.24% | +0.00 pp | 97.37% | 97.37% |
| `api/__init__.py` | N/A | N/A | N/A | N/A | N/A |
| `api/app.py` | 97.44% | 97.44% | +0.00 pp | 100.00% | 100.00% |
| `api/auth.py` | 100.00% | 100.00% | +0.00 pp | 100.00% | 100.00% |
| `api/errors.py` | 97.56% | 97.56% | +0.00 pp | 87.50% | 87.50% |
| `api/idempotency.py` | 100.00% | 100.00% | +0.00 pp | 100.00% | 100.00% |
| `api/routes.py` | 97.03% | 97.03% | +0.00 pp | 91.18% | 91.18% |
| `api/samples.py` | 97.50% | 97.50% | +0.00 pp | 91.67% | 91.67% |
| `api/schemas.py` | 100.00% | 100.00% | +0.00 pp | N/A | N/A |
| `cli.py` | 97.60% | 97.60% | +0.00 pp | 86.84% | 86.84% |
| `db/__init__.py` | N/A | N/A | N/A | N/A | N/A |
| `db/events.py` | 100.00% | 100.00% | +0.00 pp | N/A | N/A |
| `db/evidence.py` | 100.00% | 100.00% | +0.00 pp | 100.00% | 100.00% |
| `db/incidents.py` | 100.00% | 100.00% | +0.00 pp | 100.00% | 100.00% |
| `db/investigations.py` | 100.00% | 100.00% | +0.00 pp | 87.50% | 87.50% |
| `db/jobs.py` | 100.00% | 100.00% | +0.00 pp | 100.00% | 100.00% |
| `db/migrate.py` | 100.00% | 100.00% | +0.00 pp | 100.00% | 100.00% |
| `db/model_calls.py` | 100.00% | 100.00% | +0.00 pp | N/A | N/A |
| `db/pool.py` | 100.00% | 100.00% | +0.00 pp | N/A | N/A |
| `db/read.py` | 97.44% | 97.44% | +0.00 pp | 75.00% | 75.00% |
| `db/reports.py` | 95.83% | 95.83% | +0.00 pp | 100.00% | 100.00% |
| `db/reviews.py` | 97.59% | 97.59% | +0.00 pp | 93.75% | 93.75% |
| `db/tenants.py` | 100.00% | 100.00% | +0.00 pp | 100.00% | 100.00% |
| `domain/__init__.py` | N/A | N/A | N/A | N/A | N/A |
| `domain/alert.py` | 100.00% | 100.00% | +0.00 pp | N/A | N/A |
| `domain/inventory.py` | 97.22% | 100.00% | +2.78 pp | 100.00% | 100.00% |
| `domain/model_call.py` | 100.00% | 100.00% | +0.00 pp | N/A | N/A |
| `domain/observation.py` | 100.00% | 100.00% | +0.00 pp | N/A | N/A |
| `domain/ranking.py` | 100.00% | 100.00% | +0.00 pp | 100.00% | 100.00% |
| `domain/report.py` | 94.12% | 100.00% | +5.88 pp | 58.33% | 100.00% |
| `domain/steps.py` | 100.00% | 100.00% | +0.00 pp | N/A | N/A |
| `domain/windows.py` | 100.00% | 100.00% | +0.00 pp | 100.00% | 100.00% |
| `evals/__init__.py` | N/A | N/A | N/A | N/A | N/A |
| `evals/arms.py` | 95.37% | 95.37% | +0.00 pp | 83.33% | 83.33% |
| `evals/demo.py` | 88.33% | 96.67% | +8.33 pp | 56.25% | 87.50% |
| `evals/export.py` | 98.37% | 98.37% | +0.00 pp | 92.86% | 92.86% |
| `evals/guard.py` | 100.00% | 100.00% | +0.00 pp | 100.00% | 100.00% |
| `evals/latency.py` | 95.16% | 95.16% | +0.00 pp | 68.18% | 68.18% |
| `evals/predictions.py` | 98.31% | 98.31% | +0.00 pp | 75.00% | 75.00% |
| `evals/run.py` | 98.77% | 98.77% | +0.00 pp | 95.45% | 95.45% |
| `evals/score.py` | 98.91% | 98.91% | +0.00 pp | 94.44% | 94.44% |
| `evals/split.py` | 100.00% | 100.00% | +0.00 pp | 100.00% | 100.00% |
| `evals/stats.py` | 98.31% | 98.31% | +0.00 pp | 92.86% | 92.86% |
| `evals/trajectory.py` | 97.37% | 97.37% | +0.00 pp | 95.45% | 95.45% |
| `evidence/__init__.py` | N/A | N/A | N/A | N/A | N/A |
| `evidence/observe.py` | 98.52% | 98.52% | +0.00 pp | 97.00% | 97.00% |
| `evidence/words.py` | 97.44% | 97.44% | +0.00 pp | 92.86% | 92.86% |
| `model/__init__.py` | 100.00% | 100.00% | +0.00 pp | N/A | N/A |
| `model/anthropic.py` | 90.91% | 90.91% | +0.00 pp | 70.83% | 70.83% |
| `model/execute.py` | 96.00% | 100.00% | +4.00 pp | 75.00% | 100.00% |
| `model/factory.py` | 100.00% | 100.00% | +0.00 pp | 100.00% | 100.00% |
| `model/types.py` | 100.00% | 100.00% | +0.00 pp | N/A | N/A |
| `samples.py` | 97.56% | 97.56% | +0.00 pp | 100.00% | 100.00% |
| `settings.py` | 100.00% | 100.00% | +0.00 pp | 100.00% | 100.00% |
| `telemetry/__init__.py` | N/A | N/A | N/A | N/A | N/A |
| `telemetry/adapters.py` | 100.00% | 100.00% | +0.00 pp | 100.00% | 100.00% |
| `telemetry/backend.py` | 100.00% | 100.00% | +0.00 pp | N/A | N/A |
| `telemetry/live/__init__.py` | 100.00% | 100.00% | +0.00 pp | 100.00% | 100.00% |
| `telemetry/live/jaeger.py` | 100.00% | 100.00% | +0.00 pp | 97.37% | 97.37% |
| `telemetry/live/kubernetes.py` | 100.00% | 100.00% | +0.00 pp | 100.00% | 100.00% |
| `telemetry/live/names.py` | 100.00% | 100.00% | +0.00 pp | 100.00% | 100.00% |
| `telemetry/live/opensearch.py` | 100.00% | 100.00% | +0.00 pp | 100.00% | 100.00% |
| `telemetry/live/prometheus.py` | 100.00% | 100.00% | +0.00 pp | 100.00% | 100.00% |
| `telemetry/live/source.py` | 98.25% | 98.25% | +0.00 pp | 100.00% | 100.00% |
| `telemetry/records.py` | 100.00% | 100.00% | +0.00 pp | N/A | N/A |
| `telemetry/replay.py` | 100.00% | 100.00% | +0.00 pp | 100.00% | 100.00% |
| `tools/__init__.py` | N/A | N/A | N/A | N/A | N/A |
| `tools/arguments.py` | 97.50% | 97.50% | +0.00 pp | 87.50% | 87.50% |
| `tools/client.py` | 100.00% | 100.00% | +0.00 pp | 100.00% | 100.00% |
| `tools/redact.py` | 100.00% | 100.00% | +0.00 pp | 100.00% | 100.00% |
| `tools/results.py` | 100.00% | 100.00% | +0.00 pp | N/A | N/A |
| `tools/server.py` | 100.00% | 100.00% | +0.00 pp | N/A | N/A |
| `tools/service.py` | 100.00% | 100.00% | +0.00 pp | 100.00% | 100.00% |
| `tools/summarise.py` | 99.60% | 99.60% | +0.00 pp | 96.15% | 96.15% |
| `worker/__init__.py` | N/A | N/A | N/A | N/A | N/A |
| `worker/main.py` | 91.58% | 92.11% | +0.53 pp | 83.33% | 83.33% |
