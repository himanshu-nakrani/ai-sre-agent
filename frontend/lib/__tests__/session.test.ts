import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("server-only", () => ({}));

import { DELETE, POST } from "@/app/api/session/route";
import { MAX_BODY_BYTES } from "@/lib/server/request";

const ME = {
  tenant: "tenant-from-api",
  actor: "alice-from-api",
  role: "commander",
  permissions: ["review:write"],
};

interface LoginOptions {
  url?: string;
  origin?: string;
  apiKey?: string;
  headers?: HeadersInit;
  method?: string;
}

function sessionRequest(options: LoginOptions = {}): Request {
  const method = options.method ?? "POST";
  const url = options.url ?? "https://console.example/api/session";
  const headers = new Headers(options.headers);
  if (!headers.has("Origin")) headers.set("Origin", options.origin ?? new URL(url).origin);
  if (!headers.has("X-Correlation-ID")) headers.set("X-Correlation-ID", "corr-test-123");
  return new Request(url, {
    method,
    headers,
    body: method === "POST" ? JSON.stringify({
      apiKey: options.apiKey ?? "fake-user-key-a",
      tenant: "fake-asserted-tenant",
      actor: "fake-asserted-actor",
    }) : undefined,
  });
}

beforeEach(() => {
  process.env.API_INTERNAL_URL = "http://api.internal";
  process.env.SESSION_SECRET = "fake-test-secret-with-at-least-32-bytes";
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
  delete process.env.API_INTERNAL_URL;
  delete process.env.SESSION_SECRET;
});

describe("same-origin session endpoint", () => {
  it("verifies the individual key with /v1/me and creates an 8h encrypted HTTPS cookie", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-01-15T03:00:00Z"));
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify(ME), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    }));
    vi.stubGlobal("fetch", fetchMock);

    const response = await POST(sessionRequest());
    const setCookie = response.headers.get("Set-Cookie") ?? "";
    expect(response.status).toBe(200);
    const payload = await response.json();
    expect(payload).toEqual(ME);
    expect(JSON.stringify(payload)).not.toContain("fake-user-key-a");
    expect(setCookie).toContain("Path=/");
    expect(setCookie).toContain("HttpOnly");
    expect(setCookie).toContain("SameSite=Strict");
    expect(setCookie).toContain("Max-Age=28800");
    expect(setCookie).toContain(`Expires=${new Date("2026-01-15T11:00:00Z").toUTCString()}`);
    expect(setCookie).toContain("; Secure");
    expect(setCookie).not.toContain("fake-user-key-a");

    const [url, init] = fetchMock.mock.calls[0] as [URL, RequestInit];
    const headers = new Headers(init.headers);
    expect(String(url)).toBe("http://api.internal/v1/me");
    expect(headers.get("Authorization")).toBe("Bearer fake-user-key-a");
    expect(headers.has("Cookie")).toBe(false);
    expect(headers.has("X-Tenant")).toBe(false);
    expect(headers.has("X-Actor")).toBe(false);
  });

  it("omits Secure only for an HTTP request", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify(ME), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    })));
    const response = await POST(sessionRequest({ url: "http://console.example/api/session" }));
    expect(response.headers.get("Set-Cookie")).not.toContain("; Secure");
  });

  it("does not create a session when FastAPI rejects the key or the secret is too short", async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(null, { status: 401 }));
    vi.stubGlobal("fetch", fetchMock);
    const rejected = await POST(sessionRequest({ apiKey: "fake-rejected-key" }));
    expect(rejected.status).toBe(401);
    expect(rejected.headers.has("Set-Cookie")).toBe(false);
    expect(JSON.stringify(await rejected.json())).not.toContain("fake-rejected-key");

    process.env.SESSION_SECRET = "too-short";
    const unconfigured = await POST(sessionRequest());
    expect(unconfigured.status).toBe(503);
    expect((await unconfigured.json()).error.code).toBe("session_not_configured");
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("applies the same stable CSRF envelope to login and logout", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    const responses = [
      await POST(sessionRequest({ origin: "https://evil.example" })),
      await POST(sessionRequest({ headers: { Origin: "" } })),
      await DELETE(sessionRequest({
        method: "DELETE",
        headers: { "Sec-Fetch-Site": "cross-site" },
      })),
    ];

    for (const response of responses) {
      expect(response.status).toBe(403);
      expect(await response.json()).toEqual({
        error: {
          code: "csrf_rejected",
          message: "Cross-site and invalid-origin mutations are forbidden.",
        },
        correlation_id: "corr-test-123",
      });
    }
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("bounds login bodies before identity verification", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    const response = await POST(sessionRequest({
      headers: { "Content-Length": String(MAX_BODY_BYTES + 1) },
    }));
    expect(response.status).toBe(413);
    expect((await response.json()).error.code).toBe("body_too_large");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("clears the HTTP-only strict cookie on same-origin logout", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    const response = await DELETE(sessionRequest({ method: "DELETE" }));
    const setCookie = response.headers.get("Set-Cookie") ?? "";

    expect(response.status).toBe(204);
    expect(setCookie).toContain("sre_session=;");
    expect(setCookie).toContain("Max-Age=0");
    expect(setCookie).toContain(`Expires=${new Date(0).toUTCString()}`);
    expect(setCookie).toContain("HttpOnly");
    expect(setCookie).toContain("SameSite=Strict");
    expect(setCookie).toContain("; Secure");
    expect(fetchMock).not.toHaveBeenCalled();
  });
});
