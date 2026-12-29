import type { Task, TaskLite } from "@/types";
import { APIError } from "@/api/client";
import { submissionRecognitionIncomplete } from "@/lib/reviewConfirmation";

const PROCESSING_STATUSES = new Set(["extracting_problems", "parsing_submissions", "grading"]);
const COMPLETED_GRADING_STATUSES = new Set(["graded", "finalized"]);
const REGRADABLE_STATUSES = new Set(["graded", "finalized"]);

/** Manual recovery opens persisted review data; implicit AI organization is retired. */
export function manualReviewDestination(taskId: string, stage: "questions" | "submissions" | "grading", status: string): string {
  const ready = status === "ready_for_review" || (stage === "grading" && status === "manual_review");
  if (!ready) throw new APIError(409, "saved_text_recovery_retired", { detail: { code: "saved_text_recovery_retired" } });
  const destination = stage === "grading" ? "review" : stage;
  return `/tasks/${taskId}/${destination}`;
}

export function isTaskAwaitingGrading(status?: string | null): boolean {
  return status === "submissions_ready" || status === "grading_setup";
}

export function isTaskPaused(status?: string | null): boolean {
  return status === "problems_paused" || status === "submissions_paused" || status === "grading_paused";
}

export function isTaskProcessing(status?: string | null): boolean {
  return Boolean(status && PROCESSING_STATUSES.has(status));
}

export function hasTaskCompletedGrading(status?: string | null): boolean {
  return Boolean(status && COMPLETED_GRADING_STATUSES.has(status));
}

export function canTaskBeRegraded(status?: string | null): boolean {
  return Boolean(status && REGRADABLE_STATUSES.has(status));
}

type TaskDestinationInput = Pick<TaskLite, "task_id" | "status" | "grading_setup_configured"> & Partial<Pick<
  TaskLite,
  | "collection"
  | "last_failed_job_id"
  | "extract_job_id"
  | "parse_job_id"
  | "grading_job_id"
  | "problem_file_name"
  | "submission_file_name"
  | "problem_count"
  | "student_count"
  | "submission_source_summary"
>>;

type TaskReachabilityInput = Partial<TaskDestinationInput> & Partial<Pick<Task, "problem_data">>;

export function getTaskReachableStep(task?: TaskReachabilityInput | null): number {
  if (!task) return 0;
  if (task.collection) return 7;
  switch (task.status) {
    case "draft":
      return (task.problem_count ?? 0) > 0 ? 2 : 1;
    case "extracting_problems":
    case "problems_paused":
      return 1;
    case "problems_ready":
      // Review is advisory. Recognized questions permit uploading responses;
      // grading still applies its own structural and provider readiness checks.
      return task.grading_setup_configured || (task.problem_count ?? Object.keys(task.problem_data ?? {}).length) > 0 ? 3 : 2;
    case "parsing_submissions":
    case "submissions_paused":
      return 3;
    case "submissions_ready":
    case "grading_setup":
      if (submissionRecognitionIncomplete(task)) return 3;
      // Once recognition is complete, both the review surface (step 5) and
      // grading setup (step 6) are valid.  Teachers can move forward after
      // review without an otherwise-disabled stepper target.
      return 5;
    case "grading":
    case "grading_paused":
      return 5;
    case "graded":
      // Grading results are already persisted and safe to analyse before the
      // teacher confirms the release. Publication and artifact generation
      // remain gated by finalization; only the read-only analysis step opens.
      return 7;
    case "finalized":
      return 7;
    case "error":
      // A failed restart stays at the stage that failed even when an older
      // successful generation is still retained for recovery/audit.
      if (task.last_failed_job_id && task.last_failed_job_id === task.extract_job_id) return 1;
      if (task.last_failed_job_id && task.last_failed_job_id === task.parse_job_id) return 3;
      if (task.last_failed_job_id && task.last_failed_job_id === task.grading_job_id) return 5;
      if (task.grading_job_id) return 5;
      if (task.parse_job_id || task.submission_file_name || (task.student_count ?? 0) > 0) return 4;
      if ((task.problem_count ?? 0) > 0) return 3;
      if (task.extract_job_id || task.problem_file_name) return 1;
      return 1;
    default:
      return 0;
  }
}

export function hasTaskReachedStep(task: TaskReachabilityInput | null | undefined, step: number): boolean {
  return getTaskReachableStep(task) >= step;
}

export function getTaskDestination(task: TaskDestinationInput): string {
  const taskRoot = `/tasks/${task.task_id}`;
  if (task.collection) return taskRoot + "/submissions";
  if (isTaskAwaitingGrading(task.status) && submissionRecognitionIncomplete(task)) return `${taskRoot}/submissions/progress`;

  switch (task.status) {
    case "extracting_problems":
    case "problems_paused":
      return `${taskRoot}/problems/progress`;
    case "problems_ready":
      return `${taskRoot}/questions`;
    case "parsing_submissions":
    case "submissions_paused":
      return `${taskRoot}/submissions/progress`;
    case "submissions_ready":
      return `${taskRoot}/submissions`;
    case "grading_setup":
      return getTaskGradingSetupHref(task.task_id);
    case "grading":
    case "grading_paused":
      return `${taskRoot}/grading/progress`;
    case "graded":
      return `${taskRoot}/review`;
    case "finalized":
      return `${taskRoot}/results`;
    case "draft":
      return `${taskRoot}/upload/problems`;
    case "error": {
      const failedJobId = task.last_failed_job_id;

      if (failedJobId && failedJobId === task.grading_job_id) {
        return `${taskRoot}/grading/progress`;
      }
      if (failedJobId && failedJobId === task.parse_job_id) {
        return `${taskRoot}/submissions/progress`;
      }
      if (failedJobId && failedJobId === task.extract_job_id) {
        return `${taskRoot}/problems/progress`;
      }

      // Older task snapshots may not expose last_failed_job_id. Recover to
      // the furthest stage supported by persisted job/file/count evidence.
      if (task.grading_job_id) {
        return `${taskRoot}/grading/progress`;
      }
      if (task.parse_job_id) {
        return `${taskRoot}/submissions/progress`;
      }
      if (task.submission_file_name || (task.student_count ?? 0) > 0) {
        return `${taskRoot}/submissions/upload`;
      }
      if ((task.problem_count ?? 0) > 0) {
        return `${taskRoot}/questions`;
      }
      if (task.extract_job_id || task.problem_file_name) {
        return `${taskRoot}/problems/progress`;
      }
      return `${taskRoot}/upload/problems`;
    }
    default:
      return `${taskRoot}/upload/problems`;
  }
}

export function getTaskGradingSetupHref(taskId: string, returnTo?: string): string {
  const base = `/tasks/${encodeURIComponent(taskId)}/grading-setup`;
  return returnTo ? `${base}?returnTo=${encodeURIComponent(returnTo)}` : base;
}

export function getSafeTaskReturnTo(taskId: string, value?: string | null): string | null {
  if (!value) return null;
  const taskPrefix = `/tasks/${encodeURIComponent(taskId)}/`;
  if (!value.startsWith(taskPrefix) || value.startsWith("//")) return null;
  return value;
}

export function formatTaskTime(
  timestamp: number | undefined,
  includeYear = false,
  locale = "zh-CN",
): string {
  if (!Number.isFinite(timestamp) || !timestamp || timestamp <= 0) {
    return "—";
  }

  return new Intl.DateTimeFormat(locale, {
    ...(includeYear ? { year: "numeric" as const } : {}),
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  }).format(new Date(timestamp * 1000));
}
