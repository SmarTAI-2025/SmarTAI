import { useEffect, useRef, useState } from "react";
import { useUpdateProblem } from "@/api/hooks/tasks";
import { questionReviewBlocked, questionReviewBlockers, type ReviewBlocker } from "@/lib/reviewConfirmation";
import type { PreparationIssue, ProblemInfo } from "@/types";

/** Share the revision between edits and sequential review confirmations. */
export function useQuestionReview(taskId: string, workflowRevision: number | undefined, locale: string) {
  const updateProblem = useUpdateProblem();
  const latestRevision = useRef(workflowRevision);
  const taskRef = useRef(taskId);
  const inFlight = useRef(false);
  const [blocked, setBlocked] = useState<ReviewBlocker[]>([]);
  const [confirmingProblem, setConfirmingProblem] = useState<ProblemInfo | null>(null);
  const [failure, setFailure] = useState<{ problem: ProblemInfo; completed: number; error: unknown } | null>(null);

  useEffect(() => {
    if (taskRef.current !== taskId) {
      taskRef.current = taskId;
      latestRevision.current = workflowRevision;
      setFailure(null);
    } else if (workflowRevision !== undefined && (latestRevision.current === undefined || workflowRevision > latestRevision.current)) {
      latestRevision.current = workflowRevision;
    }
  }, [taskId, workflowRevision]);

  function recordRevision(revision: number) {
    if (taskRef.current === taskId) latestRevision.current = Math.max(latestRevision.current ?? 0, revision);
  }

  async function confirm(problems: ProblemInfo[], fields?: PreparationIssue["field"][]) {
    if (inFlight.current || updateProblem.isPending) return false;
    const blockers: ProblemInfo[] = [];
    inFlight.current = true;
    setBlocked([]);
    setFailure(null);
    let completed = 0;
    let expectedWorkflowRevision = latestRevision.current;
    try {
      for (const problem of problems) {
        // Local validation only affects this question. A failed write still
        // interrupts the revision chain shared by all subsequent writes.
        if (questionReviewBlocked(problem)) {
          blockers.push(problem);
          continue;
        }
        setConfirmingProblem(problem);
        try {
          const response = await updateProblem.mutateAsync({
            taskId, qId: problem.q_id,
            expectedWorkflowRevision,
            review_status: "confirmed",
            ...(fields ? { review_fields: fields } : {}),
          });
          recordRevision(response.workflow_revision);
          expectedWorkflowRevision = response.workflow_revision;
          completed += 1;
        } catch (error) {
          setFailure({ problem, completed, error });
          return false;
        }
      }
      if (blockers.length) setBlocked(questionReviewBlockers(blockers, taskId, locale));
      return blockers.length === 0;
    } finally {
      inFlight.current = false;
      setConfirmingProblem(null);
    }
  }

  return { updateProblem, latestRevision, recordRevision, confirming: confirmingProblem !== null, confirmingProblem, confirm, failure, blocked, clearBlocked: () => setBlocked([]) };
}
