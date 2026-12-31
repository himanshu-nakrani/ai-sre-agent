"use client";

import {
  BrainCircuit,
  CircleAlert,
  FlaskConical,
  ListOrdered,
  Scale,
  ShieldQuestion,
} from "lucide-react";

import {
  Badge,
  EmptyState,
  EvidenceButton,
  JsonDetails,
  MetaItem,
  PartialDataBanner,
  ReportStateBadge,
  SectionHeading,
} from "@/components/ui";
import {
  formatDuration,
  formatScore,
  formatTimestamp,
  scoreContributions,
  titleCase,
} from "@/lib/format";
import type { NextCheck, ObservationOut, ReportOut } from "@/lib/types";

interface ReportPanelProps {
  report: ReportOut | null;
  observations: ObservationOut[];
  onSelectEvidence: (evidenceId: string) => void;
}

export function ReportPanel({ report, observations, onSelectEvidence }: ReportPanelProps) {
  if (!report) {
    return (
      <section className="panel" aria-label="Investigation report">
        <EmptyState
          icon={BrainCircuit}
          title="No report for this revision"
          description="The investigation has not saved a report yet. Observations, tool calls, and events will continue to update automatically."
        />
      </section>
    );
  }

  return (
    <div className="space-y-5">
      <section className="panel p-5" aria-labelledby="report-heading">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <p className="text-[10px] font-semibold uppercase tracking-[0.16em] text-slate-500">Investigation report</p>
            <h2 id="report-heading" className="mt-1 text-lg font-semibold text-white">
              Revision {report.revision}
            </h2>
            <p className="mt-1 text-xs text-slate-500">Saved {formatTimestamp(report.created_at)}</p>
          </div>
          <div className="flex flex-wrap gap-2">
            <ReportStateBadge state={report.state} />
            <Badge tone="slate">Read-only report</Badge>
          </div>
        </div>

        {report.state === "partial" ? (
          <div className="mt-4">
            <PartialDataBanner>
              This investigation was cut short{report.cut_short ? ` (${titleCase(report.cut_short)})` : ""}. Conclusions may be incomplete
              {report.data_as_of ? `; data is current as of ${formatTimestamp(report.data_as_of)}` : ""}.
            </PartialDataBanner>
          </div>
        ) : null}

        {report.warnings.length > 0 ? (
          <ul className="mt-4 space-y-2" aria-label="Report warnings">
            {report.warnings.map((warning) => (
              <li key={warning} className="flex items-start gap-2 rounded-xl border border-amber-500/20 bg-amber-500/5 p-3 text-xs leading-relaxed text-amber-100">
                <CircleAlert className="mt-0.5 size-4 shrink-0 text-amber-300" aria-hidden="true" />
                {warning}
              </li>
            ))}
          </ul>
        ) : null}

        {report.state === "insufficient_evidence" ? (
          <div className="mt-5 rounded-2xl border border-violet-500/30 bg-violet-500/10 p-5">
            <div className="flex items-start gap-3">
              <ShieldQuestion className="mt-1 size-6 shrink-0 text-violet-300" aria-hidden="true" />
              <div>
                <h3 className="font-semibold text-violet-100">Investigation abstained — no culprit asserted</h3>
                <p className="mt-2 text-sm leading-relaxed text-violet-100/80">{report.hypothesis}</p>
              </div>
            </div>
            <div className="mt-4">
              <p className="text-xs font-semibold uppercase tracking-wide text-violet-200">Unavailable or failed sources</p>
              <div className="mt-2 flex flex-wrap gap-2">
                {report.failed_sources.length > 0 ? (
                  report.failed_sources.map((source) => <Badge key={source} tone="amber">{source}</Badge>)
                ) : (
                  <span className="text-xs text-violet-200/70">No source names were stored.</span>
                )}
              </div>
            </div>
          </div>
        ) : (
          <div className="mt-5 rounded-2xl border border-cyan-500/20 bg-cyan-500/5 p-5">
            <p className="text-[10px] font-semibold uppercase tracking-[0.16em] text-cyan-300">Leading assessment</p>
            <div className="mt-2 flex flex-wrap items-center gap-2">
              <h3 className="text-xl font-semibold tracking-tight text-white">{report.suspected_service}</h3>
              {report.failure_mode ? <Badge tone="orange">{titleCase(report.failure_mode)}</Badge> : null}
            </div>
            <p className="mt-3 text-sm leading-7 text-slate-300">{report.hypothesis}</p>
            <dl className="mt-4 grid gap-4 sm:grid-cols-2">
              <MetaItem label="Fault start" value={formatTimestamp(report.fault_interval.start)} />
              <MetaItem
                label="Fault end"
                value={report.fault_interval.end ? formatTimestamp(report.fault_interval.end) : "Ongoing / not bounded"}
              />
            </dl>
          </div>
        )}

        <div className="mt-5 grid gap-5 lg:grid-cols-2">
          <EvidenceGroup
            title="Supporting evidence"
            evidenceIds={report.evidence_ids}
            observations={observations}
            onSelectEvidence={onSelectEvidence}
          />
          <EvidenceGroup
            title="Counter-evidence"
            evidenceIds={report.counter_evidence_ids}
            observations={observations}
            onSelectEvidence={onSelectEvidence}
            counter
          />
        </div>

        {report.alternatives.length > 0 ? (
          <div className="mt-5">
            <h3 className="text-xs font-semibold uppercase tracking-wide text-slate-400">Alternatives and uncertainty</h3>
            <ul className="mt-2 space-y-2">
              {report.alternatives.map((alternative) => (
                <li key={alternative} className="rounded-xl border border-slate-800 bg-slate-950/40 p-3 text-sm leading-relaxed text-slate-300">
                  {alternative}
                </li>
              ))}
            </ul>
          </div>
        ) : null}

        {report.next_check ? <NextCheckCard check={report.next_check} /> : null}
      </section>

      <section className="panel p-5" aria-labelledby="hypotheses-heading">
        <SectionHeading
          title="Ranked hypotheses"
          description="Each explanation keeps its supporting and counter-evidence links. Ranking never promotes a deploy without linked observations."
          action={<ListOrdered className="size-5 text-slate-500" aria-hidden="true" />}
        />
        <span id="hypotheses-heading" className="sr-only">Ranked hypotheses</span>
        {report.hypotheses.length === 0 ? (
          <EmptyState
            icon={BrainCircuit}
            title="No ranked hypotheses in this revision"
            description={report.state === "insufficient_evidence" ? "Abstention intentionally names no suspect." : "The report does not include hypothesis rows."}
          />
        ) : (
          <ol className="space-y-4">
            {[...report.hypotheses]
              .sort((left, right) => left.rank - right.rank)
              .map((hypothesis) => (
                <li key={`${hypothesis.rank}-${hypothesis.service}`} className="rounded-2xl border border-slate-800 bg-slate-950/40 p-4">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="flex size-7 items-center justify-center rounded-lg bg-slate-800 font-mono text-xs font-bold text-cyan-300">
                      {hypothesis.rank}
                    </span>
                    <h3 className="font-semibold text-slate-100">{hypothesis.service}</h3>
                    <Badge tone={hypothesis.confidence_band === "high" ? "emerald" : hypothesis.confidence_band === "medium" ? "amber" : "slate"}>
                      {titleCase(hypothesis.confidence_band)} confidence
                    </Badge>
                  </div>
                  <p className="mt-3 text-sm leading-relaxed text-slate-300">{hypothesis.statement}</p>
                  <p className="mt-2 text-xs text-slate-500">
                    Fault interval: {formatTimestamp(hypothesis.fault_interval.start)} → {hypothesis.fault_interval.end ? formatTimestamp(hypothesis.fault_interval.end) : "open"}
                  </p>
                  <div className="mt-4 grid gap-4 md:grid-cols-2">
                    <EvidenceGroup
                      title="Supporting"
                      evidenceIds={hypothesis.evidence_ids}
                      observations={observations}
                      onSelectEvidence={onSelectEvidence}
                    />
                    <EvidenceGroup
                      title="Counter / missing"
                      evidenceIds={hypothesis.counter_evidence_ids}
                      observations={observations}
                      onSelectEvidence={onSelectEvidence}
                      counter
                    />
                  </div>
                  <p className="mt-3 rounded-xl bg-slate-900/80 p-3 text-xs leading-relaxed text-slate-400">
                    <span className="font-semibold text-slate-300">Alternative or missing check: </span>
                    {hypothesis.alternative_or_missing_check}
                  </p>
                </li>
              ))}
          </ol>
        )}
      </section>

      <section className="panel p-5" aria-labelledby="scores-heading">
        <SectionHeading
          title="Score decomposition"
          description="Deterministic terms: 0.20 × earliness + 0.30 × path coverage + 0.30 × corroboration − 0.20 × counter-evidence."
          action={<Scale className="size-5 text-slate-500" aria-hidden="true" />}
        />
        <span id="scores-heading" className="sr-only">Candidate score decomposition</span>
        {report.candidates.length === 0 ? (
          <EmptyState
            icon={Scale}
            title="No candidate scores in this revision"
            description="Score decomposition is unavailable for this report. Other stored evidence remains readable."
          />
        ) : (
          <div className="space-y-4">
            {[...report.candidates]
              .sort((left, right) => right.score - left.score)
              .map((candidate) => {
                const contributions = scoreContributions(candidate);
                const terms = [
                  { key: "earliness", label: "Earliness", raw: candidate.earliness, weight: "+0.20", contribution: contributions.earliness },
                  { key: "path", label: "Path coverage", raw: candidate.path_coverage, weight: "+0.30", contribution: contributions.path_coverage },
                  { key: "corroboration", label: "Corroboration", raw: candidate.corroboration, weight: "+0.30", contribution: contributions.corroboration },
                  { key: "counter", label: "Counter-evidence", raw: candidate.counter_evidence, weight: "−0.20", contribution: contributions.counter_evidence },
                ];
                return (
                  <article key={candidate.service} className="rounded-2xl border border-slate-800 bg-slate-950/40 p-4">
                    <div className="flex flex-wrap items-center justify-between gap-3">
                      <div>
                        <h3 className="font-semibold text-slate-100">{candidate.service}</h3>
                        <p className="mt-1 text-xs text-slate-500">
                          {titleCase(candidate.failure_mode)}
                          {candidate.propagated_from ? ` · propagated from ${candidate.propagated_from}` : ""}
                        </p>
                      </div>
                      <div className="text-right">
                        <span className="block font-mono text-xl font-semibold text-cyan-300">{formatScore(candidate.score)}</span>
                        <span className="text-[10px] uppercase tracking-wide text-slate-500">Total score</span>
                      </div>
                    </div>
                    <div className="mt-4 grid grid-cols-2 gap-2 lg:grid-cols-4">
                      {terms.map((term) => (
                        <div key={term.key} className="rounded-xl bg-slate-900/80 p-3">
                          <p className="text-[10px] font-semibold uppercase tracking-wide text-slate-500">{term.label}</p>
                          <p className="mt-1 font-mono text-xs text-slate-300">
                            {formatScore(term.raw)} {term.weight}
                          </p>
                          <p className={`mt-1 font-mono text-sm ${term.contribution < 0 ? "text-amber-300" : "text-emerald-300"}`}>
                            {term.contribution >= 0 ? "+" : ""}{formatScore(term.contribution)}
                          </p>
                        </div>
                      ))}
                    </div>
                    <dl className="mt-4 grid gap-3 sm:grid-cols-2">
                      <MetaItem label="First own deviation" value={formatTimestamp(candidate.first)} />
                      <MetaItem label="Pointing sources" value={candidate.sources.length ? candidate.sources.join(", ") : "None"} />
                    </dl>
                  </article>
                );
              })}
          </div>
        )}
      </section>

      <details className="panel group p-5">
        <summary className="cursor-pointer text-sm font-semibold text-slate-200 outline-none focus-visible:ring-2 focus-visible:ring-cyan-400">
          Investigation provenance
        </summary>
        <dl className="mt-4 grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
          <MetaItem label="Wall time" value={formatDuration(report.provenance.wall_time_ms)} />
          <MetaItem label="Model" value={report.provenance.model_id ?? "Deterministic only"} />
          <MetaItem label="Model revision" value={report.provenance.model_revision ?? "—"} />
          <MetaItem label="Prompt revision" value={report.provenance.prompt_revision ?? "—"} />
          <MetaItem label="Tokens in / out" value={`${report.provenance.token_usage.input} / ${report.provenance.token_usage.output}`} />
          <MetaItem label="Recorded cost (USD)" value={String(report.provenance.cost_usd)} />
        </dl>
        {report.provenance.tool_failures.length > 0 ? (
          <JsonDetails value={report.provenance.tool_failures} label="View tool failures" />
        ) : null}
      </details>
    </div>
  );
}

