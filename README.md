# AI SRE Agent

**Evidence-first, read-only incident diagnosis for on-call teams.** The agent accepts an alert, investigates the available telemetry, and produces an auditable report with ranked hypotheses, stable evidence IDs, counterevidence, and an explicit next check. When the evidence is insufficient, it abstains instead of naming a culprit with unwarranted confidence.

Version 1 is a **diagnosis tool, not a remediation tool**: no restart, rollback, scaling, or configuration-change actions are exposed.

## What is implemented

- **Alert intake and correlation:** tenant/environment/fingerprint matching, idempotent delivery, and a five-minute anchored correlation window.
- **Durable investigations:** Postgres outbox, leased and fenced workers, LangGraph checkpoints, kill/resume recovery, and one final report revision per investigation.
- **Read-only telemetry tools:** `metric_window`, `trace_sample`, `search_logs`, and `list_changes`, with inventory binding, argument validation, redaction, and expiring trace samples.
- **Evidence-based assessment:** deterministic window comparison and ranking, counterevidence, citation checks, and `insufficient_evidence` reports with failed sources and a concrete next check.
- **Optional bounded model use:** model planning, synthesis, and citation review with a deterministic fallback. Model identity, revision, token usage, and computed cost are recorded when configured.
- **Operator console:** a Next.js incident queue, evidence and event timelines, report revisions, and accept/correct/reject reviews with handover notes.
- **Replay and evaluation:** deterministic, single-model, and agent arms; trajectory and citation checks; paired statistics; and real API latency measurement.

## Architecture

```mermaid
flowchart LR
    A[Alert source] -->|POST /v1/incidents| API[FastAPI API]
    API -->|incident + outbox in one transaction| DB[(Postgres)]
    DB -->|leased jobs| W[Durable worker]
    W --> P[Bounded plan]
    P --> C[Deterministic collectors]
    C --> T[Read-only MCP tools]
    T --> O[Observations + stable evidence IDs]
    O --> R[Ranking + counterevidence]
    R --> V[Citation review + abstention]
    V -->|report revision| DB
    DB --> UI[Next.js console]
    UI -->|accept / correct / reject| API
    W -.->|LangGraph checkpoints| DB
    T -.->|redacted samples| S[(File or S3 storage)]
    M[Optional model provider] -.-> P
    M -.-> R
    M -.-> V
```

The deterministic path is the default. Setting model credentials enables the bounded model steps; it does not remove the deterministic ranking, citation validation, tool allowlist, or investigation budgets. Large trace samples can be stored on the local filesystem or in S3-compatible storage while their observation summaries remain in Postgres.

## Quick start with Docker Compose

The Compose deployment includes Postgres 16 with pgvector, migrations, the FastAPI API, the durable worker, and the Next.js console. It publishes ports only on localhost.

Prerequisites: Docker with the Compose plugin.

1. Create the local environment file and replace both placeholder secrets:

   ```sh
   cd deploy/app
   cp .env.example .env
   ```

   Set a URL-safe `POSTGRES_PASSWORD` and a `SESSION_SECRET` of at least 32 bytes in `.env`. Keep the file private.

2. Start Postgres and apply the migrations:

   ```sh
   docker compose up -d postgres migrate
   ```

3. Create the demo tenant and issue a commander credential. The key is printed only once; save it securely.

   ```sh
   docker compose run --rm --no-deps api uv run --no-sync sre-agent tenant create demo
   docker compose run --rm --no-deps api uv run --no-sync sre-agent key issue \
     --tenant demo --actor commander --role commander
   ```

4. Register an environment before sending alerts to it. For the canonical OpenTelemetry Demo configuration, start the demo telemetry stack first, make its addresses reachable from the worker container, and then run:

   ```sh
   docker compose run --rm --no-deps api uv run --no-sync sre-agent environment add \
     --tenant demo --name lab-shop-1 --adapter otel_demo \
     --config "$(cat ../otel-demo/compose.json)" \
     --inventory /config/otel-demo/inventory.json
   ```

   The JSON configuration is read on the host; the inventory is read from the container's read-only `/config/otel-demo` mount. See [the deployment guide](deploy/app/README.md) for telemetry and S3 details.

