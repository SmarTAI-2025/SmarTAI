import { postSubmissionUpload, type SubmissionTransfer } from "./submissionTransfer";
import { frontierTaskRequestGeneration } from "@/lib/frontierSession";
import { runGroundedAsk } from "./analytics";
import { deleteJSON, getBlob, getJSON, postJSON, postMultipart, putJSON, type UploadOptions, type AuthAwareRequestConfig } from "./client";
import type {
  CorrectionReviewResponse,
  GenerateResultArtifactsResponse,
  HistoryInterpretation,
  ProblemInfo,
  ProgrammingJudge,
  ResultArtifactIndex,
  StudentAnswerInfo,
  StudentIdentityUpdateResponse,
  SubmissionIdentityMode,
  Task,
  TaskHistoryQuery,
  TaskHistoryResponse,
  TaskFinalizationResponse,
  TaskLite,
  TaskListResponse,
  TaskMetadataPatch,
  TaskMutationResponse,
  TaskResultResponse,
  TaskStateSnapshot,
  TeacherCommentsResponse,
} from "@/types";
import type { SourceStorageUsage } from "@/types/sourcePreview";
import type { GradingActivityEvent } from "@/types/progress";

export function getGradingActivity(taskId: string, runId: string, after: number, signal?: AbortSignal) {
  return getJSON<{ run_id: string; events: GradingActivityEvent[]; cursor: number; has_more: boolean }>(
    `/tasks/${encodeURIComponent(taskId)}/grading/activity`, { params: { run_id: runId, after }, signal },
  );
}

// The React UI intentionally does not expose a grading-language control.
// Current backend compatibility: GradeRequest.language still accepts "en" /
// "zh" only in practice because non-"en" builds a Chinese system prompt.
// When backend-side auto language detection lands, this constant is the only
// frontend API compatibility point that should change.
const BACKEND_COMPAT_GRADING_LANGUAGE = "en";

export function stopTaskRun(taskId: string, jobId: string, revision: number) {
  return postJSON<{ status: "stopped" | "already_finished"; job_id: string }>(
    `/tasks/${encodeURIComponent(taskId)}/stop`,
    { job_id: jobId, expected_workflow_revision: revision },
  );
}

export function continueTaskRun(taskId: string, jobId: string, revision: number, manual = false) {
  return postJSON<{ status: "started" | "already_running" | "manual_review"; job_id: string }>(
    `/tasks/${encodeURIComponent(taskId)}/continue`,
    { job_id: jobId, expected_workflow_revision: revision, ...(manual ? { manual: true } : {}) },
  );
}

type GradeOptions = {
  multiSampleN?: number | null;
  expectedWorkflowRevision?: number;
  requestId?: string;
  retryScope?: "full_batch" | "failed_only";
  retryProviderId?: string;
};

export function buildGradePayload(options: GradeOptions = {}) {
  const payload: { language: string; multi_sample_n?: number; expected_workflow_revision?: number; request_id?: string; retry_scope?: "full_batch" | "failed_only"; retry_provider_id?: string } = {
    language: BACKEND_COMPAT_GRADING_LANGUAGE,
  };

  if (typeof options.multiSampleN === "number" && options.multiSampleN > 1) {
    payload.multi_sample_n = Math.floor(options.multiSampleN);
  }
  if (typeof options.expectedWorkflowRevision === "number") {
    payload.expected_workflow_revision = options.expectedWorkflowRevision;
  }
  if (options.requestId) payload.request_id = options.requestId;
  if (options.retryScope) payload.retry_scope = options.retryScope;
  if (options.retryProviderId) payload.retry_provider_id = options.retryProviderId;

  return payload;
}

export interface CreateTaskInput extends Omit<TaskMetadataPatch, "name"> {
  name: string;
  idempotencyKey: string;
  authScope?: "frontier";
  question_source_task_id?: string;
}

export function listPreparedQuestionSources() {
  return getJSON<{ task_id: string; name: string }[]>("/tasks/prepared-question-sources");
}

export function createTask({ idempotencyKey, authScope, ...body }: CreateTaskInput): Promise<TaskLite> {
  return postJSON<TaskLite, TaskMetadataPatch>("/tasks/", body, {
    headers: { "Idempotency-Key": idempotencyKey },
    _authScope: authScope ?? "teacher",
  } as AuthAwareRequestConfig);
}

export function listStudentWork() {
  return getJSON<{ id: string; name: string }[]>("/tasks/student-work/mine");
}

export function listTasks(): Promise<TaskListResponse> {
  return getJSON<TaskListResponse>("/tasks/");
}

