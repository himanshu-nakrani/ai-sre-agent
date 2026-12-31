import type {
  FailureMode,
  IncidentDetail,
  IncidentState,
  ObservationOut,
  ReportState,
} from "@/lib/types";

export const REPLAY_KINDS = ["paymentFailure", "paymentUnreachable"] as const;
export type ReplayKind = (typeof REPLAY_KINDS)[number];

export interface ReplaySnapshot {
  incidentId: string;
  environment: string;
  telemetryAdapter: string;
  affectedRoute: string | null;
  investigationState: IncidentState;
  reportState: ReportState | null;
  reportRevision: number | null;
  firstAbnormalAt: string | null;
  dataAsOf: string | null;
  suspectedService: string | null;
  failureMode: FailureMode | null;
  hypothesis: string;
  evidence: ObservationOut[];
}

export interface ReplayCase {
  kind: ReplayKind;
  snapshot: ReplaySnapshot;
}

export type ReplayColumns = Record<ReplayKind, ReplayCase | null>;

export interface ResolvedReplayColumns {
  columns: ReplayColumns;
  errors: Partial<Record<ReplayKind, unknown>>;
}

export const REPLAY_LABELS: Record<ReplayKind, string> = {
  paymentFailure: "paymentFailure",
  paymentUnreachable: "paymentUnreachable",
};

export const REPLAY_EXPECTED_MODES: Record<ReplayKind, FailureMode> = {
  paymentFailure: "application_error",
  paymentUnreachable: "connectivity",
};

export const REPLAY_CAVEATS: Record<ReplayKind, string> = {
  paymentFailure:
    "The distinguishing evidence is a matching payment server span: Payment received the call and then errored. Checkout surfacing the error does not make checkout the origin.",
  paymentUnreachable:
    "Missing server spans alone are inconclusive under incomplete tracing. This assessment rests on the positive client-side connection failure and destination mismatch, not on absent spans alone.",
};

export function toReplaySnapshot(incident: IncidentDetail, kind: ReplayKind): ReplaySnapshot {
  if (incident.telemetry_adapter !== "replay") {
    throw new Error(
      `Incident ${incident.incident_id} uses ${incident.telemetry_adapter} telemetry, not the replay adapter.`,
    );
  }

  const report = incident.report;
  if (!report) {
    throw new Error(`Incident ${incident.incident_id} has no saved report for replay verification.`);
  }

  const expectedMode = REPLAY_EXPECTED_MODES[kind];
  if (report.failure_mode !== expectedMode) {
    throw new Error(
      `Incident ${incident.incident_id} has failure mode ${report.failure_mode ?? "none"}; ${kind} requires ${expectedMode}.`,
    );
  }

  const suspectedService = report.suspected_service?.trim() || null;
  const affectedRoute = incident.affected_route?.trim() || null;
  const hasPaymentService = suspectedService !== null && /payment/i.test(suspectedService);
  const hasPaymentPath = affectedRoute !== null && /payment/i.test(affectedRoute);
  if (!hasPaymentService && !hasPaymentPath) {
    throw new Error(`Incident ${incident.incident_id} has no payment service or path for ${kind}.`);
  }

  const citedIds = new Set([...report.evidence_ids, ...report.counter_evidence_ids]);
  if (citedIds.size === 0) {
    throw new Error(`Incident ${incident.incident_id} has no cited supporting or counter observations.`);
  }
  const evidence = incident.observations.filter((observation) => citedIds.has(observation.evidence_id));
  if (evidence.length === 0) {
    throw new Error(`Incident ${incident.incident_id} has no available observations for its citations.`);
  }

  return {
    incidentId: incident.incident_id,
    environment: incident.environment,
    telemetryAdapter: incident.telemetry_adapter,
    affectedRoute,
    investigationState: incident.state,
    reportState: report.state,
    reportRevision: report.revision,
    firstAbnormalAt: incident.first_abnormal_at,
    dataAsOf: report.data_as_of ?? report.created_at,
    suspectedService,
    failureMode: report.failure_mode,
    hypothesis: report.hypothesis,
    evidence,
  };
}

export async function resolveReplayColumns(
  incidents: Record<ReplayKind, Promise<IncidentDetail>>,
): Promise<ResolvedReplayColumns> {
  const settled = await Promise.allSettled(REPLAY_KINDS.map((kind) => incidents[kind]));
  const columns: ReplayColumns = { paymentFailure: null, paymentUnreachable: null };
  const errors: Partial<Record<ReplayKind, unknown>> = {};

  for (let index = 0; index < REPLAY_KINDS.length; index += 1) {
    const kind = REPLAY_KINDS[index];
    const result = settled[index];
    if (result.status === "rejected") {
      errors[kind] = result.reason;
      continue;
    }
    try {
      columns[kind] = { kind, snapshot: toReplaySnapshot(result.value, kind) };
    } catch (error) {
      errors[kind] = error;
    }
  }

  return { columns, errors };
}
