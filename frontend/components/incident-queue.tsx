"use client";

import { ArrowUpRight, FilterX, SearchX } from "lucide-react";
import Link from "next/link";
import { useState } from "react";

import { useConsole } from "@/components/console-context";
import {
  EmptyState,
  ErrorBanner,
  LoadingBlock,
  PartialDataBanner,
  PollingIndicator,
  ReportStateBadge,
  SeverityBadge,
  StateBadge,
} from "@/components/ui";
import { getIncidentQueue } from "@/lib/api";
import { formatRelativeTime, formatTimestamp } from "@/lib/format";
import type { IncidentState } from "@/lib/types";
import { usePolling } from "@/lib/use-polling";

const STATES: IncidentState[] = ["queued", "running", "waiting", "succeeded", "failed", "cancelled"];

type StateFilter = IncidentState | "all";

export function IncidentQueue() {
  const { principalKey, environments, environmentsError } = useConsole();
  const [state, setState] = useState<StateFilter>("all");
  const [environment, setEnvironment] = useState("all");
  const queue = usePolling(
    JSON.stringify(["queue", principalKey, state, environment]),
    (signal) =>
      getIncidentQueue(
        {
          states: state === "all" ? undefined : [state],
          environment: environment === "all" ? undefined : environment,
        },
        signal,
      ),
    5000,
  );

  const incidents = queue.data?.incidents ?? [];
  const active = incidents.filter((incident) =>
    ["queued", "running", "waiting"].includes(incident.state),
  ).length;
  const critical = incidents.filter((incident) => incident.severity === "critical").length;
  const abstentions = incidents.filter((incident) => incident.report_state === "insufficient_evidence").length;
  const filtersActive = state !== "all" || environment !== "all";

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-end justify-between gap-4">
        <div>
          <p className="mb-2 text-xs font-semibold uppercase tracking-[0.2em] text-cyan-300">Operations overview</p>
          <h1 className="text-2xl font-bold tracking-tight text-white sm:text-3xl">Incident queue</h1>
          <p className="mt-2 max-w-2xl text-sm leading-relaxed text-slate-400">
            Severity descending, then oldest first. Open an incident to inspect evidence, ranked hypotheses, and handover history.
          </p>
        </div>
        <PollingIndicator updatedAt={queue.updatedAt} />
      </div>

      <dl className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        {[
          { label: "Matching incidents", value: queue.data?.total ?? "—" },
          { label: "Active in loaded queue", value: queue.data ? active : "—" },
          { label: "Critical in loaded queue", value: queue.data ? critical : "—" },
          { label: "Abstentions in loaded queue", value: queue.data ? abstentions : "—" },
        ].map((stat) => (
          <div key={stat.label} className="panel px-4 py-3">
            <dt className="text-[10px] font-semibold uppercase tracking-[0.14em] text-slate-500">{stat.label}</dt>
            <dd className="mt-1 text-2xl font-semibold tracking-tight text-slate-100">{stat.value}</dd>
          </div>
        ))}
      </dl>

      <section aria-label="Incident filters" className="panel flex flex-wrap items-end gap-4 p-4">
        <div className="w-full sm:w-56">
          <label htmlFor="state-filter" className="label">Investigation state</label>
          <select
            id="state-filter"
            className="field"
            value={state}
            onChange={(event) => setState(event.target.value as StateFilter)}
          >
            <option value="all">All states</option>
            {STATES.map((value) => (
              <option key={value} value={value}>{value.charAt(0).toUpperCase() + value.slice(1)}</option>
            ))}
          </select>
        </div>
        <div className="w-full sm:w-64">
          <label htmlFor="environment-filter" className="label">Environment</label>
          <select
            id="environment-filter"
            className="field"
            value={environment}
            onChange={(event) => setEnvironment(event.target.value)}
          >
            <option value="all">All environments</option>
            {(environments ?? []).map((item) => (
              <option key={item.name} value={item.name}>{item.name}</option>
            ))}
          </select>
        </div>
        {filtersActive ? (
          <button
            type="button"
            className="btn-ghost mb-1"
            onClick={() => {
              setState("all");
              setEnvironment("all");
            }}
          >
            <FilterX className="size-4" aria-hidden="true" />
            Clear filters
          </button>
        ) : null}
        <p className="mb-2 ml-auto text-xs text-slate-500" aria-live="polite">
          {queue.data ? `${queue.data.total} matching` : "Counting matches…"}
        </p>
      </section>

      {environmentsError ? (
        <ErrorBanner error={environmentsError} title="Environment filters are unavailable" compact />
      ) : null}
      {queue.error && queue.data ? (
        <ErrorBanner error={queue.error} title="Polling interrupted; showing the last good queue" compact />
      ) : null}
      {queue.data?.partial ? (
        <PartialDataBanner>
          Only {queue.data.incidents.length} of {queue.data.total} matches could be loaded. Narrow the filters; polling will retry.
        </PartialDataBanner>
      ) : null}

      {queue.loading && !queue.data ? <LoadingBlock label="Loading incident queue…" /> : null}
      {queue.error && !queue.data ? (
        <ErrorBanner error={queue.error} title="The incident queue is unavailable" />
      ) : null}
      {queue.data && incidents.length === 0 ? (
        <section className="panel">
          <EmptyState
            icon={SearchX}
            title="No incidents match these filters"
            description="Try another state or environment. New and updated incidents appear here automatically."
            action={
              filtersActive ? (
                <button
                  type="button"
                  className="btn-secondary"
                  onClick={() => {
                    setState("all");
                    setEnvironment("all");
                  }}
                >
                  Clear filters
                </button>
              ) : undefined
            }
          />
        </section>
      ) : null}

      {incidents.length > 0 ? (
        <section className="panel overflow-hidden" aria-label="Incidents">
          <div className="overflow-x-auto">
            <table className="w-full min-w-0 table-fixed border-collapse text-left text-sm xl:min-w-[1180px] xl:table-auto">
              <caption className="sr-only">Incidents sorted by severity descending and oldest first</caption>
              <thead className="border-b border-slate-800 bg-slate-950/50 text-[10px] uppercase tracking-[0.14em] text-slate-500">
                <tr>
                  <th scope="col" className="w-20 px-4 py-3 font-semibold xl:w-auto">Severity</th>
                  <th scope="col" className="px-4 py-3 font-semibold">Incident</th>
                  <th scope="col" className="hidden px-4 py-3 font-semibold xl:table-cell">Route / environment</th>
                  <th scope="col" className="hidden px-4 py-3 font-semibold xl:table-cell">Investigation</th>
                  <th scope="col" className="hidden px-4 py-3 font-semibold xl:table-cell">Leading assessment</th>
                  <th scope="col" className="hidden px-4 py-3 font-semibold xl:table-cell">First abnormal</th>
                  <th scope="col" className="hidden px-4 py-3 font-semibold xl:table-cell">Alerts</th>
                  <th scope="col" className="w-14 px-2 py-3 xl:w-auto xl:px-4"><span className="sr-only">Open</span></th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/80">
                {incidents.map((incident) => (
                  <tr key={incident.incident_id} className="transition hover:bg-slate-800/30">
                    <td className="w-20 px-4 py-4 align-top xl:w-auto"><SeverityBadge severity={incident.severity} /></td>
                    <td className="min-w-0 px-4 py-4 align-top xl:max-w-64">
                      <Link
                        href={`/incidents/${encodeURIComponent(incident.incident_id)}`}
                        className="block break-words font-medium text-slate-100 underline decoration-slate-700 underline-offset-4 transition hover:text-cyan-300 focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-400 xl:truncate"
                      >
                        {incident.fingerprint}
                      </Link>
                      <span className="mt-1 block break-all font-mono text-[10px] text-slate-500 xl:truncate" title={incident.incident_id}>
                        {incident.incident_id}
                      </span>
                      <div className="mt-3 space-y-2 xl:hidden">
                        <div>
                          <p className="break-words font-mono text-xs text-slate-300"><span className="sr-only">Affected route: </span>{incident.affected_route ?? "Route not supplied"}</p>
                          <p className="mt-1 text-xs text-slate-500"><span className="sr-only">Environment: </span>{incident.environment}</p>
                        </div>
                        <div className="flex flex-wrap gap-1.5">
                          <span className="sr-only">Investigation status:</span>
                          <StateBadge state={incident.state} />
                          <ReportStateBadge state={incident.report_state} />
                        </div>
                        <div className="text-xs">
                          <p className="text-[10px] font-semibold uppercase tracking-[0.14em] text-slate-500">Leading assessment</p>
                          <p className="mt-1 font-medium text-slate-200">
                            {incident.suspected_service ?? (incident.report_state === "insufficient_evidence" ? "No suspect · abstained" : "Not yet assessed")}
                          </p>
                          <p className="mt-1 text-[11px] text-slate-500">Hint: {incident.service_hint}</p>
                        </div>
                        <div className="flex flex-wrap justify-between gap-2 text-[11px] text-slate-500">
                          <span><span className="sr-only">First abnormal: </span>{incident.first_abnormal_at ? formatTimestamp(incident.first_abnormal_at) : "Not yet observed"}</span>
                          <span>Alert count: {incident.alert_count}</span>
                        </div>
                      </div>
                    </td>
                    <td className="hidden max-w-56 px-4 py-4 xl:table-cell">
                      <span className="block truncate font-mono text-xs text-slate-300">
                        {incident.affected_route ?? "Route not supplied"}
                      </span>
                      <span className="mt-1 block truncate text-xs text-slate-500">{incident.environment}</span>
                    </td>
                    <td className="hidden px-4 py-4 xl:table-cell">
                      <div className="flex flex-wrap gap-1.5">
                        <StateBadge state={incident.state} />
                        <ReportStateBadge state={incident.report_state} />
                      </div>
                    </td>
                    <td className="hidden max-w-48 px-4 py-4 xl:table-cell">
                      {incident.suspected_service ? (
                        <span className="block truncate font-medium text-slate-200" title={incident.suspected_service}>
                          {incident.suspected_service}
                        </span>
                      ) : (
                        <span className="text-xs text-slate-500">
                          {incident.report_state === "insufficient_evidence" ? "No suspect · abstained" : "Not yet assessed"}
                        </span>
                      )}
                      <span className="mt-1 block text-[11px] text-slate-500">Hint: {incident.service_hint}</span>
                    </td>
                    <td className="hidden px-4 py-4 xl:table-cell">
                      <span className="block text-xs text-slate-300">
                        {incident.first_abnormal_at ? formatTimestamp(incident.first_abnormal_at) : "Not yet observed"}
                      </span>
                      <span className="mt-1 block text-[11px] text-slate-500" title={formatTimestamp(incident.first_seen_at)}>
                        Seen {formatRelativeTime(incident.first_seen_at)}
                      </span>
                    </td>
                    <td className="hidden px-4 py-4 text-slate-300 xl:table-cell">{incident.alert_count}</td>
                    <td className="w-14 px-2 py-4 align-top xl:w-auto xl:px-4">
                      <Link
                        href={`/incidents/${encodeURIComponent(incident.incident_id)}`}
                        className="btn-ghost"
                        aria-label={`Open incident ${incident.fingerprint}`}
                      >
                        <ArrowUpRight className="size-4" aria-hidden="true" />
                      </Link>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      ) : null}
    </div>
  );
}
