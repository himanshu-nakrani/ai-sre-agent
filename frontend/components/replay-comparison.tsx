"use client";

import { FlaskConical, GitCompareArrows, TriangleAlert } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useState, type FormEvent } from "react";

import { useConsole } from "@/components/console-context";
import {
  Badge,
  EmptyState,
  ErrorBanner,
  LoadingBlock,
  PollingIndicator,
  ReportStateBadge,
  StateBadge,
  VerdictBadge,
} from "@/components/ui";
import { asApiError, getIncident, type ApiError } from "@/lib/api";
import { formatTimestamp, titleCase } from "@/lib/format";
import {
  REPLAY_CAVEATS,
  REPLAY_KINDS,
  REPLAY_LABELS,
  resolveReplayColumns,
  type ReplayCase,
  type ReplayColumns,
  type ReplayKind,
} from "@/lib/replay";
import type { Environment } from "@/lib/types";
import { usePolling } from "@/lib/use-polling";

interface ReplayComparisonProps {
  initialFailureId?: string;
  initialUnreachableId?: string;
}

interface ActiveIds {
  failure: string;
  unreachable: string;
}

export function ReplayComparison({
  initialFailureId = "",
  initialUnreachableId = "",
}: ReplayComparisonProps) {
  const router = useRouter();
  const [failureId, setFailureId] = useState(initialFailureId);
  const [unreachableId, setUnreachableId] = useState(initialUnreachableId);
  const [activeIds, setActiveIds] = useState<ActiveIds>({
    failure: initialFailureId,
    unreachable: initialUnreachableId,
  });
  const [formError, setFormError] = useState(
    Boolean(initialFailureId) !== Boolean(initialUnreachableId) ? "Enter both replay incident IDs." : null,
  );
  const hasPair = Boolean(activeIds.failure && activeIds.unreachable);

  function onSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const failure = failureId.trim();
    const unreachable = unreachableId.trim();
    if (!failure || !unreachable) {
      setFormError("Enter both replay incident IDs.");
      return;
    }
    if (failure === unreachable) {
      setFormError("Use two distinct incident IDs for the side-by-side comparison.");
      return;
    }
    setFormError(null);
    setActiveIds({ failure, unreachable });
    router.push(`/replay?failure=${encodeURIComponent(failure)}&unreachable=${encodeURIComponent(unreachable)}`);
  }

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-end justify-between gap-4">
        <div>
          <div className="mb-2 flex flex-wrap gap-2">
            <Badge tone="violet"><FlaskConical className="size-3.5" aria-hidden="true" /> Replay workspace</Badge>
            <Badge>Not a live view</Badge>
          </div>
          <h1 className="text-2xl font-bold tracking-tight text-white sm:text-3xl">Payment failure vs. unreachable</h1>
          <p className="mt-2 max-w-3xl text-sm leading-relaxed text-slate-400">
            Compare the distinguishing evidence side by side. The unreachable case always keeps the missing-span caveat visible.
          </p>
        </div>
      </div>

      <section className="panel p-4" aria-labelledby="replay-loader-heading">
        <div className="mb-4">
          <h2 id="replay-loader-heading" className="text-sm font-semibold text-slate-200">Load historical API replay snapshots</h2>
          <p className="mt-1 text-xs leading-relaxed text-slate-500">
            Enter two historical replay incident IDs. The API accepts only environments using the replay adapter.
          </p>
        </div>
        <form onSubmit={onSubmit} className="grid items-end gap-4 lg:grid-cols-[1fr_1fr_auto]">
          <div>
            <label htmlFor="failure-replay-id" className="label">paymentFailure incident ID</label>
            <input
              id="failure-replay-id"
              className="field font-mono text-xs"
              value={failureId}
              onChange={(event) => setFailureId(event.target.value)}
              placeholder="Historical replay UUID"
              autoComplete="off"
            />
          </div>
          <div>
            <label htmlFor="unreachable-replay-id" className="label">paymentUnreachable incident ID</label>
            <input
              id="unreachable-replay-id"
              className="field font-mono text-xs"
              value={unreachableId}
              onChange={(event) => setUnreachableId(event.target.value)}
              placeholder="Historical replay UUID"
              autoComplete="off"
            />
          </div>
          <button type="submit" className="btn-primary">
            <GitCompareArrows className="size-4" aria-hidden="true" />
            Compare replay IDs
          </button>
        </form>
        {formError ? <p role="alert" className="mt-3 text-xs text-rose-300">{formError}</p> : null}
      </section>

      {hasPair ? (
        <ApiReplay key={`${activeIds.failure}:${activeIds.unreachable}`} ids={activeIds} />
      ) : (
        <EmptyState
          title="Load two real replay investigations"
          description="Enter the paymentFailure and paymentUnreachable incident IDs above. Invented fixtures are not used."
        />
      )}

      <div className="rounded-2xl border border-slate-800 bg-slate-900/50 p-4 text-xs leading-relaxed text-slate-400">
        <span className="font-semibold text-slate-200">Replay versus live:</span> this page is explicitly a replay workspace, not a live incident view.
        Operational investigations are in the incident queue. <span className="font-semibold text-amber-200">No real MTTR is calculated or claimed.</span>
        Timestamps below are recorded fault/evidence times, not detection or resolution durations.
      </div>
    </div>
  );
}

