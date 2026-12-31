"use client";

import {
  GitCommitHorizontal,
  RadioTower,
  ScrollText,
  Wrench,
} from "lucide-react";

import {
  Badge,
  EmptyState,
  ErrorBanner,
  EvidenceButton,
  JsonDetails,
  SectionHeading,
  VerdictBadge,
} from "@/components/ui";
import type { ApiError } from "@/lib/api";
import { formatDuration, formatTimestamp, titleCase } from "@/lib/format";
import type {
  ChangeOut,
  EventOut,
  ObservationOut,
  ToolCallOut,
} from "@/lib/types";

export function RecentChangesPanel({
  changes,
  onSelectEvidence,
}: Readonly<{
  changes: ChangeOut[];
  onSelectEvidence: (evidenceId: string) => void;
}>) {
  return (
    <section className="panel p-5" aria-labelledby="changes-heading">
      <SectionHeading
        title="Recent changes"
        description="Deploys and configuration changes are context only; they become causal claims only through linked observations."
        action={<GitCommitHorizontal className="size-5 text-slate-500" aria-hidden="true" />}
      />
      <span id="changes-heading" className="sr-only">Recent changes</span>
      {changes.length === 0 ? (
        <EmptyState
          icon={GitCommitHorizontal}
          title="No recent changes observed"
          description="No deploy or configuration observation is stored for this report window."
        />
      ) : (
        <ol className="grid gap-3 lg:grid-cols-2">
          {changes.map((change) => (
            <li key={change.evidence_id} className="rounded-2xl border border-slate-800 bg-slate-950/40 p-4">
              <div className="mb-3 flex flex-wrap items-center gap-2">
                <Badge tone="violet">{titleCase(change.kind)}</Badge>
                <span className="text-xs font-medium text-slate-300">{change.service ?? "Unknown service"}</span>
                <time className="ml-auto text-[11px] text-slate-500" dateTime={change.at}>{formatTimestamp(change.at)}</time>
              </div>
              <p className="mb-3 text-sm leading-relaxed text-slate-400">{change.summary}</p>
              <EvidenceButton evidenceId={change.evidence_id} onSelect={onSelectEvidence} />
            </li>
          ))}
        </ol>
      )}
    </section>
  );
}

