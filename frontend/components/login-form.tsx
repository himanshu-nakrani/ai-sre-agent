"use client";

import { Activity, KeyRound } from "lucide-react";
import { useRouter } from "next/navigation";
import { useState, type FormEvent } from "react";

import { publishSessionChange } from "@/lib/client-session";

interface SessionErrorEnvelope {
  error?: { message?: string };
}

export function LoginForm() {
  const router = useRouter();
  const [apiKey, setApiKey] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  async function onSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError(null);
    setSubmitting(true);
    try {
      const response = await fetch("/api/session", {
        method: "POST",
        headers: { Accept: "application/json", "Content-Type": "application/json" },
        body: JSON.stringify({ apiKey }),
        cache: "no-store",
      });
      const payload = (await response.json().catch(() => null)) as SessionErrorEnvelope | null;
      if (!response.ok) {
        throw new Error(payload?.error?.message ?? "Sign-in failed. Check your API key and try again.");
      }
      publishSessionChange();
      setApiKey("");
      router.replace("/");
      router.refresh();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Sign-in failed. Try again.");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <section className="panel w-full max-w-md p-6 sm:p-8" aria-labelledby="login-heading">
      <div className="mb-6 flex items-center gap-3">
        <span className="flex size-11 items-center justify-center rounded-xl border border-cyan-400/30 bg-cyan-400/10 text-cyan-300">
          <Activity className="size-6" aria-hidden="true" />
        </span>
        <div>
          <p className="text-sm font-bold text-white">Signal</p>
          <p className="text-[10px] font-medium tracking-[0.18em] text-slate-500">AI SRE CONSOLE</p>
        </div>
      </div>
      <h1 id="login-heading" className="text-2xl font-bold tracking-tight text-white">Sign in</h1>
      <p className="mt-2 text-sm leading-relaxed text-slate-400">
        Use your individual incident API key. The console verifies it with <code>/v1/me</code> before creating your session.
      </p>
      <form onSubmit={onSubmit} className="mt-6 space-y-4">
        <div>
          <label htmlFor="api-key" className="label">Individual API key</label>
          <div className="relative">
            <KeyRound className="pointer-events-none absolute left-3 top-2.5 size-4 text-slate-500" aria-hidden="true" />
            <input
              id="api-key"
              type="password"
              className="field pl-9 font-mono"
              value={apiKey}
              onChange={(event) => setApiKey(event.target.value)}
              autoComplete="off"
              autoCapitalize="none"
              spellCheck={false}
              required
              autoFocus
            />
          </div>
        </div>
        {error ? <p role="alert" className="text-sm leading-relaxed text-rose-300">{error}</p> : null}
        <button type="submit" className="btn-primary w-full" disabled={submitting || !apiKey}>
          {submitting ? "Verifying…" : "Sign in"}
        </button>
      </form>
      <p className="mt-5 text-xs leading-relaxed text-slate-500">
        Your key is kept in an encrypted, HTTP-only, same-site session cookie and is never rendered by the console.
      </p>
    </section>
  );
}
