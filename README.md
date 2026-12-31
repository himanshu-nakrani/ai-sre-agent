# Autonomous AI SRE Agent

Diagnose a service incident with ranked hypotheses, stable evidence IDs, counterevidence, and abstention when telemetry is insufficient. Version 1 is read-only: no remediation tools are exposed.

## Implemented

- Tenant/environment/fingerprint alert correlation with idempotent intake and a five-minute anchored window.
- Postgres outbox, leased/fenced workers, LangGraph checkpoints, kill/resume recovery, and exactly one report per investigation.
- Four read-only MCP tools with inventory binding, argument validation, redaction, expiring trace samples, and injection tests.
- Deterministic ranking and abstention, plus a bounded model planner, synthesis, and citation reviewer with deterministic fallback.
- Durable model identity, token/cost provenance, served-revision checks, and citation-attempt auditing.
- Next.js queue, incident/evidence views, tool/event timelines, per-user encrypted sessions, and accept/correct/reject reviews with handover notes.
- Verified paymentFailure/paymentUnreachable replay comparison; live incidents and mismatched outcomes are rejected.
- Three eval arms (`deviation`, `single_model`, `agent`), trajectory checks, citation occurrence accounting, paired statistics, and real API latency measurement.

## Run locally

- Backend: `cd backend && uv sync && uv run sre-agent --help`
- Frontend: `npm ci --prefix frontend && npm run dev --prefix frontend`
- Container deployment and per-user bootstrap: [deploy/app/README.md](deploy/app/README.md)
- Real 30-case dev API/worker harness: [deploy/dev/README.md](deploy/dev/README.md)

The frontend requires each user to sign in at `/login` with an individual API key. Shared deployments also require an authenticating and authorizing TLS reverse proxy.

## Measured evidence

- Dev deterministic baseline: **30/30 top-1**, zero fabricated references, zero trajectory errors.
- Real API latency at five concurrent investigations: **3.489 s p95**, 30/30 reports, zero failures; gate **pass**.
- Backend: **1263 tests passed**. Frontend: **39 tests passed**, with typecheck, lint, and standalone build clean.
- Full results, three dev ablation examples, limitations, and a 6.76-second demo: [docs/evidence/README.md](docs/evidence/README.md).

Real provider-backed model accuracy/cost, the locked 60, and a live OpenTelemetry Demo shop are **unmeasured** in this evidence pack. The locked split was not exported, run, or scored. Benchmark diagnosis time is not real-world MTTR.

## Specification and deferred scope

See [docs/SPEC.md](docs/SPEC.md) and [docs/DECISIONS.md](docs/DECISIONS.md). Second cluster, runbook retrieval, approved lab remediation, and historical reviewed-case retrieval remain deferred until after the diagnosis gate.

Private portfolio project. Portfolio build order: `llm-eval-platform` → `ai-sre-agent` → `multi-agent-execution` (with Aegis) → `llm-gateway`.
