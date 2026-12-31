export type Severity = "critical" | "high" | "medium" | "low";
export type IncidentState =
  | "queued"
  | "running"
  | "waiting"
  | "succeeded"
  | "failed"
  | "cancelled";
export type ReportState = "complete" | "partial" | "insufficient_evidence";
export type Source = "metric" | "trace" | "log" | "change";
export type ObservationVerdict = "deviating" | "healthy" | "insufficient" | "context";
export type FailureMode =
  | "connectivity"
  | "saturation"
  | "application_error"
  | "latency"
  | "unknown";
export type Role = "source" | "viewer" | "commander";
export type Permission = "alert:send" | "incident:read" | "incident:manage" | "review:write";
export type ReviewOutcome = "accepted" | "corrected" | "rejected";

export interface Me {
  tenant: string;
  actor: string;
  role: Role;
  permissions: Permission[];
}

export interface Environment {
  name: string;
  services: string[];
  aliases: Record<string, string[]>;
}

export interface IncidentSummary {
  incident_id: string;
  environment: string;
  telemetry_adapter: string;
  fingerprint: string;
  service_hint: string;
  affected_route: string | null;
  severity: Severity;
  state: IncidentState;
  onset_at: string;
  first_abnormal_at: string | null;
  first_seen_at: string;
  last_seen_at: string;
  alert_count: number;
  suspected_service: string | null;
  report_state: ReportState | null;
}

export interface IncidentList {
  incidents: IncidentSummary[];
  total: number;
}

export interface IncidentQueueResult extends IncidentList {
  partial: boolean;
}

export interface ChangeOut {
  service: string | null;
  kind: string;
  at: string;
  summary: string;
  evidence_id: string;
}

export interface ObservationOut {
  evidence_id: string;
  source: Source;
  service: string | null;
  peer: string | null;
  signal: string;
  verdict: ObservationVerdict;
  summary: string;
  observed_at: string;
  sample_size: number;
  partial: boolean;
  redacted: boolean;
}

export interface SampleOut {
  state: "available" | "expired" | "unavailable";
  delivery: "api" | "direct";
  url: string | null;
  url_expires_at: string | null;
}

export interface ObservationDetail extends ObservationOut {
  window_start: string;
  window_end: string;
  first_at: string | null;
  last_at: string | null;
  data: Record<string, unknown>;
  sample: SampleOut | null;
}

export interface ToolCallOut {
  seq: number;
  round: number;
  tool: string;
  reason: string;
  status: "ok" | "error" | "timeout" | "rejected";
  latency_ms: number;
  error_code: string | null;
  message: string | null;
  args: Record<string, unknown>;
  at: string;
}

export interface FaultInterval {
  start: string | null;
  end: string | null;
}

export interface NextCheck {
  tool: string;
  service: string | null;
  query: string;
  args: Record<string, unknown>;
}

export interface Hypothesis {
  rank: number;
  service: string;
  statement: string;
  confidence_band: "low" | "medium" | "high";
  fault_interval: FaultInterval;
  evidence_ids: string[];
  counter_evidence_ids: string[];
  alternative_or_missing_check: string;
}

export interface ScoredService {
  service: string;
  score: number;
  earliness: number;
  path_coverage: number;
  corroboration: number;
  counter_evidence: number;
  first: string | null;
  failure_mode: FailureMode;
  propagated_from: string | null;
  sources: Source[];
}

export interface Provenance {
  wall_time_ms: number;
  tool_failures: { tool: string; code: string }[];
  model_id: string | null;
  model_revision: string | null;
  prompt_revision: string | null;
  token_usage: { input: number; output: number };
  cost_usd: string | number;
}

export interface ReportOut {
  incident_id: string;
  revision: number;
  created_at: string;
  state: ReportState;
  suspected_service: string | null;
  failure_mode: FailureMode | null;
  hypothesis: string;
  fault_interval: FaultInterval;
  evidence_ids: string[];
  counter_evidence_ids: string[];
  alternatives: string[];
  next_check: NextCheck | null;
  failed_sources: string[];
  cut_short: "time_budget" | "model_unavailable" | "repeated_failures" | null;
  warnings: string[];
  data_as_of: string | null;
  hypotheses: Hypothesis[];
  candidates: ScoredService[];
  provenance: Provenance;
  action_permitted: false;
}

export interface IncidentDetail extends IncidentSummary {
  window_seconds: number;
  event_sequence: number;
  recent_changes: ChangeOut[];
  report: ReportOut | null;
  report_revisions: number[];
  observations: ObservationOut[];
  tool_calls: ToolCallOut[];
}

export interface EventOut {
  id: string;
  schema_revision: number;
  sequence: number;
  type: string;
  actor: string;
  trace_id: string;
  payload: Record<string, unknown>;
  created_at: string;
}

export interface Events {
  events: EventOut[];
}

export interface Review {
  review_id: string;
  incident_id: string;
  report_revision: number;
  reviewer_id: string;
  outcome: ReviewOutcome;
  final_service_label: string | null;
  handover_note: string | null;
  created_at: string;
  updated_at: string;
}

export interface Reviews {
  reviews: Review[];
}

export interface ReviewInput {
  report_revision: number;
  outcome: ReviewOutcome;
  final_service_label: string | null;
  handover_note: string | null;
}

export type ReviewEditInput = Omit<ReviewInput, "report_revision">;
