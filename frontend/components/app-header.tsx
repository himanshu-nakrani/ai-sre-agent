"use client";

import { Activity, FlaskConical, LayoutList, LogOut, ShieldCheck } from "lucide-react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { useState } from "react";

import { useConsole } from "@/components/console-context";
import { cn } from "@/components/ui";
import { publishSessionChange } from "@/lib/client-session";

const NAV_ITEMS = [
  { href: "/", label: "Incident queue", icon: LayoutList },
  { href: "/replay", label: "Replay comparison", icon: FlaskConical },
];

export function AppHeader() {
  const pathname = usePathname();
  const { me, meLoading, meError } = useConsole();
  const [loggingOut, setLoggingOut] = useState(false);
  const [logoutError, setLogoutError] = useState(false);

  async function logout() {
    setLoggingOut(true);
    setLogoutError(false);
    try {
      const response = await fetch("/api/session", {
        method: "DELETE",
        headers: { Accept: "application/json" },
        cache: "no-store",
      });
      if (!response.ok) {
        setLogoutError(true);
        return;
      }
      publishSessionChange();
      window.location.replace("/login");
    } catch {
      setLogoutError(true);
    } finally {
      setLoggingOut(false);
    }
  }

  return (
    <header className="sticky top-0 z-40 border-b border-slate-800/90 bg-[#070b14]/90 backdrop-blur-xl">
      <div className="mx-auto flex min-h-16 max-w-[1600px] items-center gap-2 px-4 py-3 sm:gap-4 sm:px-6 lg:px-8">
        <Link
          href="/"
          className="flex shrink-0 items-center gap-2.5 rounded-lg focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-400"
          aria-label="Signal incident console home"
        >
          <span className="flex size-9 items-center justify-center rounded-xl border border-cyan-400/30 bg-cyan-400/10 text-cyan-300">
            <Activity className="size-5" aria-hidden="true" />
          </span>
          <span className="hidden sm:block">
            <span className="block text-sm font-bold tracking-tight text-white">Signal</span>
            <span className="block text-[10px] font-medium tracking-[0.18em] text-slate-500">AI SRE CONSOLE</span>
          </span>
        </Link>

        <nav aria-label="Primary" className="ml-2 flex items-center gap-1 sm:ml-6">
          {NAV_ITEMS.map((item) => {
            const active = item.href === "/" ? pathname === "/" : pathname.startsWith(item.href);
            const Icon = item.icon;
            return (
              <Link
                key={item.href}
                href={item.href}
                aria-current={active ? "page" : undefined}
                className={cn(
                  "flex items-center gap-2 rounded-xl px-3 py-2 text-xs font-medium transition focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-400 sm:text-sm",
                  active
                    ? "bg-slate-800 text-cyan-300"
                    : "text-slate-400 hover:bg-slate-800/60 hover:text-slate-100",
                )}
              >
                <Icon className="size-4" aria-hidden="true" />
                <span className="hidden md:inline">{item.label}</span>
                <span className="md:hidden">{item.href === "/" ? "Queue" : "Replay"}</span>
              </Link>
            );
          })}
        </nav>

        <div className="ml-auto flex min-w-0 items-center gap-3">
          <span className="hidden items-center gap-1.5 rounded-full border border-slate-800 bg-slate-900/70 px-3 py-1 text-[11px] font-medium text-slate-400 xl:inline-flex">
            <ShieldCheck className="size-3.5 text-emerald-400" aria-hidden="true" />
            Read-only diagnostics
          </span>
          {logoutError ? <span role="alert" className="text-[10px] text-rose-300">Sign-out failed</span> : null}
          <div className="hidden min-w-0 text-right lg:block" aria-live="polite">
            {meLoading && !me ? (
              <span className="text-xs text-slate-500">Connecting…</span>
            ) : meError && !me ? (
              <span className="text-xs text-rose-300" title={meError.correlationId}>
                API unavailable
              </span>
            ) : me ? (
              <>
                <span className="block max-w-40 truncate text-xs font-medium text-slate-200 sm:max-w-56">
                  {me.actor}
                </span>
                <span className="block truncate text-[10px] tracking-wide text-slate-500">
                  {me.tenant} · {me.role}
                </span>
              </>
            ) : null}
          </div>
          {me ? (
            <button
              type="button"
              className="btn-ghost shrink-0"
              onClick={() => void logout()}
              disabled={loggingOut}
              aria-label="Sign out"
            >
              <LogOut className="size-4" aria-hidden="true" />
              <span className="hidden lg:inline">{loggingOut ? "Signing out…" : "Sign out"}</span>
            </button>
          ) : null}
        </div>
      </div>
    </header>
  );
}
