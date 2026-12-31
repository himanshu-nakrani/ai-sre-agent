# Slice 8: Portfolio Evidence Pack

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Publish an honest, reproducible account of what works, what was measured, and what remains unmeasured.

**Spec:** `docs/SPEC.md` §13, §12 week 8.

### Tasks

- [x] Publish the dev scorecard, real API latency report/JSON, and three-case dev ablation gallery under `docs/evidence/`.
- [x] Record a 6.76-second WebM walkthrough of the authenticated queue, verified replay pair, and incident evidence without showing credentials.
- [x] Document backend/frontend/browser verification and the exact commands needed to reproduce the dev latency gate.
- [x] State explicitly that real provider arms, the locked 60, and a live shop are unmeasured; do not claim production MTTR improvement.
- [x] Update the root README and decision log with current capabilities and links.

### Verification

- [x] Evidence index: `docs/evidence/README.md`.
- [x] Demo metadata validated: **6.76 s, 800×450, VP8/WebM**.
- [x] Reproduction harness passes compilation, Ruff, and mypy and completed the real dev measurement.
- [x] Full backend suite: **1263 passed**; frontend: **39 passed** plus typecheck, lint, and standalone build.
