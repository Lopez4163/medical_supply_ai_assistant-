"use client";

import { zodResolver } from "@hookform/resolvers/zod";
import { useCallback, useRef, useState } from "react";
import { useForm, useWatch } from "react-hook-form";
import { z } from "zod";

import {
  ApiClientError,
  reconcileSupport,
  reviewSupport,
  submitSupport,
  type SupportInquiryPublic,
  type SupportReviewPublic,
  type SupportReviewRequest,
} from "@/lib/api/client";

const supportSchema = z
  .object({
    conversation_context: z.string().trim().max(2000),
    email: z.string(),
    first_name: z.string(),
    last_name: z.string(),
    opt_in: z.boolean().refine((value) => value, {
      error: "Choose to create a synthetic support inquiry",
    }),
    phone: z.string(),
    reuse_contact: z.boolean(),
    subject: z.string().trim().min(1, "Enter a subject").max(200),
    summary: z.string().trim().min(1, "Enter a short summary").max(2000),
  })
  .superRefine((value, context) => {
    if (value.reuse_contact) return;
    const firstName = value.first_name.trim();
    const lastName = value.last_name.trim();
    const email = value.email.trim();
    const phone = value.phone.trim();
    if (!firstName) {
      context.addIssue({ code: "custom", message: "Enter your first name", path: ["first_name"] });
    } else if (firstName.length > 80) {
      context.addIssue({ code: "custom", message: "First name is too long", path: ["first_name"] });
    }
    if (!lastName) {
      context.addIssue({ code: "custom", message: "Enter your last name", path: ["last_name"] });
    } else if (lastName.length > 80) {
      context.addIssue({ code: "custom", message: "Last name is too long", path: ["last_name"] });
    }
    if (email && !z.string().email().safeParse(email).success) {
      context.addIssue({ code: "custom", message: "Enter a valid email address", path: ["email"] });
    }
    if (phone.length > 40) {
      context.addIssue({ code: "custom", message: "Phone number is too long", path: ["phone"] });
    }
    if (!email && !phone) {
      context.addIssue({
        code: "custom",
        message: "Provide an email address or phone number",
        path: ["email"],
      });
    }
  });

type SupportFormValues = z.infer<typeof supportSchema>;

type SupportReviewState = {
  request: SupportReviewRequest;
  response: SupportReviewPublic;
};

type SupportInquiryProps = {
  description: string;
  title: string;
};

function isDefiniteFailure(error: unknown): boolean {
  return error instanceof ApiClientError && [400, 401, 403, 404, 409, 422].includes(error.status);
}

function errorMessage(error: unknown): string {
  if (error instanceof ApiClientError && error.status === 409) {
    return "This support review is invalid or expired. Review it again.";
  }
  if (error instanceof ApiClientError && [401, 403].includes(error.status)) {
    return "Your guest session is no longer valid. Refresh to start a new session.";
  }
  if (error instanceof ApiClientError && error.status === 422) {
    return "The support inquiry needs attention. Check the details and review again.";
  }
  return "We could not confirm the support inquiry. No inquiry has been assumed.";
}

