import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("server-only", () => ({}));

import { proxyBackend } from "@/lib/server/proxy";
import { MAX_BODY_BYTES } from "@/lib/server/request";
import {
  createSessionToken,
  getSessionKey,
  SESSION_COOKIE,
} from "@/lib/server/session";

interface RequestOptions {
  method?: string;
  body?: BodyInit | null;
  headers?: HeadersInit;
  apiKey?: string | null;
}

function cookie(apiKey: string): string {
  const key = getSessionKey();
  if (!key) throw new Error("Fake test session key is not configured.");
  return `${SESSION_COOKIE}=${createSessionToken(apiKey, key)}`;
}

function request(options: RequestOptions = {}): Request {
  const method = options.method ?? "GET";
  const headers = new Headers(options.headers);
  const apiKey = options.apiKey === undefined ? "fake-user-key-a" : options.apiKey;
  if (apiKey !== null && !headers.has("Cookie")) headers.set("Cookie", cookie(apiKey));
  if (["POST", "PUT", "PATCH", "DELETE"].includes(method) && !headers.has("Origin")) {
    headers.set("Origin", "https://console.example");
  }
  if (!headers.has("X-Correlation-ID")) headers.set("X-Correlation-ID", "corr-test-123");
  const init = {
    method,
    headers,
    body: options.body,
    duplex: "half",
  } as RequestInit & { duplex: "half" };
  return new Request("https://console.example/api/backend/v1/me?full=true", init);
}

function stream(chunks: Uint8Array[]): ReadableStream<Uint8Array> {
  return new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(chunk);
      controller.close();
    },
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

describe("per-user backend proxy", () => {
  it("decrypts each session and forwards only that user's key", async () => {
    const fetchMock = vi.fn().mockImplementation(() => Promise.resolve(new Response("{}", {
      status: 200,
      headers: { "Content-Type": "application/json" },
    })));
    vi.stubGlobal("fetch", fetchMock);

    const first = await proxyBackend(request({
      apiKey: "fake-user-key-a",
      headers: {
        Authorization: "Bearer fake-asserted-key",
        "X-Tenant": "fake-asserted-tenant",
        "X-Actor": "fake-asserted-actor",
      },
    }), ["v1", "me"]);
    await first.text();
    const second = await proxyBackend(request({ apiKey: "fake-user-key-b" }), ["v1", "me"]);
    await second.text();

    const firstInit = fetchMock.mock.calls[0][1] as RequestInit;
    const secondInit = fetchMock.mock.calls[1][1] as RequestInit;
    const firstHeaders = new Headers(firstInit.headers);
    const secondHeaders = new Headers(secondInit.headers);
    expect(String(fetchMock.mock.calls[0][0])).toBe("http://api.internal/v1/me?full=true");
    expect(firstHeaders.get("Authorization")).toBe("Bearer fake-user-key-a");
    expect(secondHeaders.get("Authorization")).toBe("Bearer fake-user-key-b");
    expect(firstHeaders.has("X-Tenant")).toBe(false);
    expect(firstHeaders.has("X-Actor")).toBe(false);
    expect(firstHeaders.has("Cookie")).toBe(false);
  });

  it("returns 401 for missing, malformed, and tampered sessions without upstream I/O", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    const validCookie = cookie("fake-user-key-a");
    const tampered = `${validCookie.slice(0, -1)}${validCookie.endsWith("A") ? "B" : "A"}`;

    const missing = await proxyBackend(request({ apiKey: null }), ["v1", "me"]);
    const malformed = await proxyBackend(request({
      apiKey: null,
      headers: { Cookie: `${SESSION_COOKIE}=not-a-valid-token` },
    }), ["v1", "me"]);
    const changed = await proxyBackend(request({
      apiKey: null,
      headers: { Cookie: tampered },
    }), ["v1", "me"]);

    for (const response of [missing, malformed, changed]) {
      expect(response.status).toBe(401);
      expect(await response.json()).toEqual({
        error: { code: "invalid_session", message: "Your session is missing or invalid. Sign in again." },
        correlation_id: "corr-test-123",
      });
    }
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("rejects cross-site, missing-origin, and invalid-origin mutations before upstream I/O", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    const responses = [
      await proxyBackend(request({
        method: "POST",
        body: "{}",
        headers: { Origin: "https://evil.example", "Sec-Fetch-Site": "cross-site" },
      }), ["v1", "reviews"]),
      await proxyBackend(request({
        method: "POST",
        body: "{}",
        headers: { Origin: "" },
      }), ["v1", "reviews"]),
      await proxyBackend(request({
        method: "POST",
        body: "{}",
        headers: { Origin: "https://evil.example" },
      }), ["v1", "reviews"]),
      await proxyBackend(request({
        method: "POST",
        body: "{}",
        headers: { "Sec-Fetch-Site": "cross-site" },
      }), ["v1", "reviews"]),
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

  it("prechecks Content-Length and returns body_too_large before upstream I/O", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    const response = await proxyBackend(request({
      method: "POST",
      body: "x",
      headers: { "Content-Length": String(MAX_BODY_BYTES + 1) },
    }), ["v1", "reviews"]);

    expect(response.status).toBe(413);
    expect(await response.json()).toEqual({
      error: { code: "body_too_large", message: "Request bodies are limited to 64 KiB." },
      correlation_id: "corr-test-123",
    });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("detects an over-limit streaming body even without Content-Length", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    const response = await proxyBackend(request({
      method: "PUT",
      body: stream([
        new Uint8Array(MAX_BODY_BYTES / 2).fill(1),
        new Uint8Array(MAX_BODY_BYTES / 2).fill(2),
        new Uint8Array([3]),
      ]),
    }), ["v1", "reviews", "review-1"]);

    expect(response.status).toBe(413);
    expect((await response.json()).error.code).toBe("body_too_large");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("preserves a valid 64 KiB streamed body exactly across chunks", async () => {
    const bytes = new Uint8Array(MAX_BODY_BYTES);
    for (let index = 0; index < bytes.length; index += 1) bytes[index] = index % 256;
    const fetchMock = vi.fn().mockResolvedValue(new Response(null, { status: 204 }));
    vi.stubGlobal("fetch", fetchMock);

    const response = await proxyBackend(request({
      method: "PATCH",
      body: stream([bytes.slice(0, 137), bytes.slice(137, 4096), bytes.slice(4096)]),
      headers: { "Content-Type": "application/octet-stream" },
    }), ["v1", "reviews", "review-1"]);

    expect(response.status).toBe(204);
    const init = fetchMock.mock.calls[0][1] as RequestInit;
    expect(new Uint8Array(init.body as ArrayBuffer)).toEqual(bytes);
    expect(new Headers(init.headers).get("Content-Type")).toBe("application/octet-stream");
  });

  it("rejects an expired session even when its cookie has not been cleared", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-01-15T03:00:00Z"));
    const expiredCookie = cookie("fake-user-key-a");
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    vi.setSystemTime(new Date("2026-01-15T11:00:01Z"));

    const response = await proxyBackend(request({
      apiKey: null,
      headers: { Cookie: expiredCookie },
    }), ["v1", "me"]);
    expect(response.status).toBe(401);
    expect(fetchMock).not.toHaveBeenCalled();
  });
});
