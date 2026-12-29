import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import * as tasksApi from "@/api/tasks";
import type { UploadOptions } from "@/api/client";
import type {
  Task,
  TaskHistoryQuery,
  TaskFinalizationResponse,
  TaskMetadataPatch,
  TaskMutationResponse,
  TaskResultResponse,
  TaskStateSnapshot,
  TaskStatus,
} from "@/types";
import { tagKeys, taskKeys } from "./keys";

const ACTIVE_TASK_STATUSES = new Set<TaskStatus>([
  "extracting_problems",
  "parsing_submissions",
  "grading",
]);

export function usePreparedQuestionSources(enabled: boolean) {
  return useQuery({ queryKey: [...taskKeys.all, "prepared-question-sources"], queryFn: tasksApi.listPreparedQuestionSources, enabled });
}

export function useTasks() {
  return useQuery({
    queryKey: taskKeys.list(),
    queryFn: tasksApi.listTasks,
    refetchInterval: (query) => {
      const tasks = query.state.data;
      if (!tasks) {
        return false;
      }
      return Object.values(tasks).some((task) => ACTIVE_TASK_STATUSES.has(task.status))
        ? 3_000
        : false;
    },
  });
}

export function taskHistoryOptions(query: TaskHistoryQuery) {
  return {
    queryKey: taskKeys.history(historyQueryKey(query)),
    queryFn: () => tasksApi.listTaskHistory(query),
  };
}

export function useTaskHistory(query: TaskHistoryQuery, enabled = true) {
  return useQuery({
    ...taskHistoryOptions(query),
    enabled,
    placeholderData: (previous) => previous,
    refetchInterval: (historyQuery) => {
      const data = historyQuery.state.data;
      return data?.items?.some((task) => ACTIVE_TASK_STATUSES.has(task.status)) ? 3_000 : false;
    },
  });
}

export function useTask(taskId?: string, options: { pollAICompletion?: boolean; pollLinkedQuestions?: boolean; refetchOnMount?: boolean | "always" } = {}) {
  const queryClient = useQueryClient();
  return useQuery({
    queryKey: taskKeys.detail(taskId ?? ""),
    queryFn: async () => {
      const incoming = await tasksApi.getTask(taskId as string);
      const current = queryClient.getQueryData<Task>(taskKeys.detail(taskId ?? ""));
      return current && current.workflow_revision > incoming.workflow_revision ? current : incoming;
    },
    enabled: Boolean(taskId),
    refetchOnMount: options.refetchOnMount,
    refetchInterval: (query) => {
      if (options.pollAICompletion && query.state.data?.ai_completion_job_id) return 1_500;
      return options.pollLinkedQuestions && query.state.data?.linked_questions_locked === false ? 5_000 : false;
    },
  });
}

export function useTaskState(taskId?: string, options: { refetchInterval?: number | false; enabled?: boolean } = {}) {
  return useQuery({
    queryKey: taskKeys.state(taskId ?? ""),
    queryFn: () => tasksApi.getTaskState(taskId as string),
    enabled: Boolean(taskId) && (options.enabled ?? true),
    refetchInterval: options.refetchInterval,
  });
}

export function useTaskResult(taskId?: string, options: { enabled?: boolean; live?: boolean } = {}) {
  return useQuery({
    queryKey: taskKeys.result(taskId ?? ""),
    refetchInterval: options.live ? 3000 : false,
    queryFn: () => tasksApi.getTaskResult(taskId as string),
    enabled: Boolean(taskId) && (options.enabled ?? true),
  });
}

export function useTaskFinalization(taskId?: string, options: { enabled?: boolean; live?: boolean } = {}) {
  const queryClient = useQueryClient();
  const queryKey = taskKeys.finalization(taskId ?? "");
  return useQuery({
    queryKey,
    queryFn: async () => {
      const latest = await tasksApi.getTaskFinalization(taskId as string);
      const previous = queryClient.getQueryData<TaskFinalizationResponse>(queryKey);
      if (options.live && taskId && previous) {
        // Downloads poll the summary. Fetch the index and score details only when their inputs change.
        if (previous.final_result_version !== latest.final_result_version
          || previous.available_result_versions !== latest.available_result_versions
          || previous.final_result_dirty !== latest.final_result_dirty) {
          void queryClient.invalidateQueries({ queryKey: taskKeys.artifacts(taskId) });
        }
        if (previous.collection_ready_count !== latest.collection_ready_count) {
          void queryClient.invalidateQueries({ queryKey: taskKeys.result(taskId), exact: true });
        }
      }
      return latest;
    },
    enabled: Boolean(taskId) && (options.enabled ?? true),
    refetchInterval: (query) => {
      const status = query.state.data?.source_cleanup?.status;
      return options.live || status === "pending" || status === "retrying" ? 3_000 : false;
    },
  });
}

