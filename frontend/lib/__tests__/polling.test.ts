import { describe, expect, it } from "vitest";

import { ApiError } from "@/lib/api";
import { principalCacheKey } from "@/lib/client-session";
import type { Me } from "@/lib/types";
import { shouldDiscardCachedData } from "@/lib/use-polling";

const PRINCIPAL: Me = {
  tenant: "tenant-a",
  actor: "alice",
  role: "commander",
  permissions: ["incident:read", "review:write"],
};

function apiError(status: number): ApiError {
  return new ApiError(status, "test_error", "Test error", "correlation-test");
}

describe("principal cache keys", () => {
  it("distinguishes tenant, actor, role, and permissions without delimiter collisions", () => {
    const keys = [
      principalCacheKey(PRINCIPAL),
      principalCacheKey({ ...PRINCIPAL, tenant: "tenant-b" }),
      principalCacheKey({ ...PRINCIPAL, actor: "bob" }),
      principalCacheKey({ ...PRINCIPAL, role: "viewer" }),
      principalCacheKey({ ...PRINCIPAL, permissions: ["incident:read"] }),
      principalCacheKey({ ...PRINCIPAL, tenant: "tenant", actor: "a:alice" }),
      principalCacheKey({ ...PRINCIPAL, tenant: "tenant:a", actor: "alice" }),
    ];

    expect(new Set(keys).size).toBe(keys.length);
  });

  it("uses a stable unverified key and treats permissions as a set", () => {
    expect(principalCacheKey(null)).toBe(principalCacheKey(null));
    expect(principalCacheKey(null)).not.toBe(principalCacheKey(PRINCIPAL));
    expect(principalCacheKey({ ...PRINCIPAL, permissions: [...PRINCIPAL.permissions].reverse() }))
      .toBe(principalCacheKey(PRINCIPAL));
  });
});

describe("cached data disposal", () => {
  it.each([401, 403, 404])("discards retained data for status %i", (status) => {
    expect(shouldDiscardCachedData(apiError(status))).toBe(true);
  });

  it.each([400, 409, 500, 503])("preserves last-good data for transient or other status %i", (status) => {
    expect(shouldDiscardCachedData(apiError(status))).toBe(false);
  });
});