function ReplayNotice() {
  return (
    <div role="status" className="flex items-start gap-3 rounded-2xl border border-cyan-500/30 bg-cyan-500/10 p-4 text-xs leading-relaxed text-cyan-100">
      <FlaskConical className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
      <p>
        <span className="font-semibold">API-VERIFIED REPLAY SNAPSHOTS · NOT A LIVE VIEW. </span>
        Each displayed column was checked against its replay adapter, saved report, expected failure mode, inventory-valid payment suspect, and cited evidence.
      </p>
    </div>
  );
}

interface ApiReplayResult {
  columns: ReplayColumns;
  errors: Partial<Record<ReplayKind, ApiError>>;
}

function ApiReplay({ ids }: Readonly<{ ids: ActiveIds }>) {
  const { principalKey, environments, environmentsLoading, environmentsError } = useConsole();
  if (!environments) {
    if (environmentsLoading) return <LoadingBlock label="Loading service inventory…" />;
    return environmentsError ? (
      <ErrorBanner error={environmentsError} title="Replay snapshots are unavailable" />
    ) : null;
  }
  return <LoadedApiReplay ids={ids} principalKey={principalKey} environments={environments} />;
}

function LoadedApiReplay({
  ids,
  principalKey,
  environments,
}: Readonly<{ ids: ActiveIds; principalKey: string; environments: Environment[] }>) {
  const replay = usePolling<ApiReplayResult>(
    JSON.stringify(["api-replay", principalKey, ids.failure, ids.unreachable]),
    async (signal) => {
      const resolved = await resolveReplayColumns(
        {
          paymentFailure: getIncident(ids.failure, undefined, signal),
          paymentUnreachable: getIncident(ids.unreachable, undefined, signal),
        },
        environments,
      );
      const errors: Partial<Record<ReplayKind, ApiError>> = {};
      for (const kind of REPLAY_KINDS) {
        const error = resolved.errors[kind];
        if (error !== undefined) errors[kind] = asApiError(error);
      }
      return { columns: resolved.columns, errors };
    },
    10_000,
  );

  if (replay.loading && !replay.data) return <LoadingBlock label="Loading both API replay snapshots…" />;
  if (!replay.data) {
    return replay.error ? <ErrorBanner error={replay.error} title="Replay snapshots are unavailable" /> : null;
  }

  return (
    <>
      <ReplayNotice />
      <div className="flex justify-end"><PollingIndicator updatedAt={replay.updatedAt} intervalSeconds={10} /></div>
      {replay.error ? <ErrorBanner error={replay.error} title="Replay polling interrupted" compact /> : null}
      <ReplayGrid columns={replay.data.columns} errors={replay.data.errors} />
    </>
  );
}

function ReplayGrid({
  columns,
  errors,
}: Readonly<{
  columns: ReplayColumns;
  errors: Partial<Record<ReplayKind, ApiError>>;
}>) {
  return (
    <div className="grid items-start gap-5 xl:grid-cols-2">
      {REPLAY_KINDS.map((kind) => (
        <ReplayCard key={kind} data={columns[kind]} error={errors[kind]} kind={kind} />
      ))}
    </div>
  );
}