export function ObservationsPanel({
  observations,
  selectedEvidenceId,
  onSelectEvidence,
}: Readonly<{
  observations: ObservationOut[];
  selectedEvidenceId: string | null;
  onSelectEvidence: (evidenceId: string) => void;
}>) {
  return (
    <section id="observations-panel" className="panel scroll-mt-24 p-5" aria-labelledby="observations-heading">
      <SectionHeading
        title="Observations"
        description="Stored summaries remain readable even when their raw samples expire. Select an ID for full detail."
        action={<ScrollText className="size-5 text-slate-500" aria-hidden="true" />}
      />
      <span id="observations-heading" className="sr-only">Stored observations</span>
      {observations.length === 0 ? (
        <EmptyState
          icon={ScrollText}
          title="No observations yet"
          description="Evidence will appear here automatically as read-only collectors checkpoint their results."
        />
      ) : (
        <ul className="space-y-3">
          {observations.map((observation) => (
            <li key={observation.evidence_id}>
              <button
                type="button"
                onClick={() => onSelectEvidence(observation.evidence_id)}
                aria-pressed={selectedEvidenceId === observation.evidence_id}
                className={`w-full rounded-2xl border p-4 text-left transition focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-400 ${
                  selectedEvidenceId === observation.evidence_id
                    ? "border-cyan-500/60 bg-cyan-500/5"
                    : "border-slate-800 bg-slate-950/40 hover:border-slate-600"
                }`}
              >
                <div className="flex flex-wrap items-center gap-2">
                  <span className="font-mono text-xs font-semibold text-cyan-300">{observation.evidence_id}</span>
                  <Badge>{titleCase(observation.source)}</Badge>
                  <VerdictBadge verdict={observation.verdict} />
                  {observation.partial ? <Badge tone="amber">Partial</Badge> : null}
                  {observation.redacted ? <Badge tone="violet">Redacted</Badge> : null}
                  <time className="ml-auto text-[11px] text-slate-500" dateTime={observation.observed_at}>
                    {formatTimestamp(observation.observed_at)}
                  </time>
                </div>
                <p className="mt-3 text-sm leading-relaxed text-slate-300">{observation.summary}</p>
                <p className="mt-2 font-mono text-[11px] text-slate-500">
                  {observation.service ?? "no service"}
                  {observation.peer ? ` ← ${observation.peer}` : ""} · {observation.signal} · n={observation.sample_size}
                </p>
              </button>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

export function ToolCallsPanel({ toolCalls }: Readonly<{ toolCalls: ToolCallOut[] }>) {
  return (
    <section className="panel p-5" aria-labelledby="tool-calls-heading">
      <SectionHeading
        title="Tool-call timeline"
        description="Checkpointed read-only checks, in sequence. Arguments and failures remain inspectable."
        action={<Wrench className="size-5 text-slate-500" aria-hidden="true" />}
      />
      <span id="tool-calls-heading" className="sr-only">Tool-call timeline</span>
      {toolCalls.length === 0 ? (
        <EmptyState
          icon={Wrench}
          title="No tool calls checkpointed"
          description="Collector calls will appear here automatically; no remediation action is available."
        />
      ) : (
        <ol className="relative ml-2 space-y-4 border-l border-slate-800 pl-5">
          {toolCalls.map((call) => (
            <li key={call.seq} className="relative rounded-2xl border border-slate-800 bg-slate-950/40 p-4">
              <span className="absolute -left-[27px] top-5 size-3 rounded-full border-2 border-slate-900 bg-cyan-400" aria-hidden="true" />
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-mono text-xs text-slate-500">#{call.seq}</span>
                <h3 className="font-mono text-sm font-semibold text-slate-200">{call.tool}</h3>
                <Badge tone={call.status === "ok" ? "emerald" : call.status === "timeout" ? "amber" : "rose"}>
                  {titleCase(call.status)}
                </Badge>
                <span className="ml-auto text-[11px] text-slate-500">Round {call.round} · {formatDuration(call.latency_ms)}</span>
              </div>
              <p className="mt-2 text-xs leading-relaxed text-slate-400">{call.reason}</p>
              <time className="mt-2 block text-[11px] text-slate-600" dateTime={call.at}>{formatTimestamp(call.at)}</time>
              {call.error_code || call.message ? (
                <div role="status" className="mt-3 rounded-xl border border-rose-500/20 bg-rose-500/5 p-3 text-xs text-rose-200">
                  {call.error_code ? <span className="font-mono font-semibold">{call.error_code}</span> : null}
                  {call.message ? <p className="mt-1 leading-relaxed">{call.message}</p> : null}
                </div>
              ) : null}
              <JsonDetails value={call.args} label="View tool arguments" />
            </li>
          ))}
        </ol>
      )}
    </section>
  );
}

export function EventsPanel({
  events,
  loading,
  error,
}: Readonly<{ events: EventOut[]; loading: boolean; error: ApiError | null }>) {
  return (
    <section className="panel p-5" aria-labelledby="events-heading">
      <SectionHeading
        title="Event timeline"
        description="Append-only, sequenced audit events with actor and trace ID. New events arrive automatically after the last sequence."
        action={<RadioTower className="size-5 text-slate-500" aria-hidden="true" />}
      />
      <span id="events-heading" className="sr-only">Append-only event timeline</span>
      {error ? <div className="mb-4"><ErrorBanner error={error} title="Event polling interrupted" compact /></div> : null}
      {loading && events.length === 0 ? (
        <div role="status" className="py-8 text-center text-sm text-slate-500">Loading event timeline…</div>
      ) : events.length === 0 ? (
        error ? null : (
          <EmptyState
            icon={RadioTower}
            title="No events stored"
            description="Incident and review events will appear here in sequence order."
          />
        )
      ) : (
        <ol className="relative ml-2 space-y-4 border-l border-slate-800 pl-5">
          {events.map((event) => (
            <li key={event.id} className="relative rounded-2xl border border-slate-800 bg-slate-950/40 p-4">
              <span className="absolute -left-[27px] top-5 size-3 rounded-full border-2 border-slate-900 bg-violet-400" aria-hidden="true" />
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-mono text-xs text-slate-500">seq {event.sequence}</span>
                <h3 className="font-mono text-sm font-semibold text-violet-200">{event.type}</h3>
                <Badge>v{event.schema_revision}</Badge>
                <time className="ml-auto text-[11px] text-slate-500" dateTime={event.created_at}>{formatTimestamp(event.created_at)}</time>
              </div>
              <dl className="mt-3 grid gap-2 text-[11px] sm:grid-cols-2">
                <div><dt className="inline text-slate-600">Actor: </dt><dd className="inline text-slate-400">{event.actor}</dd></div>
                <div className="min-w-0"><dt className="inline text-slate-600">Trace: </dt><dd className="inline break-all font-mono text-slate-400">{event.trace_id}</dd></div>
              </dl>
              <JsonDetails value={event.payload} label="View event payload" />
            </li>
          ))}
        </ol>
      )}
    </section>
  );
}
