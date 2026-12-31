import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("server-only", () => ({}));

import {
  createSessionToken,
  decryptSessionToken,
  getRequestApiKey,
  getSessionKey,
  SESSION_COOKIE,
  SESSION_TTL_SECONDS,
} from "@/lib/server/session";

const KEY = Buffer.alloc(32, 7);
const OTHER_KEY = Buffer.alloc(32, 8);
const NOW = Date.parse("2026-01-15T03:00:00Z");

type TokenPart = "version" | "iv" | "tag" | "ciphertext";

function tamper(token: string, part: TokenPart): string {
  const bytes = Buffer.from(token, "base64url");
  let index = 0;
  if (part === "iv") index = 1;
  if (part === "tag") index = 13;
  if (part === "ciphertext") index = bytes.length - 1;
  bytes[index] ^= 1;
  return bytes.toString("base64url");
}

afterEach(() => {
  delete process.env.SESSION_SECRET;
});

describe("session token boundaries", () => {
  it("round-trips a unicode API key without changing it", () => {
    const apiKey = "sre_prefix_clé-🚀";
    const token = createSessionToken(apiKey, KEY, NOW);
    expect(decryptSessionToken(token, KEY, NOW)).toBe(apiKey);
  });

  it("accepts one millisecond before expiry and rejects the exact expiry instant", () => {
    const token = createSessionToken("fake-user-key", KEY, NOW);
    const expiresAt = NOW + SESSION_TTL_SECONDS * 1000;
    expect(decryptSessionToken(token, KEY, expiresAt - 1)).toBe("fake-user-key");
    expect(decryptSessionToken(token, KEY, expiresAt)).toBeNull();
  });

  it("rejects a token decrypted with the wrong key", () => {
    const token = createSessionToken("fake-user-key", KEY, NOW);
    expect(decryptSessionToken(token, OTHER_KEY, NOW)).toBeNull();
  });

  it.each(["version", "iv", "tag", "ciphertext"] as const)("rejects %s tampering", (part) => {
    const token = createSessionToken("fake-user-key", KEY, NOW);
    expect(decryptSessionToken(tamper(token, part), KEY, NOW)).toBeNull();
  });

  it.each(["", "abc=", "!!!!", "A", "____"])("rejects malformed token %s without throwing", (token) => {
    expect(decryptSessionToken(token, KEY, NOW)).toBeNull();
  });

  it("finds the session cookie among unrelated and malformed cookie parts", () => {
    const token = createSessionToken("fake-user-key", KEY, NOW);
    const request = new Request("https://console.example", {
      headers: { Cookie: `other=abc; malformed; ${SESSION_COOKIE}=${token}` },
    });
    expect(getRequestApiKey(request, KEY, NOW)).toBe("fake-user-key");
  });
});

describe("session secret boundaries", () => {
  it.each([
    { secret: "a".repeat(31), valid: false },
    { secret: "a".repeat(32), valid: true },
    { secret: "é".repeat(15), valid: false },
    { secret: "é".repeat(16), valid: true },
    { secret: "🚀".repeat(8), valid: true },
  ])("checks UTF-8 byte length for secret $secret", ({ secret, valid }) => {
    process.env.SESSION_SECRET = secret;
    const key = getSessionKey();
    if (valid) expect(key).toHaveLength(32);
    else expect(key).toBeNull();
  });
});
