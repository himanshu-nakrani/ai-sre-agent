"use client";

import type { Me } from "@/lib/types";

const SESSION_CHANGE_KEY = "signal:session-change";
const UNVERIFIED_PRINCIPAL_KEY = JSON.stringify(["principal", null]);

export function principalCacheKey(me: Me | null): string {
  if (!me) return UNVERIFIED_PRINCIPAL_KEY;
  return JSON.stringify(["principal", me.tenant, me.actor, me.role, [...me.permissions].sort()]);
}

export function publishSessionChange(): void {
  try {
    window.localStorage.setItem(SESSION_CHANGE_KEY, window.crypto.randomUUID());
  } catch {
    // Polling still isolates principals when storage is unavailable.
  }
}

export function onSessionChange(callback: () => void): () => void {
  function onStorage(event: StorageEvent) {
    if (event.key === SESSION_CHANGE_KEY) callback();
  }

  window.addEventListener("storage", onStorage);
  return () => window.removeEventListener("storage", onStorage);
}
