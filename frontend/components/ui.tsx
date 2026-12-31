"use client";

import {
  AlertCircle,
  Inbox,
  Link2,
  LoaderCircle,
  type LucideIcon,
} from "lucide-react";
import type { ReactNode } from "react";

import type { ApiError } from "@/lib/api";
import { formatTimestamp, titleCase } from "@/lib/format";
import type {
  IncidentState,
  ObservationVerdict,
  ReportState,
  Severity,
} from "@/lib/types";

export function cn(...values: Array<string | false | null | undefined>): string {
  return values.filter(Boolean).join(" ");
}

type BadgeTone = "slate" | "cyan" | "emerald" | "amber" | "rose" | "orange" | "violet";

const BADGE_TONES: Record<BadgeTone, string> = {
  slate: "border-slate-700 bg-slate-800/70 text-slate-300",
  cyan: "border-cyan-500/30 bg-cyan-500/10 text-cyan-300",
  emerald: "border-emerald-500/30 bg-emerald-500/10 text-emerald-300",
  amber: "border-amber-500/30 bg-amber-500/10 text-amber-300",
  rose: "border-rose-500/30 bg-rose-500/10 text-rose-300",
  orange: "border-orange-500/30 bg-orange-500/10 text-orange-300",
  violet: "border-violet-500/30 bg-violet-500/10 text-violet-300",
};

export function Badge({
  tone = "slate",
  children,
  className,
}: Readonly<{ tone?: BadgeTone; children: ReactNode; className?: string }>) {
  return (
    <span
      className={cn(
        "inline-flex items-center gap-1 rounded-full border px-2.5 py-0.5 text-[11px] font-semibold leading-5 tracking-wide",
        BADGE_TONES[tone],
        className,
      )}
    >
      {children}
    </span>
  );
}

const SEVERITY_TONES: Record<Severity, BadgeTone> = {
  critical: "rose",
  high: "orange",
  medium: "amber",
  low: "cyan",
};

export function SeverityBadge({ severity }: Readonly<{ severity: Severity }>) {
  return <Badge tone={SEVERITY_TONES[severity]}>{titleCase(severity)}</Badge>;
}

const STATE_TONES: Record<IncidentState, BadgeTone> = {
  queued: "slate",
  running: "cyan",
  waiting: "amber",
  succeeded: "emerald",
  failed: "rose",
  cancelled: "slate",
};

export function StateBadge({ state }: Readonly<{ state: IncidentState }>) {
  const active = state === "queued" || state === "running" || state === "waiting";
  return (
    <Badge tone={STATE_TONES[state]}>
      {active ? <span className="size-1.5 animate-pulse rounded-full bg-current" aria-hidden="true" /> : null}
      {titleCase(state)}
    </Badge>
  );
}

export function ReportStateBadge({ state }: Readonly<{ state: ReportState | null }>) {
  if (!state) return <Badge>No report</Badge>;
  const tone: BadgeTone =
    state === "complete" ? "emerald" : state === "partial" ? "amber" : "violet";
  return <Badge tone={tone}>{titleCase(state)}</Badge>;
}

export function VerdictBadge({ verdict }: Readonly<{ verdict: ObservationVerdict }>) {
  const tones: Record<ObservationVerdict, BadgeTone> = {
    deviating: "rose",
    healthy: "emerald",
    insufficient: "amber",
    context: "slate",
  };
  return <Badge tone={tones[verdict]}>{titleCase(verdict)}</Badge>;
}

export function SectionHeading({
  title,
  description,
  action,
}: Readonly<{ title: string; description?: string; action?: ReactNode }>) {
  return (
    <div className="mb-4 flex flex-wrap items-start justify-between gap-3">
      <div>
        <h2 className="text-base font-semibold tracking-tight text-slate-100">{title}</h2>
        {description ? <p className="mt-1 max-w-3xl text-xs leading-relaxed text-slate-400">{description}</p> : null}
      </div>
      {action}
    </div>
  );
}

export function LoadingBlock({ label = "Loading incident data…" }: Readonly<{ label?: string }>) {
  return (
    <div className="panel p-6" role="status" aria-live="polite">
      <span className="sr-only">{label}</span>
      <div className="flex items-center gap-3 text-sm text-slate-400" aria-hidden="true">
        <LoaderCircle className="size-4 animate-spin text-cyan-300" />
        {label}
      </div>
      <div className="mt-5 space-y-3" aria-hidden="true">
        <div className="h-3 w-2/5 animate-pulse rounded bg-slate-800" />
        <div className="h-3 w-4/5 animate-pulse rounded bg-slate-800/80" />
        <div className="h-20 animate-pulse rounded-xl bg-slate-800/50" />
      </div>
    </div>
  );
}