export function useTaskResultArtifacts(taskId?: string) {
  return useQuery({
    queryKey: taskKeys.artifacts(taskId ?? ""),
    queryFn: () => tasksApi.getTaskResultArtifacts(taskId as string),
    enabled: Boolean(taskId),
  });
}

export function useGenerateTaskResultArtifacts() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ taskId, expectedWorkflowRevision }: { taskId: string; expectedWorkflowRevision: number }) =>
      tasksApi.generateTaskResultArtifacts(taskId, expectedWorkflowRevision),
    onSuccess: (data, variables) => {
      queryClient.setQueryData(taskKeys.artifacts(variables.taskId), data.artifacts);
      queryClient.setQueryData(taskKeys.finalization(variables.taskId), data);
      queryClient.setQueryData<Task>(taskKeys.detail(variables.taskId), (current) => (
        current
          ? { ...current, status: data.task_status, workflow_revision: data.workflow_revision }
          : current
      ));
      return invalidateTask(queryClient, variables.taskId);
    },
  });
}

export function useDeleteTaskResultArtifact() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ taskId, version }: { taskId: string; version: number }) =>
      tasksApi.deleteTaskResultArtifact(taskId, version),
    onSuccess: (data, { taskId }) => {
      queryClient.setQueryData(taskKeys.artifacts(taskId), data);
    },
  });
}

export function useTeacherComments(taskId?: string) {
  return useQuery({
    queryKey: taskKeys.comments(taskId ?? ""),
    queryFn: () => tasksApi.listTeacherComments(taskId as string),
    enabled: Boolean(taskId),
  });
}

export function useCreateTask() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: tasksApi.createTask,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: taskKeys.all });
    },
  });
}

export function useUpdateTask() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ taskId, patch, name }: { taskId: string; patch?: TaskMetadataPatch; name?: string | null }) =>
      tasksApi.updateTask(taskId, patch ?? { name }),
    onError: (_error, { taskId }) => {
      queryClient.invalidateQueries({ queryKey: taskKeys.all });
      queryClient.invalidateQueries({ queryKey: taskKeys.detail(taskId) });
    },
    onSuccess: (task) => {
      queryClient.invalidateQueries({ queryKey: taskKeys.all });
      queryClient.invalidateQueries({ queryKey: tagKeys.all });
      // The update endpoint returns TaskLite while the detail cache stores a
      // full Task. Let the invalidation refetch instead of replacing detail
      // data and accidentally dropping problem_data/student_data.
      queryClient.invalidateQueries({ queryKey: taskKeys.detail(task.task_id) });
    },
  });
}

export function useInterpretTaskHistoryQuery(history?: () => string[]) {
  return useMutation({
    mutationFn: (query: string) => tasksApi.interpretTaskHistoryQuery(query, history?.()),
  });
}

export function useDeleteTask() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: tasksApi.deleteTask,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: taskKeys.all });
    },
  });
}

export function useExtractProblems() {
  return useTaskUploadMutation((taskId, file, options) => tasksApi.extractProblems(taskId, file, options));
}

// A start receipt can arrive well before the next /state poll. Only a
// snapshot of this same live job can supply its progress or file outcomes.
export function cacheStartedJob(
  client: ReturnType<typeof useQueryClient>,
  taskId: string,
  data: TaskMutationResponse,
  status: "extracting_problems" | "parsing_submissions" | "grading",
) {
  if (data.status !== "started" && data.status !== "already_running") return;
  const jobId = data.job_id ?? null;
  const [jobKey, operation] = ({
    extracting_problems: ["extract_job_id", "question_preparation"],
    parsing_submissions: ["parse_job_id", "submission_recognition"],
    grading: ["grading_job_id", "grading"],
  } as const)[status];
  const patch = {
    status, [jobKey]: jobId, last_failed_job_id: null, error: null, progress_percent: null, eta_seconds: null,
    ...(status === "parsing_submissions" ? { submission_sources: undefined, submission_source_summary: undefined } : {}),
  };
  function keep(current: TaskStateSnapshot) {
    return (data.workflow_revision !== undefined && current.workflow_revision > data.workflow_revision)
      || (jobId !== null && current.status === status && current[jobKey] === jobId);
  }
  client.setQueryData<Task>(taskKeys.detail(taskId), current =>
    !current || keep(current) ? current : { ...current, ...patch });
  client.setQueryData<TaskStateSnapshot>(taskKeys.state(taskId), current =>
    !current || keep(current) ? current : {
      ...current, ...patch, progress: null, active_operation_status: null, queue_reason: null,
      // Stop controls require the job ID and revision from the same receipt.
      active_job_id: data.workflow_revision === undefined ? null : jobId,
      workflow_revision: data.workflow_revision ?? current.workflow_revision,
      active_operation: operation,
    });
}