function ReplayCard({
  data,
  error,
  kind,
}: Readonly<{ data: ReplayCase | null; error?: ApiError; kind: ReplayKind }>) {
  if (error) {
    return (
      <article className="panel p-5">
        <h2 className="mb-4 font-mono text-lg font-semibold text-slate-200">{REPLAY_LABELS[kind]}</h2>
        <ErrorBanner error={error} title="This replay column is unavailable" compact />
      </article>
    );
  }
  if (!data) {
    return (
      <article className="panel">
        <EmptyState title={REPLAY_LABELS[kind]} description="No replay snapshot is available for this column." />
      </article>
    );
  }

  const { snapshot } = data;
  const service = snapshot.suspectedService;
  const firstFailing = data.kind === "paymentUnreachable" && snapshot.failureMode === "connectivity"
    ? `Payment path → ${service}`
    : service;

  return (
    <article className="panel overflow-hidden" aria-labelledby={`replay-${data.kind}`}>
      <header className="border-b border-slate-800 bg-slate-950/40 p-5">
        <div className="flex flex-wrap items-center gap-2">
          <Badge tone="cyan">REPLAY · API SNAPSHOT</Badge>
          <Badge>NOT A LIVE VIEW</Badge>
          <ReportStateBadge state={snapshot.reportState} />
        </div>
        <h2 id={`replay-${data.kind}`} className="mt-3 font-mono text-xl font-bold tracking-tight text-white">
          {REPLAY_LABELS[data.kind]}
        </h2>
        <p className="mt-2 break-all font-mono text-[11px] text-slate-500">{snapshot.incidentId}</p>
        <Link href={`/incidents/${encodeURIComponent(snapshot.incidentId)}`} className="btn-ghost mt-3 -ml-2">
          Open full incident evidence
        </Link>
      </header>

      <div className="space-y-5 p-5">
        <div className="flex flex-wrap gap-2">
          <StateBadge state={snapshot.investigationState} />
          {snapshot.failureMode ? <Badge tone="orange">{titleCase(snapshot.failureMode)}</Badge> : null}
          {snapshot.reportRevision ? <Badge>Revision {snapshot.reportRevision}</Badge> : null}
        </div>

        <dl className="grid gap-4 sm:grid-cols-2">
          <div>
            <dt className="text-[10px] font-semibold uppercase tracking-wide text-slate-500">First-failing service / path</dt>
            <dd className="mt-1 text-sm font-semibold text-cyan-200">{firstFailing}</dd>
          </div>
          <div>
            <dt className="text-[10px] font-semibold uppercase tracking-wide text-slate-500">Affected route</dt>
            <dd className="mt-1 font-mono text-xs text-slate-300">{snapshot.affectedRoute ?? "Not supplied"}</dd>
          </div>
          <div>
            <dt className="text-[10px] font-semibold uppercase tracking-wide text-slate-500">First abnormal · recorded</dt>
            <dd className="mt-1 text-xs text-slate-300">{formatTimestamp(snapshot.firstAbnormalAt)}</dd>
          </div>
          <div>
            <dt className="text-[10px] font-semibold uppercase tracking-wide text-slate-500">Environment / data as of</dt>
            <dd className="mt-1 text-xs text-slate-300">{snapshot.environment}</dd>
            <dd className="mt-1 text-[11px] text-slate-500">{formatTimestamp(snapshot.dataAsOf)}</dd>
          </div>
        </dl>

        <div className="rounded-2xl border border-slate-800 bg-slate-950/50 p-4">
          <h3 className="text-xs font-semibold uppercase tracking-wide text-slate-400">Replay assessment</h3>
          <p className="mt-2 text-sm leading-relaxed text-slate-300">{snapshot.hypothesis}</p>
        </div>

        <div>
          <h3 className="text-xs font-semibold uppercase tracking-wide text-slate-400">Distinguishing observations cited</h3>
          {snapshot.evidence.length === 0 ? (
            <p className="mt-2 rounded-xl border border-dashed border-slate-800 p-3 text-xs text-slate-500">No cited observations in this snapshot.</p>
          ) : (
            <ul className="mt-2 space-y-2">
              {snapshot.evidence.map((observation) => (
                <li key={observation.evidence_id} className="rounded-xl border border-slate-800 bg-slate-950/40 p-3">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-mono text-xs font-semibold text-cyan-300">{observation.evidence_id}</span>
                    <Badge>{observation.source}</Badge>
                    <VerdictBadge verdict={observation.verdict} />
                    {observation.partial ? <Badge tone="amber">Partial</Badge> : null}
                  </div>
                  <p className="mt-2 text-xs leading-relaxed text-slate-300">{observation.summary}</p>
                  <p className="mt-2 font-mono text-[10px] text-slate-500">{observation.signal} · n={observation.sample_size}</p>
                </li>
              ))}
            </ul>
          )}
        </div>

        <div role="note" className="flex items-start gap-2 rounded-2xl border border-amber-500/30 bg-amber-500/10 p-4 text-xs leading-relaxed text-amber-100">
          <TriangleAlert className="mt-0.5 size-4 shrink-0 text-amber-300" aria-hidden="true" />
          <p><span className="font-semibold">Interpretation caveat: </span>{REPLAY_CAVEATS[data.kind]}</p>
        </div>
      </div>
    </article>
  );
}
