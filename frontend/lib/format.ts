import type { IncidentSummary, SampleOut, ScoredService, Severity } from "@/lib/types";

const SEVERITY_RANK: Record<Severity, number> = {
  critical: 0,
  high: 1,
  medium: 2,
  low: 3,
};

const TIMESTAMP_FORMATTER = new Intl.DateTimeFormat("en-US", {
  dateStyle: "medium",
  timeStyle: "medium",
  timeZone: "UTC",
});

export function compareIncidents(left: IncidentSummary, right: IncidentSummary): number {
  const severity = SEVERITY_RANK[left.severity] - SEVERITY_RANK[right.severity];
  if (severity !== 0) return severity;

  const age = Date.parse(left.first_seen_at) - Date.parse(right.first_seen_at);
  if (age !== 0) return age;

  return left.incident_id.localeCompare(right.incident_id);
}

export function formatTimestamp(value: string | null | undefined): string {
  if (!value) return "—";
  return `${TIMESTAMP_FORMATTER.format(new Date(value))} UTC`;
}

export function formatRelativeTime(value: string, now = Date.now()): string {
  const deltaSeconds = Math.round((Date.parse(value) - now) / 1000);
  const future = deltaSeconds > 0;
  const absolute = Math.abs(deltaSeconds);

  let formatted: string;
  if (absolute < 45) formatted = "just now";
  else if (absolute < 3600) formatted = `${Math.round(absolute / 60)}m`;
  else if (absolute < 86400) formatted = `${Math.round(absolute / 3600)}h`;
  else formatted = `${Math.round(absolute / 86400)}d`;

  if (formatted === "just now") return formatted;
  return future ? `in ${formatted}` : `${formatted} ago`;
}

export function formatDuration(milliseconds: number): string {
  if (milliseconds < 1000) return `${Math.round(milliseconds)} ms`;
  const seconds = milliseconds / 1000;
  return `${seconds.toFixed(seconds < 10 ? 1 : 0)} s`;
}

export function formatScore(value: number): string {
  return value.toFixed(3);
}

export function titleCase(value: string): string {
  const words = value.replaceAll("_", " ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}

export function isSampleExpired(sample: SampleOut | null, now = Date.now()): boolean {
  if (!sample || sample.state === "unavailable") return false;
  if (sample.state === "expired") return true;
  return sample.url_expires_at !== null && Date.parse(sample.url_expires_at) <= now;
}

export const SCORE_WEIGHTS = {
  earliness: 0.2,
  path_coverage: 0.3,
  corroboration: 0.3,
  counter_evidence: -0.2,
} as const;

export function scoreContributions(candidate: ScoredService) {
  return {
    earliness: candidate.earliness * SCORE_WEIGHTS.earliness,
    path_coverage: candidate.path_coverage * SCORE_WEIGHTS.path_coverage,
    corroboration: candidate.corroboration * SCORE_WEIGHTS.corroboration,
    counter_evidence: candidate.counter_evidence * SCORE_WEIGHTS.counter_evidence,
  };
}

export function sampleHref(sample: SampleOut | null): string | null {
  if (!sample?.url) return null;
  if (sample.delivery === "direct") return sample.url;
  if (sample.delivery !== "api") return null;
  const parsed = new URL(sample.url, "http://api.internal");
  return `/api/backend${parsed.pathname}${parsed.search}`;
}
