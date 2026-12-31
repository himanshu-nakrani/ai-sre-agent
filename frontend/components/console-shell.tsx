"use client";

import { useEffect, type ReactNode } from "react";

import { AppHeader } from "@/components/app-header";
import { ConsoleContext } from "@/components/console-context";
import { getEnvironments, getMe } from "@/lib/api";
import { onSessionChange, principalCacheKey } from "@/lib/client-session";
import { usePolling } from "@/lib/use-polling";

export function ConsoleShell({ children }: Readonly<{ children: ReactNode }>) {
  const me = usePolling("principal", getMe, 60_000);
  const principalKey = principalCacheKey(me.data);
  const environments = usePolling(JSON.stringify(["environments", principalKey]), getEnvironments, 60_000);

  useEffect(() => onSessionChange(() => window.location.reload()), []);

  return (
    <ConsoleContext.Provider
      value={{
        principalKey,
        me: me.data,
        meLoading: me.loading,
        meError: me.error,
        environments: environments.data,
        environmentsLoading: environments.loading,
        environmentsError: environments.error,
      }}
    >
      <a
        href="#main-content"
        className="fixed left-4 top-3 z-50 -translate-y-20 rounded-lg bg-cyan-300 px-4 py-2 text-sm font-semibold text-slate-950 transition focus:translate-y-0"
      >
        Skip to main content
      </a>
      <AppHeader />
      <main id="main-content" className="mx-auto min-h-[calc(100vh-8rem)] max-w-[1600px] px-4 py-6 sm:px-6 sm:py-8 lg:px-8">
        {children}
      </main>
      <footer className="border-t border-slate-800/70 px-4 py-5 text-center text-xs text-slate-500">
        Evidence-first diagnostics · Reviews and handovers are the only mutations · No remediation controls
      </footer>
    </ConsoleContext.Provider>
  );
}
