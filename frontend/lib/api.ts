import { compareIncidents } from "@/lib/format";
import type {
  Environment,
  EventOut,
  Events,
  IncidentDetail,
  IncidentList,
  IncidentQueueResult,
  IncidentState,
  IncidentSummary,
  Me,
  ObservationDetail,
  Review,
  ReviewEditInput,
  ReviewInput,
  Reviews,
} from "@/lib/types";

const API_ROOT = "/api/backend/v1";
const PAGE_SIZE = 200;
const EVENT_PAGE_SIZE = 500;

export interface FieldProblem {
  field: string;
  problem: string;
}

interface ErrorEnvelope {
  error?: {
    code?: string;
    message?: string;
    details?: FieldProblem[];
  };
  correlation_id?: string;
}

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly correlationId: string;
  readonly details: FieldProblem[];

  constructor(
    status: number,
    code: string,
    message: string,
    correlationId: string,
    details: FieldProblem[] = [],
  ) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.correlationId = correlationId;
    this.details = details;
  }
}

interface ApiRequestOptions {
  method?: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  body?: unknown;
  idempotencyKey?: string;
  signal?: AbortSignal;
}

export async function apiFetch<T>(path: string, options: ApiRequestOptions = {}): Promise<T> {
  const correlationId = crypto.randomUUID();
  const headers = new Headers({
    Accept: "application/json",
    "X-Correlation-ID": correlationId,
  });

  if (options.body !== undefined) headers.set("Content-Type", "application/json");
  if (options.idempotencyKey) headers.set("Idempotency-Key", options.idempotencyKey);

  let response: Response;
  try {
    response = await fetch(`${API_ROOT}${path}`, {
      method: options.method ?? "GET",
      headers,
      body: options.body === undefined ? undefined : JSON.stringify(options.body),
      cache: "no-store",
      signal: options.signal,
    });
  } catch (error) {
    if (error instanceof Error && error.name === "AbortError") throw error;
    throw new ApiError(
      0,
      "network_error",
      "The console could not reach the incident API. Polling will retry automatically.",
      correlationId,
    );
  }

  if (response.status === 401 && typeof window !== "undefined") {
    window.location.replace("/login");
  }

  const text = await response.text();
  let payload: unknown = null;
  if (text) {
    try {
      payload = JSON.parse(text);
    } catch {
      payload = null;
    }
  }

  if (!response.ok) {
    const envelope = payload as ErrorEnvelope | null;
    throw new ApiError(
      response.status,
      envelope?.error?.code ?? `http_${response.status}`,
      envelope?.error?.message ?? `The request failed with status ${response.status}.`,
      envelope?.correlation_id ?? response.headers.get("X-Correlation-ID") ?? correlationId,
      envelope?.error?.details ?? [],
    );
  }

  if (payload === null && text) {
    throw new ApiError(
      response.status,
      "invalid_response",
      "The incident API returned an unreadable response.",
      response.headers.get("X-Correlation-ID") ?? correlationId,
    );
  }

  return payload as T;
}

export function asApiError(error: unknown): ApiError {
  if (error instanceof ApiError) return error;
  return new ApiError(
    0,
    "unexpected_error",
    error instanceof Error ? error.message : "An unexpected console error occurred.",
    "unavailable",
  );
}

export function getMe(signal?: AbortSignal): Promise<Me> {
  return apiFetch<Me>("/me", { signal });
}

export async function getEnvironments(signal?: AbortSignal): Promise<Environment[]> {
  const result = await apiFetch<{ environments: Environment[] }>("/environments", { signal });
  return result.environments;
}

export interface IncidentFilters {
  states?: IncidentState[];
  environment?: string;
  limit?: number;
  offset?: number;
}

export function getIncidents(filters: IncidentFilters = {}, signal?: AbortSignal): Promise<IncidentList> {
  const query = new URLSearchParams();
  for (const state of filters.states ?? []) query.append("state", state);
  if (filters.environment) query.set("environment", filters.environment);
  query.set("limit", String(filters.limit ?? PAGE_SIZE));
  query.set("offset", String(filters.offset ?? 0));
  return apiFetch<IncidentList>(`/incidents?${query}`, { signal });
}

export async function getIncidentQueue(
  filters: IncidentFilters,
  signal?: AbortSignal,
): Promise<IncidentQueueResult> {
  const first = await getIncidents(filters, signal);
  const byId = new Map<string, IncidentSummary>();
  for (const incident of first.incidents) byId.set(incident.incident_id, incident);

  for (let offset = PAGE_SIZE; offset < first.total; offset += PAGE_SIZE) {
    if (offset > 100_000) break;
    const page = await getIncidents({ ...filters, offset }, signal);
    if (page.incidents.length === 0) break;
    for (const incident of page.incidents) byId.set(incident.incident_id, incident);
  }

  const incidents = Array.from(byId.values()).sort(compareIncidents);
  return {
    incidents,
    total: first.total,
    partial: incidents.length < first.total,
  };
}

export function getIncident(
  incidentId: string,
  revision?: number,
  signal?: AbortSignal,
): Promise<IncidentDetail> {
  const query = revision === undefined ? "" : `?revision=${revision}`;
  return apiFetch<IncidentDetail>(`/incidents/${encodeURIComponent(incidentId)}${query}`, { signal });
}

export function getObservation(
  incidentId: string,
  evidenceId: string,
  signal?: AbortSignal,
): Promise<ObservationDetail> {
  return apiFetch<ObservationDetail>(
    `/incidents/${encodeURIComponent(incidentId)}/observations/${encodeURIComponent(evidenceId)}`,
    { signal },
  );
}

export async function getEvents(
  incidentId: string,
  afterSequence = 0,
  signal?: AbortSignal,
): Promise<EventOut[]> {
  const query = new URLSearchParams({
    after_sequence: String(afterSequence),
    limit: String(EVENT_PAGE_SIZE),
  });
  const result = await apiFetch<Events>(
    `/incidents/${encodeURIComponent(incidentId)}/events?${query}`,
    { signal },
  );
  return result.events;
}

export async function getReviews(incidentId: string, signal?: AbortSignal): Promise<Review[]> {
  const result = await apiFetch<Reviews>(`/incidents/${encodeURIComponent(incidentId)}/reviews`, {
    signal,
  });
  return result.reviews;
}

export function createReview(
  incidentId: string,
  review: ReviewInput,
  idempotencyKey: string,
  signal?: AbortSignal,
): Promise<Review> {
  return apiFetch<Review>(`/incidents/${encodeURIComponent(incidentId)}/reviews`, {
    method: "POST",
    body: review,
    idempotencyKey,
    signal,
  });
}

export async function updateReview(
  incidentId: string,
  reviewId: string,
  review: ReviewEditInput,
  signal?: AbortSignal,
): Promise<Review> {
  const fingerprint = JSON.stringify([
    reviewId,
    review.outcome,
    review.final_service_label,
    review.handover_note,
  ]);
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(fingerprint));
  const idempotencyKey = Array.from(new Uint8Array(digest), (byte) =>
    byte.toString(16).padStart(2, "0"),
  ).join("");

  return apiFetch<Review>(
    `/incidents/${encodeURIComponent(incidentId)}/reviews/${encodeURIComponent(reviewId)}`,
    { method: "PUT", body: review, idempotencyKey, signal },
  );
}
