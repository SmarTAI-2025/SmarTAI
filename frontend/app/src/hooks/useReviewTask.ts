import { putJSON } from "@/api/client";
import { useParams } from "react-router-dom";
import { useTask, useUpdateStudentAnswer } from "@/api/hooks/tasks";
import { base, useCollection } from "@/components/tasks/CollectionContext";

/** Student views already have their own authorized data, never request a teacher task. */
export function useReviewTask(options?: Parameters<typeof useTask>[1]) {
  const route = useParams();
  const collection = useCollection();
  const batchTask = useTask(collection ? undefined : route.taskId, options);
  return {
    collection,
    taskQuery: collection?.taskQuery ?? batchTask,
    taskId: collection?.taskId ?? route.taskId,
    studentId: collection?.row?.id ?? route.studentId,
    questionId: collection?.focus ?? route.questionId,
  };
}

export function usePersistAnswer() {
  const collection = useCollection();
  const answerMutation = useUpdateStudentAnswer();
  return async function persistAnswer(input: Parameters<typeof answerMutation.mutateAsync>[0], batch = false) {
    if (!collection) return answerMutation.mutateAsync(input);
    const row = collection.work.rows[0];
    if (!collection.student || !row?.can_edit || row.id !== input.studentId) throw new Error("locked");
    const saved = await putJSON<Awaited<ReturnType<typeof answerMutation.mutateAsync>>>(
      base + collection.taskId + "/answers/" + encodeURIComponent(input.qId), {
        revision: input.expectedWorkflowRevision,
        content: input.content ?? row.answers.find(a => a.q_id === input.qId)?.content ?? "",
      });
    if (!batch) await collection.refresh();
    return saved;
  };
}
