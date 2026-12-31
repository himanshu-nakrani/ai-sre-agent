# Evidence pack

Measured results are separated from implemented-but-unmeasured capabilities. No locked case was exported, run, or scored, and no real model provider was called.

## Measured on the dev split

| Measure | Result | Artifact |
|---|---:|---|
| Deterministic deviation top-1 | **30/30 (100%)**, Wilson 95% interval 89%–100% | [Scorecard](dev-deviation.md) |
| Abstentions / failed cases | 0/30 / 0/30 | [Scorecard](dev-deviation.md) |
| Fabricated citation references | **0** | [Scorecard](dev-deviation.md) |
| Trajectory errors | **0** | [Scorecard](dev-deviation.md) |
| Model cost | $0.0000 (no model used) | [Scorecard](dev-deviation.md) |
| Real API accepted-to-report p95 at 5 concurrent | **3.489 s**, gate **pass** | [Report](dev-latency.md) · [JSON](dev-latency.json) |
| Real API reports / failures / unattempted | 30 / 0 / 0 | [JSON](dev-latency.json) |

The 30/30 dev result describes rules written and checked against the dev data. It is not independent generalization evidence and says nothing about the locked 60. Earlier sensitivity checks also found all 256 weight combinations at 30/30, so the weights are not validated by that result.

The latency gate used the real FastAPI intake, durable worker, Postgres checkpoints, MCP replay tools, and 30 separate replay environments. p95 covers successful accepted-to-report durations; any failed or unattempted case would force failure. Benchmark diagnosis time is **not real-world MTTR**.

Reproduce with [the dev harness instructions](../../deploy/dev/README.md).

## Failure gallery: real dev ablations

These are deterministic source-ablation outcomes through the production assessment and wording path. Labels were joined only after label-free predictions were produced. `failure-gallery.json` contains full warnings, arguments, and evidence IDs.

| Dev case | Ablation | Expected | Outcome | Failed sources | Concrete next check |
|---|---|---|---|---|---|
| `case_00ebbf695f34` | metrics + traces removed | `productcatalogservice` | `insufficient_evidence` | `metric_window`, `trace_sample` | `metric_window`: “Which service left its own baseline, and when?” |
| `case_1a282006290c` | traces removed | `currencyservice` | `insufficient_evidence` | `trace_sample` | `trace_sample`: “Which of these services fails on its own, and which only passes on what it calls?” |
| `case_80df9c2b9bf1` | metrics removed | `currencyservice` | `insufficient_evidence` | `metric_window` | `metric_window`: “Which service left its own baseline, and when?” |

These are abstention examples, not locked-set failures and not claims of production incidence.

## Demo recording

[Watch the 6.76-second WebM demo](demo.webm). It shows the authenticated queue, the verified paymentFailure/paymentUnreachable comparison, and incident evidence from a real local API/worker/Postgres stack. No credential is shown. It is a replay demonstration, not a live OpenTelemetry Demo shop and not an MTTR claim.

## Verification completed

| Surface | Verification |
|---|---|
| Backend | **1263 tests passed in 95.36 s** |
| Static backend checks | Ruff and strict mypy clean across **84 source files**; the dev harness also passes compilation, Ruff, and mypy |
| Eval harness | **88 focused eval tests passed**, including all three arms, failure history, citation occurrences, trajectory, gateway identity, and synthetic locked guards |
| Frontend | Typecheck and lint clean; **39 tests passed**; standalone production build passed |
| Playwright against the real local stack | Queue and evidence views; accepted, corrected, and rejected reviews with separate labels; per-user login/logout; valid replay pair and swapped-ID rejection |
| HTTP security | Cross-site mutation **403**, oversized body **413**, `frame-ancestors 'none'`, `X-Frame-Options: DENY`; incident state unchanged |
| Responsive layout | 390 px viewport with no horizontal overflow |

## Implemented but not measured here

- **Real model arms:** `single_model` and `agent` are implemented and tested with deterministic fake providers, including cost, served-model identity, citation fabrication, and late-failure history. No provider credential was available, so their real dev accuracy, latency, and cost are **unmeasured**.
- **Locked 60:** explicitly not exported, run, or scored in this pass. The locked gate remains **unmeasured** and requires a separately reviewed freeze and authorization.
- **Live OpenTelemetry Demo:** adapters have contract tests, but Docker, Podman, and Kubernetes were unavailable. A real running shop was **not validated**.
- **Production deployment:** Compose and image configurations were statically validated and the real local stack was exercised. No cloud resource was created.

BrowserOS neo was not connected during verification, so no BrowserOS neo verification is claimed. Browser results above came from Playwright driving the real local HTTP stack, not from in-process component tests alone.

Deferred by the spec and therefore not treated as missing v1 work: second cluster, runbook retrieval, approved lab remediation, and historical reviewed-case retrieval.
