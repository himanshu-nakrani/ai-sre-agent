# Mistral-generated synthetic eval datasets (2027-01-01)

## Release summary

This branch contains original, programmatically generated synthetic evaluation data for `ai-sre-agent`. It contains no real personal data, production telemetry, customer records, or copied copyrighted text. All services, incidents, identifiers, timestamps, logs, metrics, traces, and actions are synthetic.

Generation used **Mistral `mistral/mistral-5-flash:xhigh`** workers with deterministic standard-library Python generator **`mistral-synthetic-v11`**, seed **`mistral-eval-2027-01-01-v11`**, and generator SHA-256 **`51af9222fed29cc4d2dbf61879cfb71e548de57eec11a5df4f52052593d3e8c2`**. Generation was grounded in the repository architecture and `docs/SPEC.md`.

| Dataset | Records | Bytes | 1,000-record batches | Stop reason |
|---|---:|---:|---:|---|
| `incident_scenarios.jsonl` | 13,000 | 104,380,968 | 13 | Next batch would exceed 100 MiB |
| `remediation_approval.jsonl` | 56,000 | 104,685,713 | 56 | Next batch would exceed 100 MiB |
| `root_cause_grading.jsonl` | 37,000 | 102,466,378 | 37 | Next batch would exceed 100 MiB |
| `alert_triage.jsonl` | 48,000 | 103,292,702 | 48 | Next batch would exceed 100 MiB |
| **Total** | **154,000** | **414,825,761** | **154** | Clean batch boundaries; no uncommitted tail |

The requested record targets were ceilings, not quotas. The 100 MiB per-file GitHub safety limit stopped each dataset before its target. Every file remains below 104,857,600 bytes. No LFS, overflow sibling, external data store, or manifest-in-data-commit workaround is used.

## Files and schemas

Each line is one UTF-8 JSON object. Required top-level fields are:

- `incident_scenarios.jsonl`: `{id, service_topology, alert, logs, metrics, traces, recent_changes, root_cause, evidence, correct_diagnosis, should_abstain}`. Records include synthetic topology, alerts, logs, metric windows, traces, changes, evidence citations, diagnosis/abstention labels, and nested generation provenance.
- `root_cause_grading.jsonl`: `{id, incident_summary, candidate_diagnosis, scores, overall_verdict, grader_rationale}`. `scores` contains `{correctness, evidence_use, calibration, actionability}`.
- `remediation_approval.jsonl`: `{id, incident, proposed_action, blast_radius, reversibility, expected_decision, rationale}`. `expected_decision` is `auto_execute`, `require_approval`, or `block`.
- `alert_triage.jsonl`: `{id, alert, context, severity, is_real_incident, duplicate_of, routing_team, rationale}`.

Nested objects intentionally carry additional structured fields required by the eval contracts; the lists above are the required top-level schema, not a claim that nested values are scalars.

## Coverage

- Incidents cover all nine requested domains: payments, search, messaging, ML serving, e-commerce, healthcare, logistics, gaming, and IoT. Each domain has 1,443–1,445 records.
- All 24 requested root causes are represented, with 464–465 non-abstention records per cause. Another 1,848 records are explicit insufficient-evidence abstentions; 11,152 records are non-abstaining.
- Incident severities: 3,108 critical, 3,343 high, 3,242 low, and 3,307 medium.
- Grading covers all seven candidate classes: correct, plausible-but-wrong, symptom-as-cause, overconfident-on-thin-evidence, correct-but-unactionable, right-cause-wrong-blast-radius, and correct-cause-missing-contributing-factor. Each class has 5,285–5,286 records. Verdicts are 5,286 accept, 21,142 revise, and 10,572 reject.
- Remediation decisions are balanced: 18,667 `auto_execute`, 18,667 `require_approval`, and 18,666 `block`. All 13 requested action types are represented.
- Alerts contain 38,400 real incidents and 9,600 noise/non-incident records, with domain routing and an observability route for noise. Cases include distinct duplicates, idempotent replays, 299/300/360-second correlation boundaries, environment/fingerprint separation, maintenance suppression, seasonal false positives, flapping, and isolated noise.

## Validation and deduplication

Generation workers wrote exclusive 1,000-record shards. The single-writer coordinator independently revalidated every shard before append, enforced the exact v11 provenance contract, canonicalized logical content excluding coordinator-assigned IDs for content deduplication, rejected duplicate IDs with different content, and appended only complete validated 1,000-record batches to the four exact paths.

Final full-file validation used `datasets/validate.py` plus independent `datasets/semantic_validate.py`; alert validation also runs `validate_alert_correlations`. Checks include strict JSON parsing and duplicate-key rejection, required schemas and value domains, stable evidence references, causal/topological/temporal consistency, trace/log participation and parent direction, grading evidence roles and score/label consistency, remediation exact-action policy binding, and alert root/duplicate/replay/boundary correlations in both directions.

| Dataset | Base + semantic valid | Unique IDs | Unique logical content | Duplicate content |
|---|---|---:|---:|---:|
| Incidents | 13,000 / 13,000 | 13,000 | 13,000 | 0 |
| Remediation | 56,000 / 56,000 | 56,000 | 56,000 | 0 |
| Grading | 37,000 / 37,000 | 37,000 | 37,000 | 0 |
| Alerts | 48,000 / 48,000 | 48,000 | 48,000 | 0 |

Every batch was committed separately with message `data: <dataset> batch N (+1000, total M)` and pushed immediately. The commit draft was restricted to the current dataset path; for large files it was explicitly taken with the eval commit namespace. After each commit, the driver verified that the commit contained exactly that path and that the Git blob SHA-256 matched the append receipt before pushing. Final coordinator state contains 154 batches, zero errors, and zero unpushed batches.

## Scope and limitations

- These are synthetic eval examples, not evidence of production reliability or model benchmark scores. Template-driven variation can be learned by a model; the corpora are not a substitute for held-out human-authored incidents.
- Counts are below the requested ceilings because of the per-file 100 MiB safety cap. Unreleased private shards are not part of this PR.
- Incident telemetry is realistic in structure but necessarily simplified relative to production observability systems. Multi-cause and cascading examples are synthetic causal models, not captured failures.
- Remediation records are **later-phase, exact-action, lab-only policy simulation data**. They do not authorize v1 or production execution. `auto_execute` is a label for the synthetic policy exercise, not permission to run an action.
- Read-only SPEC tool allowances, evidence/abstention behavior, and injection-as-quoted-data controls inform the incident design. This dataset branch does not alter RE2-OB registered dev/locked splits or freeze guards.
- Synthetic spot-check: the first three records of every dataset were parsed and manually inspected for schema, synthetic-only identifiers, coherent labels/rationales, and absence of real personal or production data. Full automated validation covers every record; manual review is only a spot-check, not a claim of exhaustive human review.

## Reproduction and verification

Tooling is in `datasets/generate.py`, `datasets/validate.py`, `datasets/semantic_validate.py`, and `datasets/coordinator.py`. From the repository root:

```bash
python3 -m py_compile datasets/coordinator.py datasets/generate.py datasets/validate.py datasets/semantic_validate.py
python3 datasets/coordinator.py status
python3 datasets/coordinator.py validate incident_scenarios
python3 datasets/coordinator.py validate remediation_approval
python3 datasets/coordinator.py validate root_cause_grading
python3 datasets/coordinator.py validate alert_triage
```

The coordinator's local SQLite state under `datasets/.work/` is intentionally ignored and is not required to read the JSONL files. Independent validators can also be run directly on the published files.
