"use client";

import { ArrowLeft, LoaderCircle } from "lucide-react";
import Link from "next/link";
import { useState } from "react";

import { useConsole } from "@/components/console-context";
import {
  EventsPanel,
  ObservationsPanel,
  RecentChangesPanel,
  ToolCallsPanel,
} from "@/components/investigation-panels";
import { ObservationInspector } from "@/components/observation-inspector";
import { ReportPanel } from "@/components/report-panel";
import { ReviewPanel } from "@/components/review-panel";
import {
  ErrorBanner,
  LoadingBlock,
  MetaItem,
  PollingIndicator,
  ReportStateBadge,
  SeverityBadge,
  StateBadge,
} from "@/components/ui";
import { getIncident, getReviews } from "@/lib/api";
import { formatTimestamp } from "@/lib/format";
import { useIncidentEvents } from "@/lib/use-incident-events";
import { usePolling } from "@/lib/use-polling";

export function IncidentDetailView({ incidentId }: Readonly<{ incidentId: string }>) {
  const { principalKey } = useConsole();
  const [revision, setRevision] = useState<number | undefined>(undefined);
  const [refreshIndex, setRefreshIndex] = useState(0);
  const [selectedEvidenceId, setSelectedEvidenceId] = useState<string | null>(null);
  const detail = usePolling(
    JSON.stringify(["incident", principalKey, incidentId, revision ?? "latest", refreshIndex]),
    (signal) => getIncident(incidentId, revision, signal),
    5000,
  );
  const reviews = usePolling(
    JSON.stringify(["reviews", principalKey, incidentId, refreshIndex]),
    (signal) => getReviews(incidentId, signal),
    5000,
  );
  const events = useIncidentEvents(incidentId, JSON.stringify([principalKey, refreshIndex]));
  const incident = detail.data;
  const latestRevision = incident
    ? Math.max(0, ...incident.report_revisions, incident.report?.revision ?? 0)
    : 0;

  if (detail.loading && !incident) {
    return <LoadingBlock label="Loading incident detail…" />;
  }

  if (!incident) {
    return (
      <div className="space-y-4">
        <BackToQueue />
        {detail.error ? <ErrorBanner error={detail.error} title="Incident detail is unavailable" /> : null}
      </div>
    );
  }

  const active = ["queued", "running", "waiting"].includes(incident.state);

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <BackToQueue />
        <PollingIndicator updatedAt={detail.updatedAt} />
      </div>

      {detail.error ? (
        <ErrorBanner error={detail.error} title="Polling interrupted; showing the last good incident" compact />
      ) : null}

      <header className="panel p-5 sm:p-6">
        <div className="flex flex-wrap items-center gap-2">
          <SeverityBadge severity={incident.severity} />
          <StateBadge state={incident.state} />
          <ReportStateBadge state={incident.report_state} />
        </div>
        <h1 className="mt-3 break-words text-2xl font-bold tracking-tight text-white sm:text-3xl">{incident.fingerprint}</h1>
        <p className="mt-2 break-all font-mono text-xs text-slate-500">{incident.incident_id}</p>

        <dl className="mt-6 grid grid-cols-2 gap-x-4 gap-y-5 md:grid-cols-3 xl:grid-cols-6">
          <MetaItem label="Environment" value={incident.environment} />
          <MetaItem label="Affected route" value={<span className="font-mono text-xs">{incident.affected_route ?? "Not supplied"}</span>} />
          <MetaItem label="Service hint" value={incident.service_hint} />
          <MetaItem label="Alert onset" value={<span className="text-xs">{formatTimestamp(incident.onset_at)}</span>} />
          <MetaItem
            label="First abnormal"
            value={<span className="text-xs">{incident.first_abnormal_at ? formatTimestamp(incident.first_abnormal_at) : "Not yet observed"}</span>}
          />
          <MetaItem label="Last seen" value={<span className="text-xs">{formatTimestamp(incident.last_seen_at)}</span>} />
          <MetaItem label="Alerts" value={incident.alert_count} />
          <MetaItem label="Window" value={`${incident.window_seconds}s`} />
          <MetaItem label="Event sequence" value={incident.event_sequence} />
          <MetaItem label="Leading service" value={incident.suspected_service ?? (incident.report_state === "insufficient_evidence" ? "Abstained" : "Not assessed")} />
          <MetaItem label="Report revisions" value={incident.report_revisions.length || "None"} />
          <MetaItem label="Access" value="Read-only + reviews" />
        </dl>

        {incident.report_revisions.length > 0 ? (
          <div className="mt-6 flex flex-wrap items-end gap-3 border-t border-slate-800 pt-4">
            <div className="w-full sm:w-64">
              <label htmlFor="report-revision" className="label">Report revision</label>
              <select
                id="report-revision"
                className="field"
                value={revision ?? latestRevision}
                onChange={(event) => {
                  setRevision(Number(event.target.value));
                  setSelectedEvidenceId(null);
                }}
              >
                {[...incident.report_revisions]
                  .sort((left, right) => right - left)
                  .map((value) => (
                    <option key={value} value={value}>
                      Revision {value}{value === latestRevision ? " (latest)" : " (historical)"}
                    </option>
                  ))}
              </select>
            </div>
            {revision !== undefined ? (
              <button
                type="button"
                className="btn-ghost mb-1"
                onClick={() => {
                  setRevision(undefined);
                  setSelectedEvidenceId(null);
                }}
              >
                Follow latest automatically
              </button>
            ) : null}
          </div>
        ) : null}
      </header>

      {active ? (
        <div role="status" className="flex items-start gap-3 rounded-2xl border border-cyan-500/25 bg-cyan-500/10 p-4 text-sm text-cyan-100">
          <LoaderCircle className="mt-0.5 size-5 shrink-0 animate-spin text-cyan-300" aria-hidden="true" />
          <p><span className="font-semibold">Investigation {incident.state}.</span> Evidence, reports, reviews, and events update automatically; no manual refresh is needed.</p>
        </div>
      ) : incident.state === "failed" ? (
        <div role="status" className="rounded-2xl border border-rose-500/30 bg-rose-500/10 p-4 text-sm leading-relaxed text-rose-100">
          <span className="font-semibold">Investigation failed.</span> Any stored partial evidence remains available below; no remediation action is offered.
        </div>
      ) : incident.state === "cancelled" ? (
        <div role="status" className="rounded-2xl border border-slate-700 bg-slate-800/40 p-4 text-sm leading-relaxed text-slate-300">
          <span className="font-semibold">Investigation cancelled.</span> Stored evidence and reports remain read-only.
        </div>
      ) : null}

      <nav aria-label="Incident sections" className="flex flex-wrap items-center gap-2 xl:hidden">
        <span className="mr-1 text-xs font-medium text-slate-500">Jump to:</span>
        <a href="#observations-panel" className="btn-secondary">Evidence</a>
        {incident.report ? <a href="#review-panel" className="btn-primary">Review &amp; handover</a> : null}
      </nav>

      <div className="grid items-start gap-5 xl:grid-cols-[minmax(0,1fr)_400px]">
        <div className="min-w-0 space-y-5">
          <ReportPanel
            report={incident.report}
            observations={incident.observations}
            onSelectEvidence={setSelectedEvidenceId}
          />
          <RecentChangesPanel changes={incident.recent_changes} onSelectEvidence={setSelectedEvidenceId} />
          <ObservationsPanel
            observations={incident.observations}
            selectedEvidenceId={selectedEvidenceId}
            onSelectEvidence={setSelectedEvidenceId}
          />
        </div>
        <aside className="min-w-0 space-y-5" aria-label="Evidence and review sidebar">
          <ReviewPanel
            key={incident.report?.revision ?? "no-report"}
            incident={incident}
            reviews={reviews.data ?? []}
            reviewsLoading={reviews.loading}
            reviewsError={reviews.error}
            onChanged={() => setRefreshIndex((value) => value + 1)}
          />
          <ObservationInspector
            incidentId={incident.incident_id}
            evidenceId={selectedEvidenceId}
            observations={incident.observations}
            onClose={() => setSelectedEvidenceId(null)}
          />
        </aside>
      </div>

      <div className="grid items-start gap-5 xl:grid-cols-2">
        <ToolCallsPanel toolCalls={incident.tool_calls} />
        <EventsPanel events={events.events} loading={events.loading} error={events.error} />
      </div>
    </div>
  );
}

function BackToQueue() {
  return (
    <Link href="/" className="btn-ghost -ml-2 text-sm">
      <ArrowLeft className="size-4" aria-hidden="true" />
      Incident queue
    </Link>
  );
}