export function ErrorBanner({
  error,
  title = "Couldn’t load data",
  compact = false,
}: Readonly<{ error: ApiError; title?: string; compact?: boolean }>) {
  return (
    <div
      role="alert"
      className={cn(
        "rounded-xl border border-rose-500/30 bg-rose-500/10 text-rose-100",
        compact ? "p-3" : "panel border-rose-500/30 p-5",
      )}
    >
      <div className="flex items-start gap-3">
        <AlertCircle className="mt-0.5 size-5 shrink-0 text-rose-300" aria-hidden="true" />
        <div className="min-w-0 text-sm">
          <p className="font-semibold">{title}</p>
          <p className="mt-1 leading-relaxed text-rose-100/80">{error.message}</p>
          <p className="mt-2 font-mono text-[11px] text-rose-200/70">
            {error.code}
            {error.correlationId && error.correlationId !== "unavailable"
              ? ` · correlation ${error.correlationId}`
              : ""}
          </p>
          {error.details.length > 0 ? (
            <ul className="mt-2 list-inside list-disc text-xs text-rose-100/80">
              {error.details.map((detail) => (
                <li key={`${detail.field}-${detail.problem}`}>
                  <span className="font-mono">{detail.field}</span>: {detail.problem}
                </li>
              ))}
            </ul>
          ) : null}
        </div>
      </div>
    </div>
  );
}

export function EmptyState({
  icon: Icon = Inbox,
  title,
  description,
  action,
}: Readonly<{
  icon?: LucideIcon;
  title: string;
  description: string;
  action?: ReactNode;
}>) {
  return (
    <div className="flex flex-col items-center px-6 py-12 text-center">
      <span className="mb-4 flex size-12 items-center justify-center rounded-2xl border border-slate-800 bg-slate-900 text-slate-500">
        <Icon className="size-6" aria-hidden="true" />
      </span>
      <h3 className="text-sm font-semibold text-slate-200">{title}</h3>
      <p className="mt-2 max-w-md text-sm leading-relaxed text-slate-500">{description}</p>
      {action ? <div className="mt-5">{action}</div> : null}
    </div>
  );
}

export function PollingIndicator({
  updatedAt,
  intervalSeconds = 5,
}: Readonly<{ updatedAt: number | null; intervalSeconds?: number }>) {
  return (
    <span className="inline-flex items-center gap-2 text-[11px] text-slate-500" aria-live="polite">
      <span className="relative flex size-2" aria-hidden="true">
        <span className="absolute inline-flex size-full animate-ping rounded-full bg-emerald-400 opacity-40" />
        <span className="relative inline-flex size-2 rounded-full bg-emerald-400" />
      </span>
      Auto-polling every {intervalSeconds}s
      {updatedAt ? <span>· Updated {formatTimestamp(new Date(updatedAt).toISOString())}</span> : null}
    </span>
  );
}

export function PartialDataBanner({ children }: Readonly<{ children: ReactNode }>) {
  return (
    <div role="status" className="rounded-xl border border-amber-500/30 bg-amber-500/10 p-3 text-xs leading-relaxed text-amber-100">
      <span className="font-semibold">Partial data: </span>
      {children}
    </div>
  );
}

export function JsonDetails({
  value,
  label = "View structured data",
}: Readonly<{ value: unknown; label?: string }>) {
  return (
    <details className="group mt-3">
      <summary className="cursor-pointer rounded-lg text-xs font-medium text-slate-400 outline-none transition hover:text-cyan-300 focus-visible:ring-2 focus-visible:ring-cyan-400">
        {label}
      </summary>
      <pre className="code-block mt-2 whitespace-pre-wrap break-words">{JSON.stringify(value, null, 2)}</pre>
    </details>
  );
}

export function MetaItem({ label, value }: Readonly<{ label: string; value: ReactNode }>) {
  return (
    <div className="min-w-0">
      <dt className="text-[10px] font-semibold uppercase tracking-[0.14em] text-slate-500">{label}</dt>
      <dd className="mt-1 break-words text-sm text-slate-200">{value}</dd>
    </div>
  );
}

export function EvidenceButton({
  evidenceId,
  summary,
  counter = false,
  onSelect,
}: Readonly<{
  evidenceId: string;
  summary?: string;
  counter?: boolean;
  onSelect: (evidenceId: string) => void;
}>) {
  return (
    <button
      type="button"
      onClick={() => onSelect(evidenceId)}
      className={cn(
        "group flex w-full items-start gap-2 rounded-xl border p-3 text-left transition focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-400",
        counter
          ? "border-amber-500/20 bg-amber-500/5 hover:border-amber-400/50"
          : "border-slate-800 bg-slate-950/50 hover:border-cyan-500/50",
      )}
      aria-label={`Open observation ${evidenceId}`}
    >
      <Link2
        className={cn("mt-0.5 size-4 shrink-0", counter ? "text-amber-300" : "text-cyan-300")}
        aria-hidden="true"
      />
      <span className="min-w-0">
        <span className={cn("block font-mono text-xs font-semibold", counter ? "text-amber-200" : "text-cyan-200")}>
          {evidenceId}
        </span>
        {summary ? <span className="mt-1 block text-xs leading-relaxed text-slate-400">{summary}</span> : null}
      </span>
    </button>
  );
}