function EvidenceGroup({
  title,
  evidenceIds,
  observations,
  onSelectEvidence,
  counter = false,
}: Readonly<{
  title: string;
  evidenceIds: string[];
  observations: ObservationOut[];
  onSelectEvidence: (evidenceId: string) => void;
  counter?: boolean;
}>) {
  return (
    <div>
      <h3 className="mb-2 text-xs font-semibold uppercase tracking-wide text-slate-400">{title}</h3>
      {evidenceIds.length === 0 ? (
        <p className="rounded-xl border border-dashed border-slate-800 p-3 text-xs text-slate-500">
          {counter ? "No counter-evidence cited." : "No supporting evidence cited."}
        </p>
      ) : (
        <div className="space-y-2">
          {evidenceIds.map((evidenceId) => (
            <EvidenceButton
              key={evidenceId}
              evidenceId={evidenceId}
              summary={observations.find((observation) => observation.evidence_id === evidenceId)?.summary}
              counter={counter}
              onSelect={onSelectEvidence}
            />
          ))}
        </div>
      )}
    </div>
  );
}

function NextCheckCard({ check }: Readonly<{ check: NextCheck }>) {
  return (
    <div className="mt-5 rounded-2xl border border-blue-500/20 bg-blue-500/5 p-4">
      <div className="flex items-center gap-2 text-blue-200">
        <FlaskConical className="size-4" aria-hidden="true" />
        <h3 className="text-xs font-semibold uppercase tracking-wide">Single most useful next check</h3>
      </div>
      <p className="mt-2 text-sm leading-relaxed text-slate-300">{check.query}</p>
      <p className="mt-2 font-mono text-xs text-blue-300">
        {check.tool}{check.service ? ` · ${check.service}` : ""}
      </p>
      <JsonDetails value={check.args} label="View read-only check arguments" />
    </div>
  );
}
