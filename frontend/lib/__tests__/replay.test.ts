import { describe, expect, it } from "vitest";

import { resolveReplayColumns, toReplaySnapshot } from "@/lib/replay";
import type { Environment, IncidentDetail, ObservationOut, ReportOut } from "@/lib/types";

const ENVIRONMENTS: Environment[] = [{
  name: "recorded-shop",
  services: ["checkoutservice", "frontend", "paymentservice"],
  aliases: {
    checkoutservice: ["checkout"],
    frontend: [],
    paymentservice: ["payment"],
  },
}];

function observation(evidenceId: string): ObservationOut {
  return {
    evidence_id: evidenceId,
    source: "trace",
    service: "paymentservice",
    peer: null,
    signal: "server_error",
    verdict: "deviating",
    summary: `Evidence ${evidenceId}`,
    observed_at: "2026-01-15T03:01:00Z",
    sample_size: 1,
    partial: false,
    redacted: false,
  };
}

function report(overrides: Partial<ReportOut> = {}): ReportOut {
  return {
    incident_id: "incident-a",
    revision: 4,
    created_at: "2026-01-15T03:02:00Z",
    state: "complete",
    suspected_service: "paymentservice",
    failure_mode: "application_error",
    hypothesis: "The payment server returned an application error.",
    fault_interval: { start: null, end: null },
    evidence_ids: ["ev-support"],
    counter_evidence_ids: ["ev-counter"],
    alternatives: [],
    next_check: null,
    failed_sources: [],
    cut_short: null,
    warnings: [],
    data_as_of: "2026-01-15T03:02:00Z",
    hypotheses: [],
    candidates: [],
    provenance: {
      wall_time_ms: 10,
      tool_failures: [],
      model_id: null,
      model_revision: null,
      prompt_revision: null,
      token_usage: { input: 0, output: 0 },
      cost_usd: 0,
    },
    action_permitted: false,
    ...overrides,
  };
}

function incident(overrides: Partial<IncidentDetail> = {}): IncidentDetail {
  return {
    incident_id: "incident-a",
    environment: "recorded-shop",
    telemetry_adapter: "replay",
    fingerprint: "checkout-errors",
    service_hint: "checkoutservice",
    affected_route: "POST /checkout",
    severity: "high",
    state: "succeeded",
    onset_at: "2026-01-15T03:00:00Z",
    first_abnormal_at: "2026-01-15T03:01:00Z",
    first_seen_at: "2026-01-15T03:00:00Z",
    last_seen_at: "2026-01-15T03:02:00Z",
    alert_count: 1,
    suspected_service: "paymentservice",
    report_state: "complete",
    window_seconds: 600,
    event_sequence: 1,
    recent_changes: [],
    report: report(),
    report_revisions: [4],
    observations: [observation("ev-support"), observation("ev-counter"), observation("ev-uncited")],
    tool_calls: [],
    ...overrides,
  };
}

function unreachableIncident(): IncidentDetail {
  return incident({ report: report({ failure_mode: "connectivity" }) });
}

describe("replay provenance", () => {
  it("requires the replay adapter, a saved report, and the expected mode for each column", () => {
    expect(() => toReplaySnapshot(
      incident({ telemetry_adapter: "otel_demo" }), "paymentFailure", ENVIRONMENTS,
    )).toThrow("not the replay adapter");
    expect(() => toReplaySnapshot(
      incident({ report: null }), "paymentFailure", ENVIRONMENTS,
    )).toThrow("no saved report");
    expect(() => toReplaySnapshot(
      incident(), "paymentUnreachable", ENVIRONMENTS,
    )).toThrow("requires connectivity");
    expect(() => toReplaySnapshot(
      unreachableIncident(), "paymentFailure", ENVIRONMENTS,
    )).toThrow("requires application_error");
  });

  it("requires an inventory-valid payment suspect instead of payment text in a route", () => {
    expect(() => toReplaySnapshot(incident({
      affected_route: "POST /checkout",
      report: report({ suspected_service: "checkoutservice" }),
    }), "paymentFailure", ENVIRONMENTS)).toThrow("inventory-valid payment service");

    expect(() => toReplaySnapshot(incident({
      affected_route: "POST /payment/authorize",
      report: report({ suspected_service: "checkoutservice" }),
    }), "paymentFailure", ENVIRONMENTS)).toThrow("inventory-valid payment service");

    expect(() => toReplaySnapshot(incident({
      affected_route: "POST /payment/authorize",
      report: report({ suspected_service: null }),
    }), "paymentFailure", ENVIRONMENTS)).toThrow("inventory-valid payment service");
  });

  it("resolves an approved payment alias case-insensitively and requires its inventory", () => {
    const alias = toReplaySnapshot(incident({
      report: report({ suspected_service: " Payment " }),
    }), "paymentFailure", ENVIRONMENTS);
    expect(alias.suspectedService).toBe("Payment");

    expect(() => toReplaySnapshot(
      incident(), "paymentFailure", [],
    )).toThrow("no service inventory");
  });

  it("includes only cited supporting and counter observations", () => {
    const snapshot = toReplaySnapshot(incident(), "paymentFailure", ENVIRONMENTS);
    expect(snapshot.evidence.map((item) => item.evidence_id)).toEqual(["ev-support", "ev-counter"]);
    expect(snapshot.evidence.some((item) => item.evidence_id === "ev-uncited")).toBe(false);
    expect(snapshot.reportRevision).toBe(4);
    expect(snapshot.failureMode).toBe("application_error");
  });

  it("rejects zero citations and citations with no available observation", () => {
    expect(() => toReplaySnapshot(incident({
      report: report({ evidence_ids: [], counter_evidence_ids: [] }),
    }), "paymentFailure", ENVIRONMENTS)).toThrow("no cited supporting or counter observations");

    expect(() => toReplaySnapshot(incident({
      report: report({ evidence_ids: ["ev-missing"], counter_evidence_ids: [] }),
    }), "paymentFailure", ENVIRONMENTS)).toThrow("no available observations for its citations");
  });

  it("keeps a valid column when the other column has the wrong mode", async () => {
    const resolved = await resolveReplayColumns({
      paymentFailure: Promise.resolve(unreachableIncident()),
      paymentUnreachable: Promise.resolve(unreachableIncident()),
    }, ENVIRONMENTS);

    expect(resolved.columns.paymentFailure).toBeNull();
    expect(resolved.errors.paymentFailure).toBeInstanceOf(Error);
    expect(resolved.columns.paymentUnreachable?.snapshot.failureMode).toBe("connectivity");
    expect(resolved.errors.paymentUnreachable).toBeUndefined();
  });

  it("keeps a valid column when the other incident request fails", async () => {
    const resolved = await resolveReplayColumns({
      paymentFailure: Promise.reject(new Error("incident not found")),
      paymentUnreachable: Promise.resolve(unreachableIncident()),
    }, ENVIRONMENTS);

    expect(resolved.columns.paymentFailure).toBeNull();
    expect(resolved.errors.paymentFailure).toEqual(new Error("incident not found"));
    expect(resolved.columns.paymentUnreachable?.snapshot.incidentId).toBe("incident-a");
  });
});
