"use client";

import { Check, Edit3, MessageSquareText, ShieldCheck, X } from "lucide-react";
import { useRef, useState, type FormEvent } from "react";

import { useConsole } from "@/components/console-context";
import {
  Badge,
  EmptyState,
  ErrorBanner,
  LoadingBlock,
  SectionHeading,
} from "@/components/ui";
import { asApiError, createReview, updateReview, type ApiError } from "@/lib/api";
import { formatTimestamp, titleCase } from "@/lib/format";
import { nextReviewAttempt, validateReview, type ReviewErrors } from "@/lib/review";
import type {
  IncidentDetail,
  Review,
  ReviewOutcome,
} from "@/lib/types";

interface ReviewPanelProps {
  incident: IncidentDetail;
  reviews: Review[];
  reviewsLoading: boolean;
  reviewsError: ApiError | null;
  onChanged: () => void;
}

export function ReviewPanel({
  incident,
  reviews,
  reviewsLoading,
  reviewsError,
  onChanged,
}: ReviewPanelProps) {
  const { me, meLoading, meError, environments, environmentsError } = useConsole();
  const [editing, setEditing] = useState(false);
  const report = incident.report;
  const latestRevision = Math.max(0, ...incident.report_revisions, report?.revision ?? 0);
  const canReview = me?.role === "commander" && me.permissions.includes("review:write");
  const ownReview = reviews.find(
    (review) => review.reviewer_id === me?.actor && review.report_revision === report?.revision,
  );
  const inventory = environments?.find((item) => item.name === incident.environment)?.services ?? null;
  const isLatest = report ? report.revision === latestRevision : false;

  return (
    <section id="review-panel" className="panel scroll-mt-24 p-5" aria-labelledby="reviews-heading">
      <SectionHeading
        title="Reviews & handover"
        description="Human labels are stored separately from the immutable prediction. A handover note is saved with the selected review outcome."
        action={<MessageSquareText className="size-5 text-slate-500" aria-hidden="true" />}
      />
      <span id="reviews-heading" className="sr-only">Reviews and handover</span>

      {meError ? <div className="mb-4"><ErrorBanner error={meError} title="Reviewer identity is unavailable" compact /></div> : null}
      {environmentsError ? <div className="mb-4"><ErrorBanner error={environmentsError} title="Correction inventory is unavailable" compact /></div> : null}
      {reviewsError ? <div className="mb-4"><ErrorBanner error={reviewsError} title="Reviews could not be loaded" compact /></div> : null}

      {meLoading && !me ? <LoadingBlock label="Loading reviewer permissions…" /> : null}
      {me && !canReview ? (
        <div className="mb-4 rounded-xl border border-slate-800 bg-slate-950/50 p-3 text-xs leading-relaxed text-slate-400">
          <span className="font-semibold text-slate-300">Read-only access.</span> Only commanders with <code>review:write</code> can mutate reviews; you can still read the review history.
        </div>
      ) : null}
      {!report ? (
        <EmptyState
          icon={ShieldCheck}
          title="Reviews open when a report is available"
          description="Polling will enable the review form automatically after the latest report is saved."
        />
      ) : !isLatest ? (
        <div className="mb-4 rounded-xl border border-amber-500/30 bg-amber-500/10 p-3 text-xs leading-relaxed text-amber-100">
          You are viewing historical revision {report.revision}. Select latest revision {latestRevision} to review it; historical reports and hypotheses remain immutable.
        </div>
      ) : canReview ? (
        reviewsLoading && reviews.length === 0 ? (
          <LoadingBlock label="Loading current reviews…" />
        ) : ownReview && !editing ? (
          <div className="mb-5 rounded-2xl border border-emerald-500/25 bg-emerald-500/5 p-4">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div>
                <p className="flex items-center gap-2 text-sm font-semibold text-emerald-200">
                  <Check className="size-4" aria-hidden="true" />
                  You reviewed revision {report.revision}
                </p>
                <p className="mt-1 text-xs text-slate-400">Duplicate submissions are blocked. Edit your original review instead.</p>
              </div>
              <button type="button" className="btn-secondary" onClick={() => setEditing(true)}>
                <Edit3 className="size-4" aria-hidden="true" />
                Edit your review
              </button>
            </div>
          </div>
        ) : (
          <ReviewForm
            key={`${ownReview?.review_id ?? "new"}-${ownReview?.updated_at ?? report.revision}`}
            incidentId={incident.incident_id}
            reportRevision={report.revision}
            latestRevision={latestRevision}
            predictedService={report.suspected_service}
            inventory={inventory}
            existingReview={editing ? ownReview : undefined}
            onCancel={editing ? () => setEditing(false) : undefined}
            onSaved={() => {
              setEditing(false);
              onChanged();
            }}
          />
        )
      ) : null}

      <div className="mt-6 border-t border-slate-800 pt-5">
        <h3 className="text-sm font-semibold text-slate-200">Review history</h3>
        <p className="mt-1 text-xs text-slate-500">Newest first · {reviews.length} stored</p>
        {reviews.length === 0 && !reviewsLoading && !reviewsError ? (
          <EmptyState
            icon={MessageSquareText}
            title="No reviews yet"
            description="Accepted, corrected, and rejected outcomes with handover notes will appear here."
          />
        ) : (
          <ol className="mt-4 space-y-3">
            {[...reviews]
              .sort((left, right) => Date.parse(right.created_at) - Date.parse(left.created_at))
              .map((review) => {
                const ownCurrent = isLatest && canReview && review.reviewer_id === me?.actor && review.report_revision === report?.revision;
                return (
                  <li key={review.review_id}>
                    <article className="rounded-2xl border border-slate-800 bg-slate-950/40 p-4">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <OutcomeBadge outcome={review.outcome} />
                        <span className="text-[11px] text-slate-500">Revision {review.report_revision}</span>
                      </div>
                      <dl className="mt-3 grid gap-3 sm:grid-cols-2">
                        <div>
                          <dt className="text-[10px] uppercase tracking-wide text-slate-500">Reviewer</dt>
                          <dd className="mt-1 text-xs text-slate-300">{review.reviewer_id}</dd>
                        </div>
                        <div>
                          <dt className="text-[10px] uppercase tracking-wide text-slate-500">Human final label (separate)</dt>
                          <dd className="mt-1 text-xs font-medium text-slate-200">{review.final_service_label ?? "No final service label"}</dd>
                        </div>
                        <div>
                          <dt className="text-[10px] uppercase tracking-wide text-slate-500">Created</dt>
                          <dd className="mt-1 text-xs text-slate-400">{formatTimestamp(review.created_at)}</dd>
                        </div>
                        <div>
                          <dt className="text-[10px] uppercase tracking-wide text-slate-500">Updated</dt>
                          <dd className="mt-1 text-xs text-slate-400">{formatTimestamp(review.updated_at)}</dd>
                        </div>
                      </dl>
                      {review.handover_note ? (
                        <div className="mt-3 rounded-xl bg-slate-900/80 p-3">
                          <p className="text-[10px] font-semibold uppercase tracking-wide text-slate-500">Handover note</p>
                          <p className="mt-1 whitespace-pre-wrap text-sm leading-relaxed text-slate-300">{review.handover_note}</p>
                        </div>
                      ) : null}
                      <div className="mt-3 flex flex-wrap items-center justify-between gap-2">
                        <span className="break-all font-mono text-[10px] text-slate-600">{review.review_id}</span>
                        {ownCurrent && !editing ? (
                          <button type="button" className="btn-ghost" onClick={() => setEditing(true)}>
                            <Edit3 className="size-3.5" aria-hidden="true" />
                            Edit original review
                          </button>
                        ) : null}
                      </div>
                    </article>
                  </li>
                );
              })}
          </ol>
        )}
      </div>
    </section>
  );
}

