import { afterEach, describe, expect, it, vi } from "vitest";

import { apiFetch, getIncident, getIncidentQueue, getIncidents, getObservation } from "@/lib/api";
import type { IncidentSummary } from "@/lib/types";

const CORRELATION = "corr-test-123";

function jsonResponse(payload: unknown, status = 200, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });
}

function incident(incidentId: string, overrides: Partial<IncidentSummary> = {}): IncidentSummary {
  return {
    incident_id: incidentId,
    environment: "shop",
    telemetry_adapter: "replay",
    fingerprint: `fingerprint-${incidentId}`,
    service_hint: "checkout",
    affected_route: "POST /checkout",
    severity: "high",
    state: "succeeded",
    onset_at: "2026-01-15T03:00:00Z",
    first_abnormal_at: null,
    first_seen_at: "2026-01-15T03:00:00Z",
    last_seen_at: "2026-01-15T03:02:00Z",
    alert_count: 1,
    suspected_service: null,
    report_state: null,
    ...overrides,
  };
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("API response and network edges", () => {
  it("maps a network failure to a retryable API error with the request correlation ID", async () => {
    vi.stubGlobal("crypto", { randomUUID: () => CORRELATION });
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("offline")));
    await expect(apiFetch("/me")).rejects.toMatchObject({
      status: 0,
      code: "network_error",
      correlationId: CORRELATION,
    });
  });

  it("preserves an abort instead of converting it to a network failure", async () => {
    const abort = Object.assign(new Error("aborted"), { name: "AbortError" });
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(abort));
    await expect(apiFetch("/me")).rejects.toBe(abort);
  });

  it("rejects malformed JSON in a successful response", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("{bad", {
      status: 200,
      headers: { "X-Correlation-ID": "corr-response" },
    })));
    await expect(apiFetch("/me")).rejects.toMatchObject({
      status: 200,
      code: "invalid_response",
      correlationId: "corr-response",
    });
  });

  it("uses stable fallbacks for a malformed error envelope", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("unavailable", {
      status: 503,
      headers: { "X-Correlation-ID": "corr-response" },
    })));
    await expect(apiFetch("/me")).rejects.toMatchObject({
      status: 503,
      code: "http_503",
      message: "The request failed with status 503.",
      correlationId: "corr-response",
    });
  });

  it("does not redirect to login for a non-authentication failure", async () => {
    const replace = vi.fn();
    const response = jsonResponse({ error: { code: "server_error", message: "failed" } }, 500);
    vi.stubGlobal("window", { location: { replace } });
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response));
    await expect(apiFetch("/me")).rejects.toMatchObject({ status: 500 });
    expect(replace).not.toHaveBeenCalled();
  });
});

describe("API query and path encoding", () => {
  it("encodes repeated states, unicode environment names, limit, and offset", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ incidents: [], total: 0 }));
    vi.stubGlobal("fetch", fetchMock);

    await getIncidents({
      states: ["queued", "running"],
      environment: "shop café/west",
      limit: 25,
      offset: 50,
    });

    const url = String(fetchMock.mock.calls[0][0]);
    const params = new URLSearchParams(url.slice(url.indexOf("?") + 1));
    expect(url.startsWith("/api/backend/v1/incidents?")).toBe(true);
    expect(params.getAll("state")).toEqual(["queued", "running"]);
    expect(params.get("environment")).toBe("shop café/west");
    expect(params.get("limit")).toBe("25");
    expect(params.get("offset")).toBe("50");
  });

  it("encodes incident and evidence IDs as individual path segments", async () => {
    const fetchMock = vi.fn().mockImplementation(() => Promise.resolve(jsonResponse({})));
    vi.stubGlobal("fetch", fetchMock);

    await getIncident("inc/ café");
    await getObservation("inc/1", "ev/ü");

    expect(String(fetchMock.mock.calls[0][0])).toBe(
      `/api/backend/v1/incidents/${encodeURIComponent("inc/ café")}`,
    );
    expect(String(fetchMock.mock.calls[1][0])).toBe(
      `/api/backend/v1/incidents/${encodeURIComponent("inc/1")}/observations/${encodeURIComponent("ev/ü")}`,
    );
  });
});

describe("incident queue pagination edges", () => {
  it("marks an early empty page partial and stops requesting", async () => {
    const first = incident("a");
    const fetchMock = vi.fn().mockImplementation((input: unknown) => {
      const url = new URL(String(input), "http://console.test");
      const offset = Number(url.searchParams.get("offset"));
      return Promise.resolve(jsonResponse({ incidents: offset === 0 ? [first] : [], total: 5 }));
    });
    vi.stubGlobal("fetch", fetchMock);

    const result = await getIncidentQueue({ limit: 2 });

    expect(result.incidents.map((item) => item.incident_id)).toEqual(["a"]);
    expect(result.partial).toBe(true);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("treats an offset beyond the total as complete without another request", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ incidents: [], total: 5 }));
    vi.stubGlobal("fetch", fetchMock);

    const result = await getIncidentQueue({ limit: 2, offset: 10 });

    expect(result).toEqual({ incidents: [], total: 5, partial: false });
    expect(fetchMock).toHaveBeenCalledOnce();
    const url = String(fetchMock.mock.calls[0][0]);
    expect(new URLSearchParams(url.slice(url.indexOf("?") + 1)).get("offset")).toBe("10");
  });

  it("deduplicates overlapping pages, sorts the result, and reports missing rows", async () => {
    const critical = incident("a", { severity: "critical", first_seen_at: "2026-01-15T03:00:00Z" });
    const high = incident("b", { severity: "high", first_seen_at: "2026-01-15T03:01:00Z" });
    const medium = incident("c", { severity: "medium", first_seen_at: "2026-01-15T03:02:00Z" });
    const fetchMock = vi.fn().mockImplementation((input: unknown) => {
      const url = new URL(String(input), "http://console.test");
      const offset = Number(url.searchParams.get("offset"));
      const incidents = offset === 0 ? [high, critical] : [critical, medium];
      return Promise.resolve(jsonResponse({ incidents, total: 4 }));
    });
    vi.stubGlobal("fetch", fetchMock);

    const result = await getIncidentQueue({ limit: 2 });

    expect(result.incidents.map((item) => item.incident_id)).toEqual(["a", "b", "c"]);
    expect(result.partial).toBe(true);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});