export function SupportInquiry({ description, title }: SupportInquiryProps) {
  const [stage, setStage] = useState<"intro" | "form" | "review" | "success">("intro");
  const [review, setReview] = useState<SupportReviewState | null>(null);
  const [submission, setSubmission] = useState<SupportInquiryPublic | null>(null);
  const [operationId, setOperationId] = useState<string | null>(null);
  const [confirmed, setConfirmed] = useState(false);
  const [isReviewing, setReviewing] = useState(false);
  const [isSubmitting, setSubmitting] = useState(false);
  const [isReconciling, setReconciling] = useState(false);
  const [uncertain, setUncertain] = useState(false);
  const [canRetrySubmission, setCanRetrySubmission] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const reviewRequestId = useRef(0);
  const form = useForm<SupportFormValues>({
    defaultValues: {
      conversation_context: "",
      email: "",
      first_name: "",
      last_name: "",
      opt_in: false,
      phone: "",
      reuse_contact: false,
      subject: "",
      summary: "",
    },
    resolver: zodResolver(supportSchema),
  });
  const reuseContact = useWatch({ control: form.control, name: "reuse_contact" });

  function cancel() {
    reviewRequestId.current += 1;
    setStage("intro");
    setReview(null);
    setConfirmed(false);
    setOperationId(null);
    setUncertain(false);
    setCanRetrySubmission(false);
    setError(null);
  }

  const requestReview = useCallback(async (values: SupportFormValues) => {
    const requestId = reviewRequestId.current + 1;
    reviewRequestId.current = requestId;
    setError(null);
    setReviewing(true);
    const request: SupportReviewRequest = {
      contact: values.reuse_contact
        ? null
        : {
            email: values.email || null,
            first_name: values.first_name,
            last_name: values.last_name,
            phone: values.phone || null,
          },
      conversation_context: values.conversation_context || null,
      opt_in: true,
      reuse_contact: values.reuse_contact,
      subject: values.subject,
      summary: values.summary,
    };
    try {
      const response = await reviewSupport(request);
      if (reviewRequestId.current !== requestId) return;
      setReview({ request, response });
      setConfirmed(false);
      setOperationId(null);
      setUncertain(false);
      setCanRetrySubmission(false);
      setStage("review");
    } catch (reviewError) {
      if (reviewRequestId.current !== requestId) return;
      setError(errorMessage(reviewError));
    } finally {
      if (reviewRequestId.current === requestId) setReviewing(false);
    }
  }, []);

  async function submit() {
    if (!review || !confirmed) return;
    const nextOperationId = operationId ?? crypto.randomUUID();
    setOperationId(nextOperationId);
    setError(null);
    setSubmitting(true);
    try {
      const result = await submitSupport({
        confirmation: true,
        operation_id: nextOperationId,
        review_token: review.response.review_token,
      });
      setSubmission(result);
      setStage("success");
    } catch (submissionError) {
      if (isDefiniteFailure(submissionError)) {
        if (submissionError instanceof ApiClientError && submissionError.status === 409) {
          setReview(null);
          setConfirmed(false);
          setOperationId(null);
          setStage("form");
        }
        setError(errorMessage(submissionError));
      } else {
        setUncertain(true);
        setCanRetrySubmission(false);
        setError(errorMessage(submissionError));
      }
    } finally {
      setSubmitting(false);
    }
  }

  async function reconcile() {
    if (!operationId) return;
    setError(null);
    setReconciling(true);
    try {
      const result = await reconcileSupport(operationId);
      setSubmission(result);
      setUncertain(false);
      setCanRetrySubmission(false);
      setStage("success");
    } catch (reconcileError) {
      if (reconcileError instanceof ApiClientError && reconcileError.status === 404) {
        setCanRetrySubmission(true);
        setError(
          "The inquiry has not been confirmed yet. You may retry safely with the same confirmation.",
        );
      } else {
        setError(errorMessage(reconcileError));
      }
    } finally {
      setReconciling(false);
    }
  }

  if (stage === "success" && submission) {
    return (
      <section
        aria-label="Support inquiry submitted"
        className="rounded-md border border-emerald-200 bg-emerald-50 p-3"
      >
        <h3 className="font-medium text-emerald-950">Synthetic support inquiry recorded</h3>
        <p className="mt-1 text-sm text-emerald-900">Reference: {submission.reference}</p>
        <p className="mt-1 text-sm text-emerald-900">{submission.message}</p>
        <p className="mt-2 text-sm text-emerald-900">
          This demonstration does not notify real staff or promise a response.
        </p>
        <button className="mt-3 underline" onClick={cancel} type="button">
          Close
        </button>
      </section>
    );
  }

  if (stage === "review" && review) {
    const reconciliationRequired = uncertain && !canRetrySubmission;
    const controlsLocked = isSubmitting || isReconciling || reconciliationRequired;
    return (
      <section
        aria-label="Review support inquiry"
        className="rounded-md border border-slate-200 p-3"
      >
        <h3 className="font-medium text-slate-900">Review support inquiry</h3>
        <p className="mt-2 text-sm font-medium">{review.response.subject}</p>
        <p className="mt-1 text-sm text-slate-700">{review.response.summary}</p>
        <p className="mt-3 text-sm text-slate-600">{review.response.disclosure}</p>
        <label className="mt-3 flex gap-2 text-sm">
          <input
            checked={confirmed}
            onChange={(event) => setConfirmed(event.target.checked)}
            type="checkbox"
          />{" "}
          I confirm this synthetic support inquiry.
        </label>
        {error ? (
          <p className="mt-3 text-sm text-red-800" role="alert">
            {error}
          </p>
        ) : null}
        <div className="mt-3 flex flex-wrap gap-3">
          <button
            className="rounded bg-sky-700 px-3 py-2 text-sm font-medium text-white disabled:bg-slate-300"
            disabled={!confirmed || controlsLocked || uncertain}
            onClick={() => void submit()}
            type="button"
          >
            {isSubmitting ? "Submitting…" : "Confirm support inquiry"}
          </button>
          <button
            className="rounded border border-slate-300 px-3 py-2 text-sm"
            disabled={controlsLocked}
            onClick={() => {
              setStage("form");
              setConfirmed(false);
              setOperationId(null);
              setUncertain(false);
              setCanRetrySubmission(false);
            }}
            type="button"
          >
            Edit inquiry
          </button>
          <button
            className="rounded border border-slate-300 px-3 py-2 text-sm"
            disabled={controlsLocked}
            onClick={cancel}
            type="button"
          >
            Cancel
          </button>
        </div>
        {uncertain ? (
          <div className="mt-3">
            <button
              className="underline"
              disabled={isSubmitting || isReconciling}
              onClick={() => void reconcile()}
              type="button"
            >
              {isReconciling ? "Checking inquiry…" : "Check inquiry status"}
            </button>
            {canRetrySubmission ? (
              <button
                className="ml-3 underline"
                disabled={isSubmitting || isReconciling}
                onClick={() => void submit()}
                type="button"
              >
                Retry inquiry safely
              </button>
            ) : null}
          </div>
        ) : null}
      </section>
    );
  }

  if (stage === "form") {
    return (
      <form
        aria-label="Support inquiry form"
        className="space-y-3"
        onSubmit={(event) => {
          void form.handleSubmit((values) => requestReview(values))(event);
        }}
      >
        <h3 className="font-medium text-slate-900">{title}</h3>
        <p className="text-sm text-slate-700">{description}</p>
        <label className="flex gap-2 text-sm">
          <input type="checkbox" {...form.register("opt_in")} /> I want to create a synthetic
          support inquiry.
        </label>
        {form.formState.errors.opt_in ? (
          <p className="text-sm text-red-800" role="alert">
            {form.formState.errors.opt_in.message}
          </p>
        ) : null}
        <label className="flex gap-2 text-sm">
          <input type="checkbox" {...form.register("reuse_contact")} /> Reuse contact details
          previously submitted in this same guest session.
        </label>
        {reuseContact ? (
          <p className="text-sm text-slate-600">
            Reuse is allowed only if this guest session has prior submitted contact details.
          </p>
        ) : (
          <>
            <label className="block text-sm">
              First name
              <input
                aria-describedby={
                  form.formState.errors.first_name ? "support-first-name-error" : undefined
                }
                className="mt-1 block w-full rounded border p-2"
                {...form.register("first_name")}
              />
            </label>
            <label className="block text-sm">
              Last name
              <input
                aria-describedby={
                  form.formState.errors.last_name ? "support-last-name-error" : undefined
                }
                className="mt-1 block w-full rounded border p-2"
                {...form.register("last_name")}
              />
            </label>
            <label className="block text-sm">
              Email
              <input
                aria-describedby={form.formState.errors.email ? "support-email-error" : undefined}
                className="mt-1 block w-full rounded border p-2"
                type="email"
                {...form.register("email")}
              />
            </label>
            <label className="block text-sm">
              Phone
              <input
                aria-describedby={form.formState.errors.phone ? "support-phone-error" : undefined}
                className="mt-1 block w-full rounded border p-2"
                type="tel"
                {...form.register("phone")}
              />
            </label>
          </>
        )}
        {form.formState.errors.first_name ? (
          <p id="support-first-name-error" className="text-sm text-red-800" role="alert">
            {form.formState.errors.first_name.message}
          </p>
        ) : null}
        {form.formState.errors.last_name ? (
          <p id="support-last-name-error" className="text-sm text-red-800" role="alert">
            {form.formState.errors.last_name.message}
          </p>
        ) : null}
        {form.formState.errors.email ? (
          <p id="support-email-error" className="text-sm text-red-800" role="alert">
            {form.formState.errors.email.message}
          </p>
        ) : null}
        {form.formState.errors.phone ? (
          <p id="support-phone-error" className="text-sm text-red-800" role="alert">
            {form.formState.errors.phone.message}
          </p>
        ) : null}
        <label className="block text-sm">
          Subject
          <input
            aria-describedby={form.formState.errors.subject ? "support-subject-error" : undefined}
            className="mt-1 block w-full rounded border p-2"
            {...form.register("subject")}
          />
        </label>
        {form.formState.errors.subject ? (
          <p id="support-subject-error" className="text-sm text-red-800" role="alert">
            {form.formState.errors.subject.message}
          </p>
        ) : null}
        <label className="block text-sm">
          Summary
          <textarea
            aria-describedby={form.formState.errors.summary ? "support-summary-error" : undefined}
            className="mt-1 block w-full rounded border p-2"
            rows={3}
            {...form.register("summary")}
          />
        </label>
        {form.formState.errors.summary ? (
          <p id="support-summary-error" className="text-sm text-red-800" role="alert">
            {form.formState.errors.summary.message}
          </p>
        ) : null}
        <label className="block text-sm">
          Optional conversation context
          <textarea
            aria-describedby={
              form.formState.errors.conversation_context ? "support-context-error" : undefined
            }
            className="mt-1 block w-full rounded border p-2"
            rows={2}
            {...form.register("conversation_context")}
          />
        </label>
        {form.formState.errors.conversation_context ? (
          <p id="support-context-error" className="text-sm text-red-800" role="alert">
            {form.formState.errors.conversation_context.message}
          </p>
        ) : null}
        {error ? (
          <p className="text-sm text-red-800" role="alert">
            {error}
          </p>
        ) : null}
        <div className="flex gap-3">
          <button
            className="rounded bg-sky-700 px-3 py-2 text-sm font-medium text-white disabled:bg-slate-300"
            disabled={isReviewing}
            type="submit"
          >
            {isReviewing ? "Reviewing…" : "Review inquiry"}
          </button>
          <button
            className="rounded border border-slate-300 px-3 py-2 text-sm"
            onClick={cancel}
            type="button"
          >
            Cancel
          </button>
        </div>
      </form>
    );
  }

  return (
    <section className="rounded-md border border-slate-200 p-3">
      <p className="font-medium text-slate-800">{title}</p>
      <p className="mt-1 text-sm text-slate-700">{description}</p>
      <button
        className="mt-3 rounded border border-sky-700 px-3 py-2 text-sm font-medium text-sky-800"
        onClick={() => setStage("form")}
        type="button"
      >
        Start support inquiry
      </button>
    </section>
  );
}
