# Slice 3: MCP Tools, Redaction, Samples and Live Adapters Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The worker reaches its four read-only tools over MCP, everything that leaves them is redacted, trace samples are
kept behind signed links that expire, and an environment can point at a live OpenTelemetry Demo instead of a recording.

**Architecture:** `ToolService` stays the one place that validates arguments, binds services to the inventory and, from
now on, redacts. A low-level MCP server wraps it, one server per environment, and a small client turns MCP answers back
into the worker's `ToolClient`. Samples go to a store with two implementations, a folder and S3. Live adapters implement
the existing `TelemetryBackend` protocol, so nothing above the adapter boundary changes.

**Tech Stack:** `mcp` 2.4 (low-level server, `mcp.Client`), `boto3` (optional extra), `httpx`; tests with `moto` and
`httpx.MockTransport`.

**Spec:** `docs/SPEC.md` SRE-04 AC1, §5.1, §5.4, §9 (expired sample), §10, §12 week 3; readings in `docs/DECISIONS.md`.

## Global Constraints

- Exactly four tools exist: `metric_window`, `trace_sample`, `search_logs`, `list_changes`. None can change anything.
- Every call is bound in code to one tenant's environment. Service names must be in its inventory.
- Tokens, emails and payment fields are removed before storage and before a model sees them; each observation records it.
- Signed links are short-lived and tenant-scoped. An expired sample leaves the summary, the numbers and the report intact.
- No code outside `telemetry/` may know whether telemetry is recorded or live.
- Credentials for live sources are named in an environment's settings, never stored there.

## Review Focus

- A secret cut in half by the length limit, so that the pattern no longer matches: redaction runs before any clipping.
- "Payment request failed. Invalid token." is the key evidence of the worked pair and must survive redaction.
- A tool that hangs: the call ends at its timeout, and the next call over the same connection still works.
- A sample store that is down: the investigation finishes with its evidence, only the link is missing.
- A live source that answers 200 with an error inside, or with half an answer: a failed or partial source, never "healthy".

---

### Task 1: Redaction

**Files:** Create `src/sre_agent/tools/redact.py`; Modify `tools/service.py`, `agent/collect.py`; Test
`tests/tools/test_redact.py`, `tests/tools/test_service.py`

**Produces:** `redact(text: str) -> str`, `redact_columns(frame, columns) -> pl.DataFrame`, `is_redacted(value) -> bool`.
Placeholders look like `[redacted:email]`. Rules use only syntax that Python and Rust regular expressions share, so
polars can pick out the few lines worth rewriting.

- [x] Tests: each rule on a real-looking line; card numbers need a valid check digit and a known grouping; UUIDs, trace
  ids, timestamps, addresses and "Invalid token" stay; running twice changes nothing; the quick filter never skips a line
  the rules would change; the shop's `Charge` request keeps its amount and loses number, CVV and expiry.
- [x] `ToolService` redacts messages, status messages, operations, routes, addresses and change summaries as they arrive.
- [x] `Observation.redacted` is true exactly when a placeholder is in what it shows.

### Task 2: MCP server and client

**Files:** Create `src/sre_agent/tools/server.py`, `src/sre_agent/tools/client.py`; Modify `worker/main.py`, `cli.py`;
Test `tests/tools/test_mcp.py`, `tests/test_cli.py`

**Produces:** `build_server(service: ToolService, name: str) -> Server`, `connect(server) -> AsyncIterator[ToolClient]`,
`sre-agent mcp --tenant T --environment E` (stdio).

- [x] Tests: the list is exactly the four tools, all marked read-only, with input and output schemas; an answer over MCP
  equals the direct answer; every `ToolError` keeps its code, message and retryability; a mutating or unknown tool is
  refused by the client and by the server; an unexpected failure shows no internals; a call that times out leaves the
  connection usable; the stdio command answers as the in-process server does.

### Task 3: Trace samples with signed links

**Files:** Create `src/sre_agent/samples.py`, `api/samples.py`; Modify `settings.py`, `db/evidence.py`, `db/investigations.py`,
`api/routes.py`, `api/schemas.py`; Test `tests/test_samples.py`, `tests/api/test_samples.py`

**Produces:** `SampleStore` protocol (`put(key, body)`, `link(key) -> Link | None`), `FolderSamples`, `S3Samples`,
`open_samples(settings) -> SampleStore | None`; `sample` on the observation detail: a link, `expired`, or null.

- [x] Tests: both stores behind one contract (S3 with `moto`); a link works once signed and fails when altered, expired or
  moved to another tenant's key; keys cannot leave the folder; a retried step overwrites its own sample; a store that
  fails costs only the link; an expired sample leaves the observation readable.

### Task 4: Live adapters

**Files:** Create `src/sre_agent/telemetry/live/{__init__,source,names,prometheus,jaeger,opensearch,kubernetes}.py`; Modify
`telemetry/adapters.py`; Test `tests/telemetry/live/`

**Produces:** adapter `otel_demo` with one settings block per source; each source fails alone.

- [x] Contract tests against made-up answers in the documented formats: success, empty, error inside a 200, 401, timeout, cut-off result.
- [x] Nothing about feature flags reaches a result, whatever the source returns.

### Task 5: Injection smoke test

**Files:** Test `tests/worker/test_injection.py`

- [x] A log line, a span message and a change summary each ask for a restart. The run makes the same calls as without
  them, changes nothing outside the investigation's own rows, and the report recommends no action.
- [x] The same text cannot end its quotes and go on as if it were the report.
