"use client";

import { useCallback, useState } from "react";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import {
  ApiClientError,
  addQuoteLine,
  deleteQuoteLine,
  getDraftQuote,
  updateQuoteLine,
  type AddQuoteLineRequest,
  type DeleteQuoteLineRequest,
  type DraftQuotePublic,
  type UpdateQuoteLineRequest,
} from "@/lib/api/client";
import { queryKeys } from "@/lib/query/query-keys";

type DraftOperation =
  | { kind: "add"; request: AddQuoteLineRequest }
  | { kind: "update"; lineId: string; request: UpdateQuoteLineRequest }
  | { kind: "remove"; lineId: string; request: DeleteQuoteLineRequest };

function isDefiniteFailure(error: unknown): boolean {
  return error instanceof ApiClientError && [400, 401, 403, 404, 409, 422].includes(error.status);
}

export function useDraftQuote(conversationId: string) {
  const queryClient = useQueryClient();
  const key = queryKeys.draftQuote(conversationId);
  const [retryOperation, setRetryOperation] = useState<DraftOperation | null>(null);
  const [isReconciling, setReconciling] = useState(false);
  const [canRetryOperation, setCanRetryOperation] = useState(false);
  const draftQuery = useQuery({
    queryKey: key,
    queryFn: ({ signal }) => getDraftQuote(signal),
  });
  const refreshDraft = useCallback(async () => {
    // Reconciliation must start after the write outcome. Cancelling the query prevents an older
    // in-flight read from being reused or replacing newer authoritative draft data.
    await queryClient.cancelQueries({ queryKey: key });
    return queryClient.fetchQuery({
      queryKey: key,
      queryFn: ({ signal }) => getDraftQuote(signal),
    });
  }, [key, queryClient]);
  const reconcileDraft = useCallback(async () => {
    setCanRetryOperation(false);
    setReconciling(true);
    try {
      await refreshDraft();
      setCanRetryOperation(true);
    } catch {
      // The retained operation remains the only safe action until a later recheck succeeds.
    } finally {
      setReconciling(false);
    }
  }, [refreshDraft]);
  const mutation = useMutation({
    mutationFn: async (operation: DraftOperation): Promise<DraftQuotePublic> => {
      switch (operation.kind) {
        case "add":
          return addQuoteLine(operation.request);
        case "update":
          return updateQuoteLine(operation.lineId, operation.request);
        case "remove":
          return deleteQuoteLine(operation.lineId, operation.request);
      }
    },
    onSuccess: async (draft) => {
      setRetryOperation(null);
      setCanRetryOperation(false);
      queryClient.setQueryData(key, { draft });
      await refreshDraft();
    },
    onError: async (error, operation) => {
      if (error instanceof ApiClientError && error.status === 409) {
        setReconciling(true);
        try {
          await refreshDraft();
        } finally {
          setReconciling(false);
        }
        setRetryOperation(null);
        setCanRetryOperation(false);
        return;
      }
      if (isDefiniteFailure(error)) {
        setRetryOperation(null);
        setCanRetryOperation(false);
        return;
      }

      // A network failure might have committed. Refresh authoritative state before offering the
      // same idempotent operation for retry.
      setRetryOperation(operation);
      await reconcileDraft();
    },
  });
  const expectedVersion = draftQuery.data?.draft?.version ?? 0;
  const addLine = useCallback(
    (sku: string, quantity: number) => {
      if (draftQuery.isPending || !draftQuery.data || isReconciling) return;
      mutation.mutate({
        kind: "add",
        request: {
          expected_version: expectedVersion,
          operation_id: crypto.randomUUID(),
          quantity,
          sku,
        },
      });
    },
    [draftQuery.data, draftQuery.isPending, expectedVersion, isReconciling, mutation],
  );
  const updateLine = useCallback(
    (lineId: string, quantity: number) => {
      if (!draftQuery.data || isReconciling) return;
      mutation.mutate({
        kind: "update",
        lineId,
        request: {
          expected_version: expectedVersion,
          mode: "replace",
          operation_id: crypto.randomUUID(),
          quantity,
        },
      });
    },
    [draftQuery.data, expectedVersion, isReconciling, mutation],
  );
  const removeLine = useCallback(
    (lineId: string) => {
      if (!draftQuery.data || isReconciling) return;
      mutation.mutate({
        kind: "remove",
        lineId,
        request: { expected_version: expectedVersion, operation_id: crypto.randomUUID() },
      });
    },
    [draftQuery.data, expectedVersion, isReconciling, mutation],
  );
  const retryLastOperation = useCallback(() => {
    if (!retryOperation || isReconciling) return;
    if (!canRetryOperation) {
      void reconcileDraft();
      return;
    }
    mutation.mutate(retryOperation);
  }, [canRetryOperation, isReconciling, mutation, reconcileDraft, retryOperation]);

  return {
    addLine,
    draft: draftQuery.data?.draft ?? null,
    draftQuery,
    error: mutation.error,
    canRetryOperation,
    isPending:
      draftQuery.isPending || mutation.isPending || isReconciling || Boolean(retryOperation),
    isReconciling,
    refreshDraft,
    removeLine,
    retryLastOperation,
    retryOperation,
    updateLine,
  };
}

export type DraftQuoteController = ReturnType<typeof useDraftQuote>;
