import { describe, expect, it } from "vitest";

import {
  compareIncidents,
  formatDuration,
  formatRelativeTime,
  formatScore,
  formatTimestamp,
  isSampleExpired,
  sampleHref,
  scoreContributions,
} from "@/lib/format";
import type { IncidentSummary, ScoredService } from "@/lib/types";

const BASE_INCIDENT: IncidentSummary = {
  incident_id: "incident-a",
  environment: "replay",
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
};

const CANDIDATE: ScoredService = {
  service: "paymentservice",
  score: 0.54,
  earliness: 0.5,
  path_coverage: 0.8,
  corroboration: 0.6,
  counter_evidence: 0.25,
  first: "2026-01-15T03:01:00Z",
  failure_mode: "application_error",
  propagated_from: null,
  sources: ["metric", "trace"],
};

describe("incident queue formatting", () => {
  it("sorts severity descending and oldest first within a severity", () => {
    const newer = { ...BASE_INCIDENT, incident_id: "newer", first_seen_at: "2026-01-15T03:05:00Z" };
    const older = { ...BASE_INCIDENT, incident_id: "older", first_seen_at: "2026-01-15T03:01:00Z" };
    const critical = {
      ...BASE_INCIDENT,
      incident_id: "critical",
      severity: "critical" as const,
      first_seen_at: "2026-01-15T03:09:00Z",
    };

    expect([newer, critical, older].sort(compareIncidents).map((incident) => incident.incident_id)).toEqual([
      "critical",
      "older",
      "newer",
    ]);
  });

  it("formats durations, scores, relative times, and missing timestamps", () => {
    expect(formatDuration(999)).toBe("999 ms");
    expect(formatDuration(1500)).toBe("1.5 s");
    expect(formatDuration(12_000)).toBe("12 s");
    expect(formatScore(0.12356)).toBe("0.124");
    expect(formatTimestamp(null)).toBe("—");
    expect(formatTimestamp("2026-01-15T03:01:00Z")).toContain("2026");
    expect(formatTimestamp("2026-01-15T03:01:00Z")).toMatch(/UTC$/);
    expect(formatRelativeTime("2026-01-15T02:55:00Z", Date.parse("2026-01-15T03:00:00Z"))).toBe("5m ago");
    expect(formatRelativeTime("2026-01-15T05:00:00Z", Date.parse("2026-01-15T03:00:00Z"))).toBe("in 2h");
  });
});

describe("evidence formatting", () => {
  it("keeps counter-evidence negative in the score decomposition", () => {
    const contributions = scoreContributions(CANDIDATE);
    expect(contributions.earliness).toBeCloseTo(0.1);
    expect(contributions.path_coverage).toBeCloseTo(0.24);
    expect(contributions.corroboration).toBeCloseTo(0.18);
    expect(contributions.counter_evidence).toBeCloseTo(-0.05);
  });

  it("recognizes explicit and timestamp-based sample expiry", () => {
    const now = Date.parse("2026-01-15T03:05:00Z");
    expect(isSampleExpired({ state: "expired", delivery: "api", url: null, url_expires_at: null }, now)).toBe(true);
    expect(
      isSampleExpired(
        { state: "available", delivery: "api", url: "/samples/a", url_expires_at: "2026-01-15T03:04:59Z" },
        now,
      ),
    ).toBe(true);
    expect(
      isSampleExpired(
        { state: "available", delivery: "api", url: "/samples/a", url_expires_at: "2026-01-15T03:05:01Z" },
        now,
      ),
    ).toBe(false);
  });

  it("routes only API-delivered relative and absolute folder links through the proxy", () => {
    expect(sampleHref({
      state: "available",
      delivery: "api",
      url: "/samples/ev_1?expires=10&signature=a",
      url_expires_at: null,
    })).toBe("/api/backend/samples/ev_1?expires=10&signature=a");
    expect(sampleHref({
      state: "available",
      delivery: "api",
      url: "http://127.0.0.1:8000/samples/ev_2?expires=20",
      url_expires_at: null,
    })).toBe("/api/backend/samples/ev_2?expires=20");
  });

  it("returns absolute direct S3 presigned URLs byte-for-byte unchanged", () => {
    const url = "https://bucket.s3.us-east-1.amazonaws.com/samples/ev_3?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Signature=a%2Bb%2Fc%3D";
    expect(sampleHref({ state: "available", delivery: "direct", url, url_expires_at: null })).toBe(url);
  });
});
