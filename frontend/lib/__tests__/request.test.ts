import { describe, expect, it, vi } from "vitest";

vi.mock("node:crypto", () => ({ randomUUID: () => "generated-correlation-id" }));

import {
  BodyTooLargeError,
  getCorrelationId,
  getRequestProtocol,
  isSameOriginRequest,
  readBoundedBody,
} from "@/lib/server/request";

const ENDPOINT = "https://console.example/api/backend/v1/me";

function mutation(origin?: string, headers: HeadersInit = {}): Request {
  const all = new Headers(headers);
  if (origin !== undefined) all.set("Origin", origin);
  return new Request(ENDPOINT, { method: "POST", headers: all, body: "{}" });
}

describe("correlation and protocol boundaries", () => {
  it("preserves a valid supplied correlation ID", () => {
    const request = new Request(ENDPOINT, { headers: { "X-Correlation-ID": "page-1234.abc" } });
    expect(getCorrelationId(request)).toBe("page-1234.abc");
  });

  it("generates a deterministic test ID when the supplied ID is invalid", () => {
    const request = new Request(ENDPOINT, { headers: { "X-Correlation-ID": "bad id" } });
    expect(getCorrelationId(request)).toBe("generated-correlation-id");
  });

  it.each([
    { url: "https://console.example/api", forwarded: "http", expected: "https:" },
    { url: "http://console.example/api", forwarded: " HTTPS ,http", expected: "https:" },
    { url: "http://console.example/api", forwarded: "ftp", expected: "http:" },
    { url: "http://console.example/api", forwarded: undefined, expected: "http:" },
  ])("returns $expected for URL $url with forwarded protocol $forwarded", ({ url, forwarded, expected }) => {
    const headers = new Headers();
    if (forwarded !== undefined) headers.set("X-Forwarded-Proto", forwarded);
    expect(getRequestProtocol(new Request(url, { headers }))).toBe(expected);
  });
});

describe("same-origin mutation checks", () => {
  it("does not require an origin header for a safe GET", () => {
    const request = new Request(ENDPOINT, { headers: { "Sec-Fetch-Site": "cross-site" } });
    expect(isSameOriginRequest(request)).toBe(true);
  });

  it("accepts a same-origin mutation with a default HTTPS port", () => {
    expect(isSameOriginRequest(mutation("https://console.example:443"))).toBe(true);
  });

  it("uses the first forwarded protocol and the Host header behind a proxy", () => {
    const request = new Request("http://api.internal/v1/me", {
      method: "POST",
      headers: {
        Host: "console.example",
        "X-Forwarded-Proto": "https,http",
        Origin: "https://console.example",
      },
      body: "{}",
    });
    expect(isSameOriginRequest(request)).toBe(true);
  });

  it.each([
    undefined,
    "",
    "https://evil.example",
    "https://console.example/path",
    "https://console.example/?x=1",
    "https://console.example/#fragment",
    "https://user:pass@console.example",
    "not a URL",
  ])("rejects invalid mutation origin %s", (origin) => {
    expect(isSameOriginRequest(mutation(origin))).toBe(false);
  });

  it("rejects an explicit cross-site fetch even when Origin matches", () => {
    const request = mutation("https://console.example", { "Sec-Fetch-Site": " Cross-Site " });
    expect(isSameOriginRequest(request)).toBe(false);
  });
});

describe("bounded request bodies", () => {
  it("returns undefined for an empty body", async () => {
    const request = new Request(ENDPOINT, { method: "POST" });
    await expect(readBoundedBody(request)).resolves.toBeUndefined();
  });

  it("rejects an unsafe integer Content-Length before reading", async () => {
    const request = new Request(ENDPOINT, {
      method: "POST",
      headers: { "Content-Length": "9007199254740992" },
      body: "x",
    });
    await expect(readBoundedBody(request)).rejects.toBeInstanceOf(BodyTooLargeError);
  });

  it("measures the actual body when Content-Length is malformed", async () => {
    const request = new Request(ENDPOINT, {
      method: "POST",
      headers: { "Content-Length": "not-a-number" },
      body: "abc",
    });
    const body = await readBoundedBody(request);
    expect(Buffer.from(body ?? new ArrayBuffer(0)).toString()).toBe("abc");
  });

  it("does not trust an understated Content-Length", async () => {
    const request = new Request(ENDPOINT, {
      method: "POST",
      headers: { "Content-Length": "1" },
      body: "abc",
    });
    const body = await readBoundedBody(request);
    expect(Buffer.from(body ?? new ArrayBuffer(0)).toString()).toBe("abc");
  });
});
