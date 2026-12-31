# Slice 6: Comparative Evaluation Arms

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Compare deterministic ranking, one-shot model diagnosis, and the full investigative agent under one blind replay protocol.

**Spec:** `docs/SPEC.md` §11, §12 week 6.

### Tasks

- [x] Keep `deviation` deterministic; add `single_model` with exactly one bounded call and `agent` through the public production worker attempt.
- [x] Use real Postgres ledgers/checkpoints and MCP replay tools for `agent`; no duplicate in-memory agent path.
- [x] Preserve tokens, cost, served models, citation occurrences, policy errors, and trajectories on failed cases.
- [x] Separate fabricated IDs from valid-but-unexposed IDs and other citation-policy errors; preserve repeated occurrences.
- [x] Add trajectory validation, Wilson intervals, paired bootstrap clusters, exact McNemar tests, and cost reporting.
- [x] Compare complete client/settings identity: family, exact revision, gateway origin, and URL hash.
- [x] Add bounded concurrency with input-order artifacts and queue-inclusive replay-arm wall time.

### Verification

- [x] **88 focused eval tests passed**, including synthetic locked guards and late-failure history.
- [x] Real dev `deviation`: **30/30**, zero fabricated references, zero trajectory errors.
- [x] Real provider-backed model arms remain unmeasured because no provider credential was available; fake-provider tests are not presented as provider results.