export function useParseSubmissions(networkMode: "online" | "always" = "online") {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: tasksApi.parseSubmissions,
    networkMode,
    onSuccess: (data, variables) => {
      cacheStartedJob(queryClient, variables.taskId, data, "parsing_submissions");
      return invalidateTask(queryClient, variables.taskId);
    },
  });
}

export function useAddTaskStudent() {
  const queryClient = useQueryClient();
  return useMutation({ mutationFn: tasksApi.addTaskStudent,
    onSuccess: (_data, variables) => invalidateTask(queryClient, variables.taskId) });
}

export function useDeleteTaskStudent() {
  const queryClient = useQueryClient();
  return useMutation({ mutationFn: tasksApi.deleteTaskStudent,
    onSuccess: (_data, variables) => invalidateTask(queryClient, variables.taskId) });
}

export function useManuallyCompleteSubmissionRecognition() {
  const queryClient = useQueryClient();
  return useMutation({ mutationFn: tasksApi.manuallyCompleteSubmissionRecognition,
    onSuccess: (_data, variables) => invalidateTask(queryClient, variables.taskId) });
}

export function useRetrySubmissionRecognition() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: tasksApi.retrySubmissionRecognition,
    onSuccess: (data, variables) => {
      cacheStartedJob(queryClient, variables.taskId, data, "parsing_submissions");
      return invalidateTask(queryClient, variables.taskId);
    },
  });
}

export function useRetryQuestionPreparation() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: tasksApi.retryQuestionPreparation,
    onSuccess: (data, variables) => {
      cacheStartedJob(queryClient, variables.taskId, data, "extracting_problems");
      return invalidateTask(queryClient, variables.taskId);
    },
  });
}

export function useManuallyCompleteQuestionPreparation() {
  const queryClient = useQueryClient();
  return useMutation({ mutationFn: tasksApi.manuallyCompleteQuestionPreparation,
    onSuccess: (_data, variables) => invalidateTask(queryClient, variables.taskId) });
}

export function useUploadReference() {
  return useTaskUploadMutation((taskId, file, options) => tasksApi.uploadReference(taskId, file, options));
}

export function useUploadTestCases() {
  return useTaskUploadMutation((taskId, file, options) => tasksApi.uploadTestCases(taskId, file, options));
}

export function useStartGrading(jobScope?: readonly (string | null | undefined)[]) {
  const queryClient = useQueryClient();

  return useMutation({
    mutationKey: ["startGrading", ...(jobScope ?? [])],
    mutationFn: ({ taskId, ...options }: { taskId: string } & Parameters<typeof tasksApi.startGrading>[1]) =>
      tasksApi.startGrading(taskId, options),
    onSuccess: (data, variables) => {
      cacheStartedJob(queryClient, variables.taskId, data, "grading");
      return invalidateTask(queryClient, variables.taskId);
    },
  });
}

export function useAddTaskQuestion() {
  const client = useQueryClient();
  return useMutation({ mutationFn: tasksApi.addTaskQuestion, onSuccess: (_data, input) => invalidateTask(client, input.taskId) });
}
export function useDeleteTaskQuestion() {
  const client = useQueryClient();
  return useMutation({ mutationFn: tasksApi.deleteTaskQuestion, onSuccess: (_data, input) => invalidateTask(client, input.taskId) });
}

export function useUpdateQuestionProvider() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: tasksApi.updateQuestionProvider,
    onSuccess: (data, variables) => {
      queryClient.setQueryData<Task>(taskKeys.detail(variables.taskId), current =>
        !current || current.workflow_revision > data.workflow_revision ? current : { ...current, ...data });
    },
  });
}