export function listTaskHistory(query: TaskHistoryQuery): Promise<TaskHistoryResponse> {
  return getJSON<TaskHistoryResponse>("/tasks/", {
    params: {
      page: query.page,
      page_size: query.page_size,
      q: query.q || undefined,
      semester_id: query.semester_id || undefined,
      course_id: query.course_id || undefined,
      tag_ids: query.tag_ids?.length ? query.tag_ids.join(",") : undefined,
      statuses: query.statuses?.length ? query.statuses.join(",") : undefined,
      unfinished: query.unfinished || undefined,
      needs_attention: query.needs_attention || undefined,
      sort: query.sort,
    },
  });
}

export function getTask(taskId: string): Promise<Task> {
  return getJSON<Task>(`/tasks/${taskId}`);
}

export function updateTask(taskId: string, patch: TaskMetadataPatch): Promise<TaskLite> {
  return putJSON<TaskLite, TaskMetadataPatch>(`/tasks/${taskId}`, patch);
}

export function taskMetadataSnapshot(task: TaskLite): NonNullable<TaskMetadataPatch["expected_metadata"]> {
  return { name: task.name, semester_id: task.semester_id ?? null, course_id: task.course_id ?? null, tag_ids: [...(task.tag_ids ?? [])].sort() };
}

export async function interpretTaskHistoryQuery(query: string, history?: string[]): Promise<HistoryInterpretation> {
  const execution = await runGroundedAsk(undefined, query, "history", undefined, { history });
  return { filters: {}, conditions: [], ambiguities: [], explanation: execution.explanation, source: "grounded", execution };
}

export function deleteTask(taskId: string): Promise<{ status: string }> {
  return deleteJSON<{ status: string }>(`/tasks/${taskId}`);
}

export function extractProblems(taskId: string, file: File, options?: UploadOptions): Promise<TaskMutationResponse> {
  return postMultipart<TaskMutationResponse>(`/tasks/${taskId}/extract_problems`, file, options);
}

export interface ParseSubmissionsInput extends UploadOptions {
  transfer?: SubmissionTransfer;
  taskId: string;
  file: File | null;
  storedFileId?: string | null;
  reuseInputFromJobId?: string | null;
  reuseRosterFromJobId?: string | null;
  expectedWorkflowRevision?: number;
  acknowledgePossibleDuplicateCall?: boolean;
  identityMode?: SubmissionIdentityMode;
  rosterFile?: File | null;
  recognitionProviderId?: string | null;
  replaceConfirmed?: boolean;
}

export function parseSubmissions({
  taskId,
  file,
  identityMode = "filename",
  rosterFile,
  recognitionProviderId,
  replaceConfirmed = false,
  storedFileId,
  reuseInputFromJobId,
  reuseRosterFromJobId,
  expectedWorkflowRevision,
  acknowledgePossibleDuplicateCall,
  transfer,
  ...options
}: ParseSubmissionsInput): Promise<TaskMutationResponse> {
  const path = `/tasks/${taskId}/parse_submissions`;
  const upload = {
    ...options,
    fields: {
      ...options.fields,
      identity_mode: identityMode,
      recognition_provider_id: recognitionProviderId,
      replace_confirmed: replaceConfirmed,
      stored_file_id: file ? undefined : storedFileId,
      reuse_input_from_job_id: file || storedFileId ? undefined : reuseInputFromJobId,
      reuse_roster_from_job_id: rosterFile ? undefined : reuseRosterFromJobId,
      expected_workflow_revision: expectedWorkflowRevision,
      acknowledge_possible_duplicate_call: acknowledgePossibleDuplicateCall || undefined,
    },
    files: {
      ...options.files,
      roster_file: rosterFile,
    },
  };
  if ((file || rosterFile) && expectedWorkflowRevision != null && frontierTaskRequestGeneration(path) === null) {
    return postSubmissionUpload(taskId, path, expectedWorkflowRevision, file, upload, transfer);
  }
  return postMultipart<TaskMutationResponse>(path, file, upload);
}

export function retrySubmissionRecognition(input: {
  taskId: string;
  jobId: string;
  recognitionProviderId: string;
  expectedWorkflowRevision: number;
  acknowledgePossibleDuplicateCall?: boolean;
}): Promise<TaskMutationResponse & { reused_original_upload?: boolean }> {
  return postJSON(
    `/tasks/${encodeURIComponent(input.taskId)}/submission-recognition/${encodeURIComponent(input.jobId)}/retry`,
    {
      recognition_provider_id: input.recognitionProviderId,
      expected_workflow_revision: input.expectedWorkflowRevision,
      ...(input.acknowledgePossibleDuplicateCall ? { acknowledge_possible_duplicate_call: true } : {}),
    },
  );
}

