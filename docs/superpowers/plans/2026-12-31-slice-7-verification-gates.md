# Slice 7: Verification Gates

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Measure latency, adversarial behavior, and diagnosis quality without spending the one-shot locked set prematurely.

**Spec:** `docs/SPEC.md` §11.4-11.5, §12 week 7.

### Tasks

- [x] Measure accepted-to-report latency through real HTTP intake and the durable worker, not arm-local timing.
- [x] Count actual POST attempts separately from pre-POST timeouts; force gate failure for failed or unattempted cases.
- [x] Support per-case replay environments and collision-safe fingerprints.
- [x] Run the real 30-case dev gate at five concurrent investigations: **30/30 reports, zero failures, 3.489 s p95, pass**.
- [x] Produce three real dev source-ablation abstention examples with failed sources and concrete next checks.
- [x] Verify synthetic locked export/run/score guards without touching real locked data.
- [ ] Export, run, and score the real locked 60 after a separately reviewed model/prompt/weight freeze and explicit authorization. **Not performed in this pass; gate unmeasured.**
- [ ] Validate adapters against a running OpenTelemetry Demo shop. **Not performed because Docker, Podman, and Kubernetes were unavailable.**

### Evidence

- [x] [Dev latency report](../../evidence/dev-latency.md) and [JSON](../../evidence/dev-latency.json).
- [x] [Failure gallery](../../evidence/failure-gallery.json).
- [x] Full backend suite: **1263 passed**; frontend: **39 passed** plus typecheck, lint, and build.
