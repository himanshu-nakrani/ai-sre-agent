import { afterEach, describe, expect, it, vi } from "vitest";

import { apiFetch, createReview, getMe, updateReview } from "@/lib/api";
import type { Review, ReviewInput } from "@/lib/types";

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

  it("reuses the fingerprinted PUT key for identical retries and changes it with the review or body", async () => {
    const fetchMock = vi.fn().mockImplementation(() => Promise.resolve(new Response("{}", {
      status: 200,
      headers: { "Content-Type": "application/json" },
    })));
    vi.stubGlobal("fetch", fetchMock);
    const edit = { outcome: "accepted", final_service_label: null, handover_note: "Checked." } as const;

    await updateReview("inc-1", "review-1", edit);
    await updateReview("inc-1", "review-1", { ...edit });
    await updateReview("inc-1", "review-1", { ...edit, handover_note: "Changed." });
    await updateReview("inc-1", "review-2", edit);

    const keys = fetchMock.mock.calls.map((call) => {
      const init = call[1] as RequestInit;
      expect(init.method).toBe("PUT");
      return new Headers(init.headers).get("Idempotency-Key");
    });
    expect(keys[0]).toMatch(/^[a-f0-9]{64}$/);
    expect(keys[1]).toBe(keys[0]);
    expect(keys[2]).not.toBe(keys[0]);
    expect(keys[3]).not.toBe(keys[0]);
  });
});