export function addTaskStudent(input: { taskId: string; expectedWorkflowRevision: number }) {
  return postJSON<{ status: string; student_id: string; workflow_revision: number }>(
    `/tasks/${encodeURIComponent(input.taskId)}/students`, { expected_workflow_revision: input.expectedWorkflowRevision });
}

export function deleteTaskStudent(input: { taskId: string; studentId: string; expectedWorkflowRevision: number }) {
  return deleteJSON<{ status: string; workflow_revision: number }>(
    `/tasks/${encodeURIComponent(input.taskId)}/students/${encodeURIComponent(input.studentId)}`,
    { data: { expected_workflow_revision: input.expectedWorkflowRevision } });
}

export function manuallyCompleteSubmissionRecognition(input: {
  taskId: string; jobId: string; expectedWorkflowRevision: number; studentCount?: number;
}): Promise<TaskMutationResponse> {
  return postJSON(`/tasks/${encodeURIComponent(input.taskId)}/submission-recognition/${encodeURIComponent(input.jobId)}/manual-review`,
    { expected_workflow_revision: input.expectedWorkflowRevision, ...(input.studentCount !== undefined ? { student_count: input.studentCount } : {}) });
}

export function retryQuestionPreparation(input: {
  taskId: string;
  jobId: string;
  recognitionProviderId: string;
  expectedWorkflowRevision: number;
  acknowledgePossibleDuplicateCall?: boolean;
  enableMaterialOcr?: boolean;
}): Promise<TaskMutationResponse & { reused_prepared_sources?: boolean }> {
  return postJSON(
    `/tasks/${encodeURIComponent(input.taskId)}/question-preparation/${encodeURIComponent(input.jobId)}/retry`,
    {
      recognition_provider_id: input.recognitionProviderId,
      expected_workflow_revision: input.expectedWorkflowRevision,
      ...(input.acknowledgePossibleDuplicateCall ? { acknowledge_possible_duplicate_call: true } : {}),
      use_current_configuration: true,
      ...(input.enableMaterialOcr ? { enable_material_ocr: true } : {}),
    },
  );
}

export function manuallyCompleteQuestionPreparation(input: {
  taskId: string; jobId: string; expectedWorkflowRevision: number;
  questionCount?: number;
}): Promise<{ status: "ready_for_review"; task_id: string; workflow_revision: number; first_question_id?: string | null }> {
  return postJSON(`/tasks/${encodeURIComponent(input.taskId)}/question-preparation/${encodeURIComponent(input.jobId)}/manual-review`,
    { expected_workflow_revision: input.expectedWorkflowRevision,
      ...(input.questionCount !== undefined ? { question_count: input.questionCount } : {}) });
}

export function uploadReference(taskId: string, file: File, options?: UploadOptions): Promise<TaskMutationResponse> {
  return postMultipart<TaskMutationResponse>(`/tasks/${taskId}/upload_reference`, file, options);
}

export function uploadTestCases(taskId: string, file: File, options?: UploadOptions): Promise<TaskMutationResponse> {
  return postMultipart<TaskMutationResponse>(`/tasks/${taskId}/upload_test_cases`, file, options);
}

export function startGrading(
  taskId: string,
  options: GradeOptions & { expectedWorkflowRevision: number },
): Promise<TaskMutationResponse> {
  return postJSON<TaskMutationResponse>(`/tasks/${taskId}/grade`, buildGradePayload(options));
}

export function getTaskState(taskId: string): Promise<TaskStateSnapshot> {
  return getJSON<TaskStateSnapshot>(`/tasks/${taskId}/state`);
}

export function getTaskResult(taskId: string): Promise<TaskResultResponse> {
  return getJSON<TaskResultResponse>(`/tasks/${taskId}/result`);
}

type ReviewScope = "student" | "collection" | "batch";

export function reviewResultPath(taskId: string, resultId: string, scope: ReviewScope) {
  const task = encodeURIComponent(taskId);
  const root = scope === "student" ? `/tasks/student-work/${task}` : `/tasks/${task}${scope === "collection" ? "/collection" : ""}`;
  return `${root}/result/${encodeURIComponent(resultId)}`;
}

export function getProgrammingCases(taskId: string, resultId: string, signal?: AbortSignal, scope: ReviewScope = "batch") {
  return getJSON<{ programming_judge: ProgrammingJudge | null }>(
    `${reviewResultPath(taskId, resultId, scope)}/programming-cases`, { signal },
  );
}

export function getSourceStorageUsage(): Promise<SourceStorageUsage> {
  return getJSON<SourceStorageUsage>("/tasks/source-storage/usage");
}

