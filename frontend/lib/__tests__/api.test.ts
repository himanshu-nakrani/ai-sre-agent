import { afterEach, describe, expect, it, vi } from "vitest";

import { apiFetch, createReview, getIncidentQueue, getMe, updateReview } from "@/lib/api";
import type { IncidentSummary, Review, ReviewInput } from "@/lib/types";

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("same-origin API client", () => {
  it("surfaces backend error codes messages and correlation IDs", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          error: { code: "stale_revision", message: "Open the latest report revision." },
          correlation_id: "corr-test-123",
        }),
        { status: 409, headers: { "Content-Type": "application/json" } },
      ),
    );
    vi.stubGlobal("fetch", fetchMock);

    await expect(apiFetch("/incidents/inc-1/reviews")).rejects.toMatchObject({
      status: 409,
      code: "stale_revision",
      message: "Open the latest report revision.",
      correlationId: "corr-test-123",
    });

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    const headers = new Headers(init.headers);
    expect(url).toBe("/api/backend/v1/incidents/inc-1/reviews");
    expect(headers.has("Authorization")).toBe(false);
    expect(headers.get("X-Correlation-ID")).toBeTruthy();
  });

  it("sends the exact review body and idempotency key without a browser credential", async () => {
    const review: Review = {
      review_id: "review-1",
      incident_id: "inc-1",
      report_revision: 3,
      reviewer_id: "commander",
      outcome: "corrected",
      final_service_label: "frontend",
      handover_note: "Check the frontend next.",
      created_at: "2026-01-15T03:00:00Z",
      updated_at: "2026-01-15T03:00:00Z",
    };
    const input: ReviewInput = {
      report_revision: 3,
      outcome: "corrected",
      final_service_label: "frontend",
      handover_note: "Check the frontend next.",
    };
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify(review), {
        status: 201,
        headers: { "Content-Type": "application/json" },
      }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await expect(createReview("inc-1", input, "idem-test-123")).resolves.toEqual(review);
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    const headers = new Headers(init.headers);
    expect(url).toBe("/api/backend/v1/incidents/inc-1/reviews");
    expect(init.method).toBe("POST");
    expect(init.body).toBe(JSON.stringify(input));
    expect(headers.get("Idempotency-Key")).toBe("idem-test-123");
    expect(headers.has("Authorization")).toBe(false);
  });

  it("redirects to the login page on a 401", async () => {
    const replace = vi.fn();
    vi.stubGlobal("window", { location: { replace } });
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(
      JSON.stringify({ error: { code: "invalid_session", message: "Sign in again." } }),
      { status: 401, headers: { "Content-Type": "application/json" } },
    )));

    await expect(apiFetch("/me")).rejects.toMatchObject({ status: 401, code: "invalid_session" });
    expect(replace).toHaveBeenCalledWith("/login");
  });

  it("loads the actual API identity for the actor and role display", async () => {
    const me = { tenant: "tenant-a", actor: "alice", role: "commander", permissions: ["review:write"] };
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify(me), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    }));
    vi.stubGlobal("fetch", fetchMock);

    await expect(getMe()).resolves.toEqual(me);
    expect(fetchMock.mock.calls[0][0]).toBe("/api/backend/v1/me");
  });

  it("loads every remaining page with a custom limit and offset", async () => {
    const incidents: IncidentSummary[] = Array.from({ length: 5 }, (_, index) => ({
      incident_id: `inc-${index}`,
      environment: "recorded-shop",
      telemetry_adapter: "replay",
      fingerprint: `fingerprint-${index}`,
      service_hint: "checkoutservice",
      affected_route: null,
      severity: "high",
      state: "succeeded",
      onset_at: "2026-01-15T03:00:00Z",
      first_abnormal_at: null,
      first_seen_at: `2026-01-15T03:0${index}:00Z`,
      last_seen_at: "2026-01-15T03:10:00Z",
      alert_count: 1,
      suspected_service: null,
      report_state: null,
    }));
    const fetchMock = vi.fn().mockImplementation((input: unknown) => {
      const url = new URL(String(input), "http://console.test");
      const limit = Number(url.searchParams.get("limit"));
      const offset = Number(url.searchParams.get("offset"));
      return Promise.resolve(new Response(JSON.stringify({
        incidents: incidents.slice(offset, offset + limit),
        total: incidents.length,
      }), { status: 200, headers: { "Content-Type": "application/json" } }));
    });
    vi.stubGlobal("fetch", fetchMock);

    const result = await getIncidentQueue({ limit: 2, offset: 1 });

    expect(result.incidents.map((incident) => incident.incident_id)).toEqual([
      "inc-1", "inc-2", "inc-3", "inc-4",
    ]);
    expect(result.total).toBe(5);
    expect(result.partial).toBe(false);
    const offsets = fetchMock.mock.calls.map(([input]) =>
      Number(new URL(String(input), "http://console.test").searchParams.get("offset")),
    );
    expect(offsets).toEqual([1, 3]);
  });

  it("forwards the current attempt's review edit and idempotency key", async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response("{}", {
      status: 200,
      headers: { "Content-Type": "application/json" },
    }));
    vi.stubGlobal("fetch", fetchMock);
    const edit = { outcome: "accepted", final_service_label: null, handover_note: "Checked." } as const;

    await updateReview("inc-1", "review-1", edit, "idem-edit-123");

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    const headers = new Headers(init.headers);
    expect(url).toBe("/api/backend/v1/incidents/inc-1/reviews/review-1");
    expect(init.method).toBe("PUT");
    expect(init.body).toBe(JSON.stringify(edit));
    expect(headers.get("Idempotency-Key")).toBe("idem-edit-123");
  });
});
