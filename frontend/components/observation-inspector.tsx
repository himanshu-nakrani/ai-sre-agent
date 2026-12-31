"use client";

import { Clock3, Database, FileClock, X } from "lucide-react";

import { useConsole } from "@/components/console-context";
import {
  Badge,
  EmptyState,
  ErrorBanner,
  JsonDetails,
  LoadingBlock,
  MetaItem,
  PartialDataBanner,
  SectionHeading,
  VerdictBadge,
} from "@/components/ui";
import { getObservation } from "@/lib/api";
import { formatTimestamp, isSampleExpired, sampleHref, titleCase } from "@/lib/format";
import type { ObservationOut } from "@/lib/types";
import { usePolling } from "@/lib/use-polling";

interface ObservationInspectorProps {
  incidentId: string;
  evidenceId: string | null;
  observations: ObservationOut[];
  onClose: () => void;
}

export function ObservationInspector(props: ObservationInspectorProps) {
  if (!props.evidenceId) {
    return (
      <section className="panel" aria-label="Observation inspector">
        <EmptyState
          icon={Database}
          title="Select an observation"
          description="Choose any evidence ID to inspect its window, structured data, and raw-sample expiry state."
        />
      </section>
    );
  }
  return <LoadedObservation {...props} evidenceId={props.evidenceId} />;
}

function LoadedObservation({
  incidentId,
  evidenceId,
  observations,
  onClose,
}: ObservationInspectorProps & { evidenceId: string }) {
  const { principalKey } = useConsole();
  const observation = usePolling(
    JSON.stringify(["observation", principalKey, incidentId, evidenceId]),
    (signal) => getObservation(incidentId, evidenceId, signal),
    30_000,
  );
  const summary = observations.find((item) => item.evidence_id === evidenceId);
  const detail = observation.data;
  const sample = detail?.sample ?? null;
  const expired = isSampleExpired(sample);
  const href = sampleHref(sample);

  return (
    <section className="panel overflow-hidden" aria-label={`Observation ${evidenceId}`} aria-live="polite">
      <div className="flex items-start justify-between gap-3 border-b border-slate-800 p-4">
        <div className="min-w-0">
          <p className="text-[10px] font-semibold uppercase tracking-[0.16em] text-slate-500">Observation inspector</p>
          <h2 className="mt-1 break-all font-mono text-sm font-semibold text-cyan-300">{evidenceId}</h2>
        </div>
        <button type="button" className="btn-ghost -mr-1 -mt-1" onClick={onClose} aria-label="Close observation inspector">
          <X className="size-4" aria-hidden="true" />
        </button>
      </div>

      <div className="space-y-4 p-4">
        {observation.loading && !detail ? <LoadingBlock label="Loading observation detail…" /> : null}
        {observation.error && !detail ? (
          <ErrorBanner error={observation.error} title="Observation detail is unavailable" compact />
        ) : null}
        {observation.error && detail ? (
          <ErrorBanner error={observation.error} title="Polling interrupted; showing the last observation" compact />
        ) : null}

        {detail ? (
          <>
            <div>
              <div className="mb-2 flex flex-wrap gap-1.5">
                <Badge tone="cyan">{titleCase(detail.source)}</Badge>
                <VerdictBadge verdict={detail.verdict} />
                {detail.partial ? <Badge tone="amber">Partial</Badge> : null}
                {detail.redacted ? <Badge tone="violet">Redacted</Badge> : null}
              </div>
              <p className="text-sm leading-relaxed text-slate-200">{detail.summary}</p>
            </div>

            {detail.partial ? (
              <PartialDataBanner>
                This observation used {detail.sample_size} samples and is marked partial. Do not treat it as a complete window.
              </PartialDataBanner>
            ) : null}

            <dl className="grid grid-cols-2 gap-x-3 gap-y-4">
              <MetaItem label="Service" value={detail.service ?? "—"} />
              <MetaItem label="Peer" value={detail.peer ?? "—"} />
              <MetaItem label="Signal" value={<span className="font-mono text-xs">{detail.signal}</span>} />
              <MetaItem label="Sample size" value={detail.sample_size} />
              <MetaItem label="Observed" value={<span className="text-xs">{formatTimestamp(detail.observed_at)}</span>} />
              <MetaItem label="First abnormal" value={<span className="text-xs">{formatTimestamp(detail.first_at)}</span>} />
              <MetaItem label="Window start" value={<span className="text-xs">{formatTimestamp(detail.window_start)}</span>} />
              <MetaItem label="Window end" value={<span className="text-xs">{formatTimestamp(detail.window_end)}</span>} />
            </dl>

            <JsonDetails value={detail.data} label="View observation data" />

            <div className="rounded-xl border border-slate-800 bg-slate-950/50 p-3">
              <SectionHeading title="Raw sample" />
              {!sample ? (
                <p className="text-xs leading-relaxed text-slate-400">
                  No raw sample was retained. The summarized observation remains available.
                </p>
              ) : expired ? (
                <div role="status" className="flex items-start gap-2 text-xs leading-relaxed text-amber-200">
                  <FileClock className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
                  <p>
                    <span className="font-semibold">Sample expired.</span> The observation summary persists, but the raw sample is no longer available
                    {sample.url_expires_at ? ` (expired ${formatTimestamp(sample.url_expires_at)})` : ""}.
                  </p>
                </div>
              ) : sample.state === "unavailable" || !href ? (
                <p className="text-xs leading-relaxed text-slate-400">
                  The raw sample is unavailable. The stored observation and its summary are still available.
                </p>
              ) : (
                <div className="space-y-2 text-xs">
                  <a
                    href={href}
                    target="_blank"
                    rel="noreferrer"
                    className="btn-secondary w-full"
                  >
                    <Database className="size-4" aria-hidden="true" />
                    Open expiring sample
                  </a>
                  <p className="flex items-start gap-1.5 leading-relaxed text-slate-500">
                    <Clock3 className="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
                    Link expires {formatTimestamp(sample.url_expires_at)}. Reopen this observation later to request a fresh link.
                  </p>
                </div>
              )}
            </div>
          </>
        ) : summary ? (
          <p className="text-sm leading-relaxed text-slate-400">{summary.summary}</p>
        ) : null}
      </div>
    </section>
  );
}