export function useUpdateProblem() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ taskId, qId, expectedWorkflowRevision, ...patch }: {
      taskId: string;
      qId: string;
      number?: string;
      type?: string;
      stem?: string;
      criterion?: string;
      programming_scoring?: import("@/types").ProgrammingScoringPolicy;
      alternative_rule_edits?: Record<string, string>;
      max_score?: number;
      review_status?: "needs_review" | "edited" | "confirmed";
      review_fields?: import("@/types").PreparationIssue["field"][];
      reference_answer?: string | null;
      solution_code?: string | null;
      test_cases?: import("@/types").TestCase[] | null;
      test_case_origins?: (number | null)[];
      expectedWorkflowRevision?: number;
    }) => tasksApi.updateProblem(taskId, qId, {
      ...patch,
      expected_workflow_revision: expectedWorkflowRevision,
    }),
    onSuccess: (data, variables) => {
      // Publish the server's acknowledged issues and review state together.
      queryClient.setQueryData<Task>(taskKeys.detail(variables.taskId), current => {
        if (!current || current.workflow_revision > data.workflow_revision) return current;
        return { ...current, workflow_revision: data.workflow_revision,
          problem_data: { ...current.problem_data, [variables.qId]: data.problem } };
      });
      // The mutation already publishes its new fields and revision atomically.
      // Slow background reads must not block sequential review confirmations.
      void invalidateTask(queryClient, variables.taskId);
    },
  });
}

export function useUpdateStudentAnswer() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({
      taskId,
      studentId,
      qId,
      answerId,
      targetQId,
      expectedWorkflowRevision,
      content,
      flag,
      reviewStatus,
    }: {
      taskId: string;
      studentId: string;
      qId: string;
      answerId?: string;
      targetQId?: string;
      expectedWorkflowRevision?: number;
      content?: string;
      flag?: string[];
      reviewStatus?: "pending" | "confirmed";
    }) => tasksApi.updateStudentAnswer(taskId, studentId, qId, {
      answer_id: answerId,
      target_q_id: targetQId,
      expected_workflow_revision: expectedWorkflowRevision,
      content,
      flag,
      review_status: reviewStatus,
    }),
    onSuccess: (data, variables) => {
      queryClient.setQueryData<Task>(taskKeys.detail(variables.taskId), (current) => {
        const student = current?.student_data[variables.studentId];
        if (!current || !student) return current;
        const answers = [...student.stu_ans];
        if (current.workflow_revision > data.workflow_revision) return current;
        const answerIndex = answers.findIndex((answer) => variables.answerId ? answer.answer_id === variables.answerId : answer.q_id === variables.qId);
        if (answerIndex >= 0) answers[answerIndex] = data.answer;
        else answers.push(data.answer);
        return {
          ...current,
          workflow_revision: data.workflow_revision,
          student_data: {
            ...current.student_data,
            [variables.studentId]: { ...student, stu_ans: data.answers ?? answers },
          },
        };
      });
      // The mutation already publishes its new fields and revision atomically.
      // Slow background reads must not block sequential review confirmations.
      void invalidateTask(queryClient, variables.taskId);
    },
  });
}

export function useUpdateStudentIdentity() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({
      taskId,
      currentStudentId,
      expectedWorkflowRevision,
      studentId,
      studentName,
    }: {
      taskId: string;
      currentStudentId: string;
      expectedWorkflowRevision: number;
      studentId: string;
      studentName: string;
    }) => tasksApi.updateStudentIdentity(taskId, currentStudentId, {
      expected_workflow_revision: expectedWorkflowRevision,
      student_id: studentId,
      student_name: studentName,
    }),
    onSuccess: (data, variables) => {
      queryClient.setQueryData<Task>(taskKeys.detail(variables.taskId), (current) => {
        if (!current || current.workflow_revision > data.workflow_revision) return current;
        const studentData = { ...current.student_data };
        delete studentData[data.previous_student_id];
        studentData[data.student.stu_id] = data.student;
        return {
          ...current,
          student_data: studentData,
          workflow_revision: data.workflow_revision,
        };
      });
      // The mutation already publishes its new fields and revision atomically.
      // Slow background reads must not block sequential review confirmations.
      void invalidateTask(queryClient, variables.taskId);
    },
  });
}

