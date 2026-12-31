import { afterEach, describe, expect, it, vi } from "vitest";

import { onSessionChange, principalCacheKey, publishSessionChange } from "@/lib/client-session";
import type { Me } from "@/lib/types";

type Listener = (event: StorageEvent) => void;

function fakeBrowser() {
  const listeners = new Set<Listener>();
  const setItem = vi.fn();
  const randomUUID = vi.fn(() => "fixed-session-uuid");
  vi.stubGlobal("window", {
    localStorage: { setItem },
    crypto: { randomUUID },
    addEventListener: vi.fn((type: string, listener: Listener) => {
      if (type === "storage") listeners.add(listener);
    }),
    removeEventListener: vi.fn((type: string, listener: Listener) => {
      if (type === "storage") listeners.delete(listener);
    }),
  });
  return { listeners, setItem, randomUUID };
}

function emit(listeners: Set<Listener>, key: string | null): void {
  for (const listener of listeners) listener({ key } as StorageEvent);
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("session change publication", () => {
  it("writes a fresh value to the namespaced local-storage key", () => {
    const { setItem, randomUUID } = fakeBrowser();
    publishSessionChange();
    expect(randomUUID).toHaveBeenCalledOnce();
    expect(setItem).toHaveBeenCalledWith("signal:session-change", "fixed-session-uuid");
  });

  it("does not throw when local storage is unavailable", () => {
    const { setItem } = fakeBrowser();
    setItem.mockImplementation(() => {
      throw new Error("storage denied");
    });
    expect(publishSessionChange).not.toThrow();
  });

  it("does not throw when a fresh UUID cannot be generated", () => {
    const { randomUUID } = fakeBrowser();
    randomUUID.mockImplementation(() => {
      throw new Error("crypto unavailable");
    });
    expect(publishSessionChange).not.toThrow();
  });
});

describe("session change subscriptions", () => {
  it("calls back only for the session key, not other keys or storage clearing", () => {
    const { listeners } = fakeBrowser();
    const callback = vi.fn();
    onSessionChange(callback);

    emit(listeners, "another-key");
    emit(listeners, null);
    emit(listeners, "signal:session-change");

    expect(callback).toHaveBeenCalledOnce();
  });

  it("removes the listener when unsubscribed", () => {
    const { listeners } = fakeBrowser();
    const callback = vi.fn();
    const unsubscribe = onSessionChange(callback);
    expect(listeners.size).toBe(1);

    unsubscribe();
    emit(listeners, "signal:session-change");

    expect(listeners.size).toBe(0);
    expect(callback).not.toHaveBeenCalled();
  });

  it("keeps independent subscriptions independent", () => {
    const { listeners } = fakeBrowser();
    const first = vi.fn();
    const second = vi.fn();
    const unsubscribeFirst = onSessionChange(first);
    onSessionChange(second);

    unsubscribeFirst();
    emit(listeners, "signal:session-change");

    expect(first).not.toHaveBeenCalled();
    expect(second).toHaveBeenCalledOnce();
  });
});

describe("principal cache key unicode boundaries", () => {
  const principal: Me = {
    tenant: "tenant",
    actor: "alice",
    role: "viewer",
    permissions: ["incident:read"],
  };

  it("keeps distinct unicode identities distinct and identical identities stable", () => {
    const unicode = { ...principal, actor: "álice" };
    expect(principalCacheKey(unicode)).not.toBe(principalCacheKey(principal));
    expect(principalCacheKey(unicode)).toBe(principalCacheKey({ ...unicode }));
  });
});