export function getTaskFinalization(taskId: string): Promise<TaskFinalizationResponse> {
  return getJSON<TaskFinalizationResponse>(`/tasks/${encodeURIComponent(taskId)}/finalization`);
}

export function getTaskResultArtifacts(taskId: string): Promise<ResultArtifactIndex> {
  return getJSON<ResultArtifactIndex>(`/tasks/${encodeURIComponent(taskId)}/artifacts`);
}

export function deleteTaskResultArtifact(taskId: string, version: number): Promise<ResultArtifactIndex> {
  return deleteJSON<ResultArtifactIndex>(`/tasks/${encodeURIComponent(taskId)}/artifacts/${version}`);
}

export function generateTaskResultArtifacts(
  taskId: string,
  expectedWorkflowRevision: number,
): Promise<GenerateResultArtifactsResponse> {
  return postJSON<GenerateResultArtifactsResponse>(
    `/tasks/${encodeURIComponent(taskId)}/artifacts/generate`,
    { expected_workflow_revision: expectedWorkflowRevision },
  );
}

export function getTaskResultArtifactBlob(
  taskId: string,
  version: number,
  artifactId: string,
): Promise<Blob> {
  return getBlob(`/tasks/${encodeURIComponent(taskId)}/artifacts/${version}/${encodeURIComponent(artifactId)}`);
}

export function addTaskQuestion(input: { taskId: string; expectedWorkflowRevision: number }) {
  return postJSON<{ status: string; q_id: string; workflow_revision: number }>(`/tasks/${encodeURIComponent(input.taskId)}/problems`,
    { expected_workflow_revision: input.expectedWorkflowRevision });
}

export function deleteTaskQuestion(input: { taskId: string; qId: string; expectedWorkflowRevision: number }) {
  return deleteJSON<{ status: string; workflow_revision: number }>(`/tasks/${encodeURIComponent(input.taskId)}/problems/${encodeURIComponent(input.qId)}`,
    { data: { expected_workflow_revision: input.expectedWorkflowRevision } });
}

export function updateQuestionProvider(input: { taskId: string; providerId: string; expectedWorkflowRevision: number }) {
  return putJSON<{ question_recognition_provider_id: string; workflow_revision: number }>(
    `/tasks/${encodeURIComponent(input.taskId)}/question-preparation/provider`,
    { provider_id: input.providerId, expected_workflow_revision: input.expectedWorkflowRevision });
}

export function updateProblem(
  taskId: string,
  qId: string,
  patch: Pick<Partial<ProblemInfo>, "number" | "type" | "stem" | "criterion" | "max_score" | "review_status" | "reference_answer" | "solution_code" | "test_cases"> & { programming_scoring?: import("@/types").ProgrammingScoringPolicy; alternative_rule_edits?: Record<string, string>; expected_workflow_revision?: number; review_fields?: import("@/types").PreparationIssue["field"][] },
): Promise<{ status: "ok"; q_id: string; problem: ProblemInfo; workflow_revision: number }> {
  // The server can compile a rubric before it confirms the new revision.
  return putJSON(`/tasks/${taskId}/problems/${qId}`, patch, { timeout: 0 });
}

export function updateStudentAnswer(
  taskId: string,
  studentId: string,
  qId: string,
  patch: Pick<Partial<StudentAnswerInfo>, "content" | "flag" | "review_status" | "answer_id"> & { expected_workflow_revision?: number; target_q_id?: string },
): Promise<{ status: "ok"; stu_id: string; q_id: string; answer: StudentAnswerInfo; answers?: StudentAnswerInfo[]; workflow_revision: number }> {
  return putJSON(`/tasks/${taskId}/students/${studentId}/answers/${qId}`, patch);
}

export function updateStudentIdentity(
  taskId: string,
  currentStudentId: string,
  input: {
    expected_workflow_revision: number;
    student_id: string;
    student_name: string;
  },
): Promise<StudentIdentityUpdateResponse> {
  return putJSON(`/tasks/${taskId}/students/${currentStudentId}/identity`, input);
}

export function listTeacherComments(taskId: string): Promise<TeacherCommentsResponse> {
  return getJSON<TeacherCommentsResponse>(`/tasks/${taskId}/teacher_comments`);
}

export function updateCorrectionReview(
  taskId: string,
  studentId: string,
  qId: string,
  input: {
    expected_workflow_revision: number;
    teacher_score: number;
    teacher_comment: string;
    confirm: boolean;
  },
): Promise<CorrectionReviewResponse> {
  return putJSON<CorrectionReviewResponse>(
    `/tasks/${encodeURIComponent(taskId)}/reviews/${encodeURIComponent(studentId)}/${encodeURIComponent(qId)}`,
    input,
  );
}
