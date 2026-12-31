import type { ReviewInput, ReviewOutcome } from "@/lib/types";

export interface ReviewValidationInput {
  reportRevision: number;
  latestRevision: number;
  outcome: ReviewOutcome;
  predictedService: string | null;
  finalServiceLabel: string | null;
  handoverNote: string;
  inventory: string[] | null;
}

export type ReviewField =
  | "report_revision"
  | "outcome"
  | "final_service_label"
  | "handover_note";
export type ReviewErrors = Partial<Record<ReviewField, string>>;

export type ReviewValidation =
  | { valid: true; value: ReviewInput }
  | { valid: false; errors: ReviewErrors };

const OUTCOMES: Record<ReviewOutcome, true> = {
  accepted: true,
  corrected: true,
  rejected: true,
};

export function normalizeHandoverNote(note: string): string | null {
  const trimmed = note.trim();
  return trimmed.length > 0 ? trimmed : null;
}

export interface ReviewAttempt {
  fingerprint: string;
  key: string;
}

export function nextReviewAttempt(
  current: ReviewAttempt | null,
  fingerprint: string,
  createKey: () => string,
): ReviewAttempt {
  if (current?.fingerprint === fingerprint) return current;
  return { fingerprint, key: createKey() };
}

export function validateReview(input: ReviewValidationInput): ReviewValidation {
  const errors: ReviewErrors = {};

  if (!Number.isInteger(input.reportRevision) || input.reportRevision < 1) {
    errors.report_revision = "A valid report revision is required.";
  } else if (input.reportRevision !== input.latestRevision) {
    errors.report_revision = `Reviews can only be saved for the latest report revision (${input.latestRevision}).`;
  }

  if (!Object.hasOwn(OUTCOMES, input.outcome)) {
    errors.outcome = "Choose accepted, corrected, or rejected.";
    return { valid: false, errors };
  }

  const requestedLabel = input.finalServiceLabel?.trim() ?? "";
  let storedRequestLabel: string | null = null;

  if (input.outcome === "accepted") {
    if (!input.predictedService) {
      errors.outcome = "There is no predicted service to accept.";
    }
    if (input.finalServiceLabel !== null && requestedLabel.length > 0) {
      errors.final_service_label = "Accepted reviews must send a null final service label.";
    }
  }

  if (input.outcome === "corrected") {
    if (!requestedLabel) {
      errors.final_service_label = "Choose the corrected service label.";
    } else if (input.inventory === null) {
      errors.final_service_label = "The service inventory is not available yet.";
    } else if (!input.inventory.includes(requestedLabel)) {
      errors.final_service_label = "The corrected label must exist in this environment's inventory.";
    } else if (requestedLabel === input.predictedService) {
      errors.final_service_label = "A correction must differ from the predicted service.";
    } else {
      storedRequestLabel = requestedLabel;
    }
  }

  // Rejected reviews never carry a service label, even if a previous form value remains in state.
  if (input.outcome === "rejected") storedRequestLabel = null;

  if (Object.keys(errors).length > 0) return { valid: false, errors };

  return {
    valid: true,
    value: {
      report_revision: input.reportRevision,
      outcome: input.outcome,
      final_service_label: storedRequestLabel,
      handover_note: normalizeHandoverNote(input.handoverNote),
    },
  };
}
