import { useEffect } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { getJSON, postJSON } from "@/api/client";
import { taskKeys } from "@/api/hooks/keys";
import type { QuestionStemSave } from "@/types";
import type { PendingQuestionSave } from "@/lib/questionSaveLocation";

type StemSaveInput = {
  qId: string;
  field: NonNullable<QuestionStemSave["field"]>;
  value: string;
  expectedRevision: number;
  retryOf?: string;
};

export type QuestionFieldSave = QuestionStemSave & { awaitingRefresh: boolean };

function inProgress(save: QuestionStemSave) {
  return save.status === "pending" || save.status === "running";
}

export function useQuestionStemSaves(taskId: string, revision: number | undefined, enabled: boolean) {
  const client = useQueryClient();
  const taskPath = `/tasks/${encodeURIComponent(taskId)}`;
  const queryKey = taskKeys.stemSaves(taskId);
  const saves = useQuery({
    queryKey,
    enabled,
    queryFn: async () => {
      const rows = await getJSON<QuestionStemSave[]>(`${taskPath}/question-stem-saves`);
      if (!Array.isArray(rows)) return [];
      // Completed receipts omit their input. Keep the preview until the task
      // read delivers the matching, atomically published materials.
      const previous = client.getQueryData<QuestionStemSave[]>(queryKey);
      return rows.map(row => {
        if (row.status !== "done" || (row.workflow_revision ?? 0) <= (revision ?? 0)) return row;
        const prior = previous?.find(save => save.id === row.id);
        return prior ? { ...prior, ...row } : row;
      });
    },
    refetchInterval: query => query.state.data?.some(
      save => inProgress(save) || (save.workflow_revision ?? 0) > (revision ?? 0),
    ) ? 1_500 : false,
  });
  const refreshRequired = saves.data?.some(save => (save.workflow_revision ?? 0) > (revision ?? 0));
  useEffect(() => {
    if (refreshRequired) void client.invalidateQueries({ queryKey: taskKeys.detail(taskId) }, { cancelRefetch: false });
  }, [client, refreshRequired, saves.dataUpdatedAt, taskId]);

  const submit = useMutation({
    mutationFn: ({ qId, field, value, expectedRevision, retryOf }: StemSaveInput) =>
      postJSON<QuestionStemSave>(`${taskPath}/problems/${encodeURIComponent(qId)}/${field === "stem" ? "stem-save" : "material-save"}`, {
        ...(field === "stem" ? { stem: value } : { field, value }),
        expected_workflow_revision: expectedRevision, retry_of: retryOf,
      }),
    onSuccess: async response => {
      await client.cancelQueries({ queryKey });
      client.setQueryData<QuestionStemSave[]>(queryKey, rows => [
        ...(rows ?? []).filter(save => save.q_id !== response.q_id || (save.field ?? "stem") !== (response.field ?? "stem")), response,
      ]);
      void client.invalidateQueries({ queryKey });
    },
    onError: () => {
      // A missing response can still mean the server accepted the intent.
      // Resolve from the durable status without launching another request.
      void client.invalidateQueries({ queryKey });
    },
  });
  const pending: PendingQuestionSave[] = (saves.data ?? []).filter(row =>
    inProgress(row) || (row.workflow_revision ?? 0) > (revision ?? 0)
  ).map(row => ({ qId: row.q_id, field: row.field ?? "stem", readingSaved: row.status === "done", receipt: row }));
  if (submit.isPending && !pending.some(row => row.qId === submit.variables.qId && row.field === submit.variables.field)) {
    pending.push({ qId: submit.variables.qId, field: submit.variables.field });
  }
  return {
    forField: (qId: string, field: QuestionStemSave["field"]): QuestionFieldSave | undefined => {
      const save = saves.data?.find(row => row.q_id === qId && (row.field ?? "stem") === field);
      return save && { ...save, awaitingRefresh: (save.workflow_revision ?? 0) > (revision ?? 0) };
    },
    pending, busy: pending.length > 0,
    submitting: submit.isPending ? submit.variables : undefined,
    submit: submit.mutateAsync,
  };
}
