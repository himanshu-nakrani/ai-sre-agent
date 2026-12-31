# Slice 5: Review API and Incident Console

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let a commander inspect evidence and record accept/correct/reject outcomes with handover notes while predictions remain immutable.

**Spec:** `docs/SPEC.md` SRE-05, SRE-06, §7.5, §10, §12 week 5.

### Tasks

- [x] Review POST/GET/PUT routes with tenant isolation, latest-revision checks, inventory-valid corrections, original-reviewer edits, and idempotency.
- [x] Separate human labels from report predictions and append actor/trace-aware `review.saved` events.
- [x] Next.js queue, filters, incident/evidence views, score decomposition, tool/event timelines, polling, and review controls.
- [x] Per-user API-key login with `/v1/me` verification, encrypted HTTP-only sessions, logout, and actor/role display.
- [x] Mutation origin checks, streaming 64 KiB body bound, anti-framing headers, and direct-versus-API sample delivery.
- [x] Replay comparisons require saved reports, replay adapters, expected modes, payment context, and cited evidence only.
- [x] Review-edit retries use stable fingerprinted idempotency keys.

### Verification

- [x] Review/API focused tests: **66 passed**.
- [x] Frontend typecheck, lint, **39 tests**, and standalone production build passed.
- [x] Playwright against the real local stack: accepted, corrected, and rejected reviews; separate human labels; login/logout; valid and swapped replay IDs. BrowserOS neo was unavailable and is not claimed as verified.
- [x] HTTP probes: cross-site mutation 403, oversized body 413, anti-framing headers present, incident state unchanged.
- [x] 390 px viewport has no horizontal overflow.
