# Slice 2: Intake, Queue and Durable Worker Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Alert in, queued incident, investigated by a worker that survives `kill -9` and writes exactly one report.

**Architecture:** The API writes the incident, its job and its events in one Postgres transaction. A worker claims jobs
with `FOR UPDATE SKIP LOCKED`, holds a lease with a fencing number, and runs a LangGraph graph checkpointed to the same
database. Everything the worker writes is guarded by the fence, and the report, incident state and job state commit
together.

**Tech Stack:** FastAPI, psycopg 3 (async pool), Postgres 16 + pgvector, LangGraph 1.3 with `AsyncPostgresSaver`.
Tests run on the embedded Postgres from `pixeltable-pgserver`.

**Spec:** `docs/SPEC.md` SRE-01, SRE-07, §5.1 to §5.3, §6, §7.1 to §7.3, §7.5, §9; readings of it in `docs/DECISIONS.md`.

## Global Constraints

- Correlation: same (tenant, environment, fingerprint), server receipt time in `[first_seen, first_seen + 300 s)`.
- Tenant and role come from the credential, never from the body. Cross-tenant reads answer 404.
- Errors: 400, 401, 403, 404, 409, 422, 429, 503, each `{"error": {"code", "message"}, "correlation_id"}`.
- States: `queued | running | waiting | succeeded | failed | cancelled`.
- Checkpoint after each evidence batch. Exactly one report revision per investigation.
- No credentials or documents in event payloads.
- At most 8 tool calls and 2 rounds per investigation.

## Review Focus

- The same `Idempotency-Key` sent twice at the same moment: one incident, both callers get the same answer.
- Two different alerts for one fingerprint arriving together: one incident, count 2.
- A worker that lost its lease (long pause) and wakes up: its writes are refused, and nothing is duplicated.
- Killed after the report commits and before the checkpoint does: no second report, no job stuck in `running`.
- A job that crashes every worker that takes it: it stops after 5 attempts and shows as failed.

---

### Task 1: Schema, migrations, test database

**Files:** Create `src/sre_agent/db/migrations/0001_init.sql`, `db/migrate.py`, `db/pool.py`, `settings.py`; Test
`tests/conftest.py`, `tests/db/test_migrate.py`

**Produces:** `migrate(dsn) -> list[str]`, `open_pool(dsn, *, max_size, schema="public") -> Pool` (dict rows),
`Settings` (prefix `SRE_`), pytest fixtures `dsn` (fresh migrated database per test) and `pool`.

- [x] Tests: applying twice is a no-op; an edited applied migration is refused; the spec's tables and unique keys exist.

### Task 2: Credentials and tenants

**Files:** Create `src/sre_agent/db/tenants.py`, `src/sre_agent/api/auth.py`; Test `tests/api/test_auth.py`

**Produces:** `issue_key(conn, tenant_id, actor, role) -> str` (shown once), `Principal(tenant_id, actor, role)`,
`authenticate(conn, header) -> Principal`; roles `source` (create), `viewer` (read), `commander` (all).

- [ ] Tests: only a hash is stored; revoked, expired, malformed and wrong keys are all 401 with one message; a role
  without the permission is 403.

### Task 3: Intake and correlation

**Files:** Create `src/sre_agent/db/incidents.py`, `db/events.py`, `db/jobs.py`, `api/app.py`, `api/errors.py`,
`api/schemas.py`, `api/routes.py`; Test `tests/api/test_intake.py`, `tests/api/test_errors.py`, `tests/api/test_read.py`

**Produces:** `POST /v1/incidents`, `GET /v1/incidents`, `GET /v1/incidents/{id}`, `GET /v1/incidents/{id}/events`,
`POST /v1/incidents/{id}/cancel`, `POST /v1/incidents/{id}/investigations`, `/healthz`, `/readyz`.

- [ ] Tests: SRE-01 AC1 to AC4 with an injected clock; concurrent duplicates; 409 on key reuse with another body; 422 on
  unknown environment or service; 429 and 503 with `Retry-After`; malformed JSON is 400; tenant isolation on every route;
  queue order.

### Task 4: Jobs with leases

**Files:** `src/sre_agent/db/jobs.py`; Test `tests/db/test_jobs.py`

**Produces:** `claim(conn, worker_id, lease_s) -> Job | None`, `heartbeat(conn, job, lease_s) -> bool`,
`hold(conn, job)` (raises `LeaseLost` / `Cancelled`, locks the job row for the transaction), `retry_later`, `give_up`.

- [ ] Tests: two workers never claim one job; severity then age; an expired lease is taken over and the old holder's
  writes raise `LeaseLost`; attempts are capped.

### Task 5: Investigation graph and worker

**Files:** Create `src/sre_agent/agent/graph.py`, `db/evidence.py`, `db/reports.py`, `domain/report.py`,
`worker/main.py`, `telemetry/adapters.py` (environment row to backend; nothing outside `telemetry/` may know that
replay exists); Test `tests/worker/test_worker.py`, `tests/worker/test_kill.py`, `tests/worker/crashing_worker.py`

**Produces:** `build_graph(deps, checkpointer)`, `Worker(settings).run()`, `Report` (§7.4), one report per job.

- [ ] Tests: queued alert becomes a report with stored evidence; tool failures land in `failed_sources`; the wall budget
  yields a partial report; `SIGKILL` of a real worker process at four points (after a tool result commits, before the
  report, after the report commits, during a tool call) followed by a restart gives one report and no duplicate
  observations.

### Task 6: Command line

**Files:** Modify `src/sre_agent/cli.py`

**Produces:** `sre-agent migrate | api | worker | tenant create | key issue | environment add`.
