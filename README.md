# Autonomous AI SRE Agent

Diagnose a service incident with ranked hypotheses, evidence IDs, counterevidence, and abstention when telemetry is insufficient. Read-only tools first; approval-bound lab actions later.

## First release
- Alert correlation (tenant/environment/fingerprint/5-min window)
- Investigation worker: metrics, traces, logs, changes via MCP tools
- Evidence checker: reject invented IDs, require alternative explanation
- Worked case: OpenTelemetry demo paymentFailure vs paymentUnreachable

## Evaluation
RCAEval RE2-OB: 30 dev / 60 held-out, target >=42/60 top-1 and +5pts over stronger baseline; abstentions counted as misses, reported separately.

## Build order
1. Replay + deterministic ranking + scoring
2. Read-only tools + evidence viewer
3. Worker deploy, kill mid-run, recovery without duplicate report

---
Private portfolio project. Spec: GenAI Project Specifications (2026-12-29). Build order across portfolio: llm-eval-platform -> ai-sre-agent -> multi-agent-execution (with Aegis) -> llm-gateway.
