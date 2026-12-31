import { describe, expect, it } from "vitest";

import {
  nextReviewAttempt,
  normalizeHandoverNote,
  validateReview,
  type ReviewValidationInput,
} from "@/lib/review";
import type { ReviewOutcome } from "@/lib/types";

const BASE_REVIEW: ReviewValidationInput = {
  reportRevision: 2,
  latestRevision: 2,
  outcome: "accepted",
  predictedService: "paymentservice",
  finalServiceLabel: null,
  handoverNote: "  Checked traces and metrics.  ",
  inventory: ["checkoutservice", "frontend", "paymentservice"],
};

describe("review outcome validation", () => {
  it("accepts with a null request label and stores a trimmed handover", () => {
    expect(validateReview(BASE_REVIEW)).toEqual({
      valid: true,
      value: {
        report_revision: 2,
        outcome: "accepted",
        final_service_label: null,
        handover_note: "Checked traces and metrics.",
      },
    });
  });

  it("rejects a non-null request label for an accepted review", () => {
    const result = validateReview({ ...BASE_REVIEW, finalServiceLabel: "paymentservice" });
    expect(result.valid).toBe(false);
    if (!result.valid) expect(result.errors.final_service_label).toMatch(/null/);
  });

  it("does not offer acceptance when the report abstained", () => {
    const result = validateReview({ ...BASE_REVIEW, predictedService: null });
    expect(result.valid).toBe(false);
    if (!result.valid) expect(result.errors.outcome).toMatch(/no predicted service/i);
  });

  it("requires an inventory-valid correction different from the prediction", () => {
    expect(
      validateReview({
        ...BASE_REVIEW,
        outcome: "corrected",
        finalServiceLabel: " frontend ",
      }),
    ).toEqual({
      valid: true,
      value: {
        report_revision: 2,
        outcome: "corrected",
        final_service_label: "frontend",
        handover_note: "Checked traces and metrics.",
      },
    });

    const same = validateReview({
      ...BASE_REVIEW,
      outcome: "corrected",
      finalServiceLabel: "paymentservice",
    });
    expect(same.valid).toBe(false);
    if (!same.valid) expect(same.errors.final_service_label).toMatch(/differ/);

    const unknown = validateReview({
      ...BASE_REVIEW,
      outcome: "corrected",
      finalServiceLabel: "not-in-inventory",
    });
    expect(unknown.valid).toBe(false);
    if (!unknown.valid) expect(unknown.errors.final_service_label).toMatch(/inventory/);
  });

  it("requires the service inventory for a correction", () => {
    const result = validateReview({
      ...BASE_REVIEW,
      outcome: "corrected",
      finalServiceLabel: "frontend",
      inventory: null,
    });
    expect(result.valid).toBe(false);
    if (!result.valid) expect(result.errors.final_service_label).toMatch(/not available/);
  });

  it("always normalizes a rejected review to a null final label", () => {
    const result = validateReview({
      ...BASE_REVIEW,
      outcome: "rejected",
      finalServiceLabel: "frontend",
      handoverNote: "   ",
    });
    expect(result).toEqual({
      valid: true,
      value: {
        report_revision: 2,
        outcome: "rejected",
        final_service_label: null,
        handover_note: null,
      },
    });
  });

  it("blocks stale revisions and unknown outcomes", () => {
    const stale = validateReview({ ...BASE_REVIEW, reportRevision: 1 });
    expect(stale.valid).toBe(false);
    if (!stale.valid) expect(stale.errors.report_revision).toMatch(/latest report revision \(2\)/);

    const unknown = validateReview({ ...BASE_REVIEW, outcome: "unknown" as ReviewOutcome });
    expect(unknown.valid).toBe(false);
    if (!unknown.valid) expect(unknown.errors.outcome).toMatch(/accepted, corrected, or rejected/);
  });

  it("normalizes an empty handover to null without changing internal whitespace", () => {
    expect(normalizeHandoverNote("  First line\n  second line  ")).toBe("First line\n  second line");
    expect(normalizeHandoverNote(" \n ")).toBeNull();
  });

  it("reuses a key only for identical retries within one attempt", () => {
    const keys = ["first-a", "b", "second-a"];
    let calls = 0;
    const createKey = () => keys[calls++];
    const firstA = nextReviewAttempt(null, "A", createKey);

    expect(nextReviewAttempt(firstA, "A", createKey)).toBe(firstA);
    const attemptB = nextReviewAttempt(firstA, "B", createKey);
    const secondA = nextReviewAttempt(attemptB, "A", createKey);

    expect(firstA.key).toBe("first-a");
    expect(attemptB.key).toBe("b");
    expect(secondA.key).toBe("second-a");
    expect(calls).toBe(3);
  });
});