5. Start the application:

   ```sh
   docker compose up -d api worker frontend
   ```

   Open [http://127.0.0.1:3000/login](http://127.0.0.1:3000/login) and sign in with the issued key. The API listens on `127.0.0.1:8000`; its interactive OpenAPI documentation is at `/docs`.

Leaving `SRE_MODEL_ID` unset runs the deterministic investigation without a model provider. For a shared deployment, put an authenticating and authorizing TLS reverse proxy in front of the application; localhost port binding is not a substitute for access control.

## Local development

Prerequisites for running the processes directly are Python 3.13+, [uv](https://docs.astral.sh/uv/), Node.js 22+, and a Postgres database reachable through `SRE_DATABASE_URL`.

### Backend

```sh
cd backend
uv sync --frozen
export SRE_DATABASE_URL='postgresql://sre:password@127.0.0.1:5432/sre'
# Optional: retain redacted trace samples on the local filesystem.
export SRE_SAMPLES='file:///tmp/sre-agent-samples'
uv run sre-agent migrate
uv run sre-agent api --host 127.0.0.1 --port 8000
```

In another shell, start the worker from the same directory with the same environment:

```sh
cd backend
uv run sre-agent worker
```

Use `sre-agent tenant create`, `sre-agent key issue`, and `sre-agent environment add` for first-time bootstrap, as shown in the Compose quickstart. Run `uv run sre-agent --help` for all administration, demo, and evaluation commands.

### Frontend

```sh
cd frontend
npm ci
export API_INTERNAL_URL='http://127.0.0.1:8000'
export SESSION_SECRET='replace-with-a-secret-of-at-least-32-bytes'
npm run dev
```

The console is available at `http://127.0.0.1:3000`. Each user signs in with an individual API key. The Next.js server keeps that key in an encrypted, HTTP-only session cookie and adds it only to same-origin `/api/backend` proxy requests; the key is not exposed to browser code.

## Configuration

Compose reads `deploy/app/.env`. When running processes directly, export the variables in the shell instead.

| Variable | When required | Purpose |
|---|---|---|
| `SRE_DATABASE_URL` | API, worker, and administration commands | Postgres connection string. |
| `SRE_SAMPLES` | Optional | `file:///folder` or `s3://bucket/prefix` for redacted trace samples. Unset disables sample retention. |
| `SESSION_SECRET` | Frontend login and proxy | Secret of at least 32 bytes used to encrypt per-user session cookies. |
| `API_INTERNAL_URL` | Frontend; optional | Server-side API upstream. Defaults to `http://127.0.0.1:8000`. |
| `SRE_MODEL_ID` | Optional model loop | Enables model planning/synthesis/review when configured completely. |
| `SRE_MODEL_REVISION` | With `SRE_MODEL_ID` | Exact model revision sent to the provider. |
| `SRE_MODEL_API_KEY` | With `SRE_MODEL_ID` | Provider or gateway credential. |
| `SRE_MODEL_INPUT_COST_PER_MILLION` | With `SRE_MODEL_ID` | Positive USD price per million input tokens. |
| `SRE_MODEL_OUTPUT_COST_PER_MILLION` | With `SRE_MODEL_ID` | Positive USD price per million output tokens. |
| `SRE_MODEL_BASE_URL` | For an Anthropic-compatible gateway | Gateway endpoint; remote gateways must use HTTPS. |
| `SRE_MODEL_TIMEOUT_SECONDS` | Optional | Model call timeout; defaults to 20 seconds. |
| `SRE_API_KEY` | Demo and latency CLI commands | Credential used by those commands to call the API. |

Worker concurrency, polling, leases, attempts, wall-clock budget, tool timeout, queue limits, and sample retention also have `SRE_*` settings. See [`backend/src/sre_agent/settings.py`](backend/src/sre_agent/settings.py) for defaults and validation. Credentials and prices are not stored in report rows.

## HTTP API

All `/v1` routes require `Authorization: Bearer <api-key>`. Roles are resolved from the credential, not from request-body tenant fields:

| Role | Access |
|---|---|
| `source` | Send alerts. |
| `viewer` | Read incidents, evidence, events, and reviews. |
| `commander` | Send alerts, read incidents, manage investigations, and write reviews. |

Example alert intake (replace the onset with a recent ISO-8601 timestamp and use a fresh idempotency key for each new alert):

```http
POST /v1/incidents HTTP/1.1
Host: 127.0.0.1:8000
Authorization: Bearer <api-key>
Idempotency-Key: <unique-key>
Content-Type: application/json

{
  "environment": "lab-shop-1",
  "fingerprint": "checkout-error-rate-high",
  "service": "checkout",
  "onset": "2026-12-31T03:00:00Z",
  "window_seconds": 600,
  "severity": "high",
  "affected_route": "POST /checkout"
}
```

A successful intake returns `202` with `incident_id`, `state`, `correlated`, and `alert_count`. The service must belong to the named environment's inventory. Important routes include:

| Method and path | Purpose |
|---|---|
| `GET /v1/incidents` | List and filter the incident queue. |
| `GET /v1/incidents/{id}` | Read incident state, report, observations, and tool calls. |
| `GET /v1/incidents/{id}/observations/{evidence_id}` | Read one evidence observation and any available sample link. |
| `GET /v1/incidents/{id}/events` | Read the ordered event timeline. |
| `POST /v1/incidents/{id}/reviews` | Accept, correct, or reject a report revision and add a handover note. |
| `POST /v1/incidents/{id}/cancel` | Cancel an investigation. |
| `POST /v1/incidents/{id}/investigations` | Start a new investigation and report revision. |
| `GET /healthz` | Process liveness. |
| `GET /readyz` | Database-backed readiness. |

Mutating routes accept `Idempotency-Key`; retries with the same key and body return the original result. See `/docs` and [`docs/SPEC.md`](docs/SPEC.md) for the complete schemas and error contract.

## Evaluation and recorded evidence

The evaluation commands operate on a blind RE2-OB export under `.data/`; they do not implicitly download data or spend the locked split.

```sh
cd backend
uv run sre-agent eval run --split dev --arm deviation
uv run sre-agent eval score --split dev --arm deviation
```

The available arms are `deviation`, `single_model`, and `agent`. Model-backed arms require the model settings above. For a real API/worker latency run, follow [`deploy/dev/README.md`](deploy/dev/README.md). Locked-split export, execution, and scoring require the freeze and authorization guards described in [`docs/DECISIONS.md`](docs/DECISIONS.md).

The checked-in [evidence pack](docs/evidence/README.md) records the following results; these are historical artifacts, not a claim that this README change reran them:

| Measure | Recorded result |
|---|---:|
| Deterministic dev top-1 | 30/30 (100%) |
| Fabricated citation references / trajectory errors | 0 / 0 |
| Real API accepted-to-report p95 at five concurrent investigations | 3.489 s; gate pass |
| Backend / frontend tests in the evidence run | 1263 / 39 passed |

The dev result describes rules checked against the dev data, not independent generalization. Real provider-backed model accuracy and cost, the locked 60-case split, a live OpenTelemetry Demo shop, and production cloud deployment remain unmeasured in that evidence pack. Benchmark diagnosis time is not real-world MTTR.

## Tests and static checks

Run the checks for the surface you change. From `backend/`:

```sh
uv run pytest
uv run ruff check .
uv run mypy
```

From `frontend/`:

```sh
npm run typecheck
npm run lint
npm test
npm run build
```

Some backend tests are marked `pg`, `data`, or `slow`; data-dependent evaluation tests require the appropriate blind export. The test markers and pytest configuration are in [`backend/pyproject.toml`](backend/pyproject.toml).

## Repository map

- [`backend/`](backend/) — FastAPI API, durable worker, domain logic, MCP tools, telemetry adapters, migrations, and evaluation code.
- [`frontend/`](frontend/) — Next.js console, same-origin backend proxy, encrypted sessions, and review UI.
- [`deploy/app/`](deploy/app/) — Compose deployment, Dockerfiles, environment example, and bootstrap guide.
- [`deploy/dev/`](deploy/dev/) — real API/worker latency harness.
- [`deploy/otel-demo/`](deploy/otel-demo/) — OpenTelemetry Demo adapter configuration and service inventory.
- [`docs/SPEC.md`](docs/SPEC.md) — product and API specification.
- [`docs/DECISIONS.md`](docs/DECISIONS.md) — architectural and evaluation decisions.
- [`docs/evidence/README.md`](docs/evidence/README.md) — measured results, ablations, demo, and limitations.
- [`TEST_PLAN.md`](TEST_PLAN.md) — detailed verification plan.

## Scope and safety boundary

The v1 tool allowlist is read-only. Human review labels are stored separately from model predictions, and reports preserve evidence and model provenance for audit. Trace-sample expiry does not erase the observation summary or report. Second-cluster support, runbook retrieval, approved lab remediation, and historical reviewed-case retrieval are deferred by the specification; they are not silently enabled by this deployment.