function OutcomeBadge({ outcome }: Readonly<{ outcome: ReviewOutcome }>) {
  const tone = outcome === "accepted" ? "emerald" : outcome === "corrected" ? "cyan" : "rose";
  return <Badge tone={tone}>{titleCase(outcome)}</Badge>;
}

interface ReviewFormProps {
  incidentId: string;
  reportRevision: number;
  latestRevision: number;
  predictedService: string | null;
  inventory: string[] | null;
  existingReview?: Review;
  onCancel?: () => void;
  onSaved: () => void;
}

function ReviewForm({
  incidentId,
  reportRevision,
  latestRevision,
  predictedService,
  inventory,
  existingReview,
  onCancel,
  onSaved,
}: ReviewFormProps) {
  const [outcome, setOutcome] = useState<ReviewOutcome>(
    existingReview?.outcome ?? (predictedService ? "accepted" : "rejected"),
  );
  const [finalLabel, setFinalLabel] = useState(existingReview?.final_service_label ?? "");
  const [handoverNote, setHandoverNote] = useState(existingReview?.handover_note ?? "");
  const [errors, setErrors] = useState<ReviewErrors>({});
  const [submitError, setSubmitError] = useState<ApiError | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const idempotency = useRef<{ fingerprint: string; key: string } | null>(null);

  async function onSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setSubmitError(null);
    const validation = validateReview({
      reportRevision,
      latestRevision,
      outcome,
      predictedService,
      finalServiceLabel: outcome === "corrected" ? finalLabel : null,
      handoverNote,
      inventory,
    });
    if (!validation.valid) {
      setErrors(validation.errors);
      return;
    }

    setErrors({});
    setSubmitting(true);
    try {
      const fingerprint = JSON.stringify([
        incidentId,
        existingReview?.review_id ?? null,
        validation.value,
      ]);
      const attempt = nextReviewAttempt(idempotency.current, fingerprint, () => crypto.randomUUID());
      idempotency.current = attempt;
      if (existingReview) {
        await updateReview(incidentId, existingReview.review_id, {
          outcome: validation.value.outcome,
          final_service_label: validation.value.final_service_label,
          handover_note: validation.value.handover_note,
        }, attempt.key);
      } else {
        await createReview(incidentId, validation.value, attempt.key);
      }
      onSaved();
    } catch (error) {
      setSubmitError(asApiError(error));
    } finally {
      setSubmitting(false);
    }
  }

  const outcomeOptions: { value: ReviewOutcome; label: string; description: string }[] = [
    { value: "accepted", label: "Accept", description: "Store the prediction as the separate final label." },
    { value: "corrected", label: "Correct", description: "Choose a different inventory-valid service." },
    { value: "rejected", label: "Reject", description: "Store no final service label." },
  ];

  return (
    <form onSubmit={onSubmit} noValidate className="mb-5 rounded-2xl border border-slate-700 bg-slate-950/50 p-4" aria-label={existingReview ? "Edit review" : "Create review"}>
      <div className="mb-4 flex items-start justify-between gap-3">
        <div>
          <h3 className="text-sm font-semibold text-slate-100">{existingReview ? "Edit original review" : `Review revision ${reportRevision}`}</h3>
          <p className="mt-1 text-xs leading-relaxed text-slate-500">
            Prediction: <span className="font-medium text-slate-300">{predictedService ?? "None · abstained"}</span>. The original report and hypotheses never change.
          </p>
        </div>
        {onCancel ? (
          <button type="button" className="btn-ghost" onClick={onCancel} aria-label="Cancel review editing">
            <X className="size-4" aria-hidden="true" />
          </button>
        ) : null}
      </div>

      {errors.report_revision ? <p role="alert" className="mb-4 text-xs text-rose-300">{errors.report_revision}</p> : null}

      <fieldset>
        <legend className="label">Outcome</legend>
        <div className="grid gap-2 sm:grid-cols-3">
          {outcomeOptions.map((option) => (
            <label
              key={option.value}
              className={`flex cursor-pointer items-start gap-2 rounded-xl border p-3 transition ${
                outcome === option.value ? "border-cyan-500/60 bg-cyan-500/10" : "border-slate-800 bg-slate-900/50 hover:border-slate-600"
              } ${option.value === "accepted" && !predictedService ? "cursor-not-allowed opacity-50" : ""}`}
            >
              <input
                type="radio"
                name="review-outcome"
                value={option.value}
                checked={outcome === option.value}
                disabled={option.value === "accepted" && !predictedService}
                onChange={() => {
                  setOutcome(option.value);
                  setErrors((previous) => ({ ...previous, outcome: undefined, final_service_label: undefined }));
                }}
                className="mt-1 size-4 shrink-0 accent-cyan-400"
              />
              <span>
                <span className="block text-xs font-semibold text-slate-200">{option.label}</span>
                <span className="mt-1 block text-[11px] leading-relaxed text-slate-500">{option.description}</span>
              </span>
            </label>
          ))}
        </div>
        {errors.outcome ? <p role="alert" className="mt-2 text-xs text-rose-300">{errors.outcome}</p> : null}
      </fieldset>

      {outcome === "corrected" ? (
        <div className="mt-4">
          <label htmlFor="final-service-label" className="label">Corrected service label</label>
          <select
            id="final-service-label"
            className="field"
            value={finalLabel}
            aria-invalid={Boolean(errors.final_service_label)}
            aria-describedby={errors.final_service_label ? "final-label-error" : "final-label-help"}
            onChange={(event) => {
              setFinalLabel(event.target.value);
              setErrors((previous) => ({ ...previous, final_service_label: undefined }));
            }}
          >
            <option value="">Select an inventory service</option>
            {(inventory ?? []).map((service) => (
              <option key={service} value={service} disabled={service === predictedService}>
                {service}{service === predictedService ? " (current prediction)" : ""}
              </option>
            ))}
          </select>
          {errors.final_service_label ? (
            <p id="final-label-error" role="alert" className="mt-2 text-xs text-rose-300">{errors.final_service_label}</p>
          ) : (
            <p id="final-label-help" className="mt-1.5 text-[11px] text-slate-500">Must belong to {`this environment's inventory`} and differ from the prediction.</p>
          )}
        </div>
      ) : (
        <div className="mt-4 rounded-xl border border-slate-800 bg-slate-900/50 p-3 text-xs leading-relaxed text-slate-400">
          {outcome === "accepted" ? (
            <>The stored final label will be <span className="font-semibold text-slate-200">{predictedService}</span>; this request sends <code>final_service_label: null</code>.</>
          ) : (
            <>The stored final label will be <span className="font-semibold text-slate-200">null</span>.</>
          )}
        </div>
      )}

      <div className="mt-4">
        <label htmlFor="handover-note" className="label">Handover note (optional)</label>
        <textarea
          id="handover-note"
          className="field min-h-28 resize-y"
          value={handoverNote}
          onChange={(event) => setHandoverNote(event.target.value)}
          placeholder="What should the next responder know? Include checks already run and open questions."
          aria-describedby="handover-help"
        />
        <p id="handover-help" className="mt-1.5 text-[11px] leading-relaxed text-slate-500">
          Saved with revision {reportRevision}. Choose an outcome to create the review; edit this review later to update its handover.
        </p>
      </div>

      {submitError ? <div className="mt-4"><ErrorBanner error={submitError} title="Review wasn’t saved" compact /></div> : null}

      <div className="mt-4 flex flex-wrap items-center gap-3">
        <button type="submit" className="btn-primary" disabled={submitting}>
          {submitting ? "Saving…" : existingReview ? "Save review edits" : outcome === "accepted" ? "Accept prediction" : outcome === "corrected" ? "Save correction" : "Reject prediction"}
        </button>
        {onCancel ? <button type="button" className="btn-secondary" onClick={onCancel}>Cancel</button> : null}
        <span className="text-[11px] text-slate-500">No remediation action is offered.</span>
      </div>
    </form>
  );
}