export function useUpdateCorrectionReview() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({
      taskId,
      studentId,
      qId,
      ...input
    }: {
      taskId: string;
      studentId: string;
      qId: string;
      expected_workflow_revision: number;
      teacher_score: number;
      teacher_comment: string;
      confirm: boolean;
    }) => tasksApi.updateCorrectionReview(taskId, studentId, qId, input),
    onSuccess: (data, variables) => {
      const detail = queryClient.getQueryData<Task>(taskKeys.detail(variables.taskId));
      const finalization = queryClient.getQueryData<TaskFinalizationResponse>(taskKeys.finalization(variables.taskId));
      if (data.workflow_revision < Math.max(detail?.workflow_revision ?? 0, finalization?.workflow_revision ?? 0)) {
        // A newer edit or confirmation is already visible. Refresh from the
        // server so another cell's late response cannot replace that version.
        void invalidateTask(queryClient, variables.taskId);
        return;
      }
      const resultKey = taskKeys.result(variables.taskId);
      const resultReadPending = queryClient.getQueryState(resultKey)?.fetchStatus === "fetching";
      // The result GET has no revision. Retire a read started before this
      // receipt, then refresh it after applying the teacher's changes.
      if (resultReadPending) void queryClient.cancelQueries({ queryKey: resultKey, exact: true });
      queryClient.setQueryData<Task>(taskKeys.detail(variables.taskId), (current) =>
        current ? { ...current, status: "graded", workflow_revision: data.workflow_revision } : current,
      );
      queryClient.setQueryData<TaskResultResponse>(resultKey, (current) => {
        if (!current?.results) return current;
        return {
          ...current,
          results: current.results.map((student) => student.student_id === variables.studentId
            ? {
                ...student,
                // Reviewing changes teacher fields, not the immutable AI vote.
                // Keep the result endpoint's concise evidence presentation.
                corrections: student.corrections.map((correction) => correction.q_id === variables.qId ? {
                  ...data.correction, steps: correction.steps, expert_results: correction.expert_results,
                } : correction),
              }
            : student),
        };
      });
      if (data.correction.review_status === "confirmed") {
        queryClient.setQueryData<TaskFinalizationResponse>(taskKeys.finalization(variables.taskId), (current) => {
          if (!current) return current;
          const remainingReviews = current.remaining_reviews.filter((review) => (
            review.student_id !== variables.studentId || review.q_id !== variables.qId
          ));
          const newlyConfirmedCount = current.remaining_reviews.length - remainingReviews.length;
          return {
            ...current,
            task_status: "graded",
            workflow_revision: data.workflow_revision,
            ready_for_confirmation: remainingReviews.length === 0,
            confirmed_required_count: Math.min(
              current.required_review_count,
              current.confirmed_required_count + newlyConfirmedCount,
            ),
            remaining_review_count: remainingReviews.length,
            remaining_reviews: remainingReviews,
            final_result_dirty: current.final_result_version > 0 || current.final_result_dirty,
            analysis_status: current.analysis_status === "ready" ? "stale" : current.analysis_status,
          };
        });
      }
      queryClient.invalidateQueries({ queryKey: taskKeys.list() });
      queryClient.invalidateQueries({ queryKey: taskKeys.detail(variables.taskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.state(variables.taskId) });
      if (resultReadPending) void queryClient.invalidateQueries({ queryKey: resultKey, exact: true });
      queryClient.invalidateQueries({ queryKey: taskKeys.comments(variables.taskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.finalization(variables.taskId) });
    },
  });
}

function useTaskUploadMutation(
  uploadFn: (taskId: string, file: File, options?: UploadOptions) => ReturnType<typeof tasksApi.extractProblems>,
) {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ taskId, file, onProgress }: { taskId: string; file: File; onProgress?: UploadOptions["onProgress"] }) =>
      uploadFn(taskId, file, { onProgress }),
    onSuccess: (_data, variables) => {
      return invalidateTask(queryClient, variables.taskId);
    },
  });
}

function invalidateTask(queryClient: ReturnType<typeof useQueryClient>, taskId: string) {
  // Do not resolve a mutation while the next editor still sees its old revision.
  // One invalidation per matching query. The task prefix already includes
  // detail, state, results and artifacts.
  return queryClient.invalidateQueries({
    queryKey: taskKeys.all,
    predicate: ({ queryKey }) => queryKey[1] === "list" || queryKey[1] === "history" || queryKey[2] === taskId,
  });
}

function historyQueryKey(query: TaskHistoryQuery): string {
  return JSON.stringify({
    page: query.page,
    page_size: query.page_size,
    q: query.q ?? "",
    semester_id: query.semester_id ?? "",
    course_id: query.course_id ?? "",
    tag_ids: [...(query.tag_ids ?? [])].sort(),
    statuses: [...(query.statuses ?? [])].sort(),
    unfinished: Boolean(query.unfinished),
    needs_attention: Boolean(query.needs_attention),
    sort: query.sort,
  });
}
