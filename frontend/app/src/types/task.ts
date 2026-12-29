import type { KBDoc } from "./kb";
import type { JobProgress } from "./progress";
import type { AICompletionTarget } from "./aiCompletions";
import type { SourceCleanupSummary } from "./sourcePreview";

export type TaskStatus =
  | "draft"
  | "extracting_problems"
  | "problems_paused"
  | "problems_ready"
  | "parsing_submissions"
  | "submissions_paused"
  | "submissions_ready"
  | "grading_setup"
  | "grading"
  | "grading_paused"
  | "graded"
  | "finalized"
  | "error";

export interface TestCase {
  input: string;
  expected_output: string;
  description: string;
  title?: string;
  visibility?: "example" | "hidden";
  purpose?: "normal" | "boundary" | "error" | "performance" | "other";
  io_mode?: "stdin" | "function";
  source: "teacher" | "llm_generated";
  sandbox_feasible: boolean;
  function_name?: string | null;
  function_args?: unknown[] | null;
  function_kwargs?: Record<string, unknown> | null;
  expected_return?: string | null;
}

export interface MajorQuestionSubpartV1 {
  subpart_id: string;
  label: string;
  order: number;
  stem: string;
  type_hint?: string | null;
  source_span_ids: string[];
}

export interface MajorQuestionStructureV1 {
  contract_version: 1;
  scoring_unit: "major_question";
  major_number: string;
  major_order: number;
  shared_stem: string;
  subparts: MajorQuestionSubpartV1[];
  structure_source: "deterministic" | "bounded_repair" | "legacy_single_question";
  review_status: "confirmed" | "needs_review";
}

export interface RubricPointItemV1 {
  subpart_id: string;
  label: string;
  points: string;
}

export interface RubricPointSummaryV1 {
  contract_version: 1;
  has_explicit_subpart_points: boolean;
  items: RubricPointItemV1[];
  total_points?: string | null;
  major_max_score: string;
  is_valid: boolean;
  issue_code?: "rubric_subpart_points_incomplete" | "rubric_subpart_points_duplicate" | "rubric_subpart_points_mismatch" | null;
}

export interface ProgrammingScoringPolicy {
  test_points: number;
  input_rules: string;
}

export interface QuestionStemSave {
  id: string;
  q_id: string;
  status: "pending" | "running" | "done" | "error";
  workflow_revision: number | null;
  error_code: string | null;
  stem?: string;
  field?: "type" | "stem" | "reference_answer" | "solution_code";
  type?: string;
  reference_answer?: string;
  solution_code?: string;
}

export interface ProblemInfo {
  material_presence?: Record<"answer" | "rubric" | "tests", boolean>;
  q_id: string;
  number: string;
  type: string;
  stem: string;
  criterion: string;
  effective_criterion?: string;
  programming_scoring?: Omit<ProgrammingScoringPolicy, "test_points"> & {
    test_points: number | null;
    code_criterion: string;
  };
  rubric_version?: number;
  rubric_confirmation_required?: boolean;
  recognition_confidence?: number | null;
  max_score: number;
  max_score_source?: "default_10" | "question_stem" | "uniform" | "per_question_text" | "teacher_edited" | "legacy";
  max_score_review_status?: "needs_review" | "confirmed";
  question_structure?: MajorQuestionStructureV1 | null;
  alternative_rules?: { id: string; label: string | null; text: string; display_text?: string; show_in_review?: boolean }[];
  rubric_point_summary?: RubricPointSummaryV1 | null;
  review_status?: "needs_review" | "edited" | "confirmed";
  reference_answer?: string | null;
  solution_code?: string | null;
  programming_reference_binding?: {
    field: "solution_code" | "reference_answer" | "generated_code" | null;
    stale_fields: string[];
    generated_code?: string;
  };
  test_cases?: TestCase[] | null;
  material_provenance?: Partial<Record<"criterion" | "reference_answer" | "test_cases", MaterialFieldProvenance>>;
  ai_completion_provenance?: Partial<Record<AICompletionTarget, AICompletionProvenance>>;
  preparation_issues?: PreparationIssue[];
}

export interface PreparationIssue {
  issue_id: string;
  q_id?: string | null;
  field: "stem" | "answer" | "rubric" | "programming_tests" | "source" | "max_score";
  code: "low_confidence" | "source_conflict" | "ai_source_conflict" | "ambiguous_question_match" | "unmapped_source_content" | "parse_anomaly" | "generation_failed" | "rubric_step_reference_conflict" | "invalid_test_case" | "reference_solution_failed_case" | "max_score_not_found" | "max_score_conflict" | "recognition_partial" | "recognition_needs_review" | "manual_completion_required" | "teacher_material_unclear" | "rubric_supplemented" | "reference_answer_supplemented" | "math_rubric_advisory" | "material_recognition_review_required" | "material_parser_provider_required";
  severity: "info" | "warning" | "blocking";
  source_ids?: string[];
  details?: Record<string, unknown>;
  status: "open" | "acknowledged" | "resolved";
}

export interface MaterialFieldProvenance {
  import_job_id: string;
  candidate_id: string;
  source_kind: "upload" | "library" | "inline_text";
  source_filename: string;
  library_material_id?: string | null;
  confidence: number;
  match_status: "exact" | "possible";
  source_excerpt: string;
  source_location: string;
  reason: string;
  review_status: "pending" | "edited" | "confirmed";
  imported_at: number;
  updated_at: number;
}

export interface AICompletionProvenance {
  job_id: string;
  candidate_id: string;
  source_kind: "ai_generated";
  provider_id: string;
  review_status: "pending" | "edited" | "confirmed";
  generated_at: number;
  updated_at: number;
}

export interface StudentAnswerInfo {
  source_language?: "python" | "c" | "cpp" | "c_family";
  reviewed_field?: "content" | "assignment";
  answer_id?: string;
  recognition_confidence?: number | null;
  q_id: string;
  number: string;
  type: string;
  content: string;
  flag: string[];
  review_status?: "pending" | "edited" | "confirmed";
}

export interface StudentSubmission {
  stu_id: string;
  stu_name: string;
  stu_ans: StudentAnswerInfo[];
  source_filename?: string | null;
  identity_match_method?: SubmissionIdentityMode | null;
  identity_status?: "matched" | "needs_review";
  source_id?: string | null;
  source_choices?: Array<{ source_id: string; filename: string }>;
}

export interface StudentIdentityUpdateResponse {
  status: "ok";
  previous_student_id: string;
  student: StudentSubmission;
  workflow_revision: number;
}

export type SubmissionIdentityMode = "filename" | "roster" | "manual_review";

export type SubmissionSourceStatus =
  | "manual_review"
  | "processing"
  | "parsed"
  | "failed"
  | "identity_needs_review";

export type SubmissionSourceInternalStatus =
  | "pending"
  | "parsed"
  | "parse_failed"
  | "identity_conflict"
  | "no_matching_answer";

export interface SubmissionSourceSummary {
  manual_review?: number;
  uploaded: number;
  parsed: number;
  failed: number;
  identity_needs_review: number;
  pending: number;
}

export interface SubmissionPageError {
  page: number;
  error_code: string;
  status_code?: number | null;
}

export interface SubmissionPageDiagnostics {
  total_pages: number;
  processed_pages: number[];
  failed_pages: number[];
  unprocessed_pages: number[];
  page_errors: SubmissionPageError[];
}

export interface SubmissionSourceOutcome {
  source_id: string;
  file_id: string;
  file_name: string;
  content_type: string;
  size_bytes: number | null;
  status: SubmissionSourceStatus;
  internal_status: SubmissionSourceInternalStatus;
  requires_identity_review?: boolean;
  reason_code?: string | null;
  recognition_reason_code?: string | null;
  page_diagnostics?: SubmissionPageDiagnostics | null;
  answer_diagnostics?: Array<Pick<StudentAnswerInfo, "q_id" | "number" | "flag" | "recognition_confidence"> & { has_content: boolean }>;
  answer_diagnostic_count?: number;
  answer_required_diagnostic_count?: number | null;
  resolution_status?: "identity_resolved" | "manual_review" | "manual_resolved" | null;
  failure_phase?: string | null;
  retryable: boolean;
  /** Backend classification of immutable file errors; absent on older snapshots. */
  requires_reupload?: boolean;
  student_candidate?: string | null;
  matched_answer_count: number;
  unknown_question_ids: string[];
  job_id: string;
  attempt: number;
  trace_id?: string;
  created_at: number;
}

export interface StepScore {
  programming_test_suite?: boolean;
  programming_test_summary?: { zh: string; en: string };
  step_no: number;
  part_id?: string | null;
  item_id?: string | null;
  desc: string;
  is_correct: boolean;
  score: number;
  awards?: { item_id: string; desc: string; points: number; is_correct: boolean }[] | null;
  deductions?: { desc: string; points: number }[] | null;
  deduction_base?: number | null;
  rounding_adjustment?: number | null;
  is_alternative?: boolean;
}

export interface ExpertResult {
  programming_evidence?: {
    contract: string;
    score_status: string;
    execution_status: string;
    primary_reason?: string;
    partial_check?: { status: string } | null;
    boundary_note?: string | null;
    score_review_reason?: string;
    teacher_tests?: { total: number; passed: number };
  } | null;
  provider_id?: string | null;
  knowledge_citations?: import("./knowledgeCitation").KnowledgeCitation[];
  provider: string;
  score: number;
  max_score: number;
  confidence: number | null;
  comment: string;
  steps: StepScore[];
  hits?: string[] | null;
  logs?: string | null;
  raw_output?: string | null;
  duration_ms?: number | null;
  error_kind?: "quota_exhausted" | "transient_llm" | "parse_failed" | "general" | string | null;
  provider_failure?: import("./progress").ProviderFailure | null;
}

export interface ProgrammingJudgeCase {
  case_id: string;
  case_number: number;
  title: string;
  visibility: "example" | "hidden";
  source: "teacher" | "llm_generated";
  io_mode: "stdin" | "function";
  input: string;
  function_name?: string | null;
  function_args?: unknown[] | null;
  function_kwargs?: Record<string, unknown> | null;
  expected: string | null;
  actual: string | null;
  stdout?: string | null;
  stdout_truncated: boolean;
  passed: boolean;
  exit_reason: string;
  verdict: string;
}

export interface ProgrammingJudge {
  evidence_id: string;
  total_count: number;
  cases: ProgrammingJudgeCase[];
}

export interface Correction {
  review_criterion?: string;
  result_id?: string;
  programming_judge_available?: boolean;
  primary_provider_id?: string;
  q_id: string;
  type: string;
  score: number | null;
  provisional_score?: number | null;
  max_score: number;
  confidence: number | null;
  comment: string;
  steps: StepScore[];
  hits?: string[] | null;
  logs?: string | null;
  expert_results: ExpertResult[];
  synthesis_method?: string | null;
  is_score?: number | null;
  requires_human_review: boolean;
  review_reasons: string[];
  initial_review_reasons?: string[];
  teacher_score?: number | null;
  teacher_comment?: string;
  review_status?: "pending" | "edited" | "confirmed";
  reviewed_at?: number | null;
}

export interface StudentResult {
  total_cap?: number;
  student_id: string;
  student_number?: string;
  student_name?: string;
  corrections: Correction[];
  student_answers?: StudentAnswerInfo[];
}

export interface TaskCollection {
  code: string;
  soft_due: number | null;
  hard_due: number | null;
  late_factor: number;
  has_roster: boolean;
  show_prepared_rubric: boolean;
  allow_student_grading: boolean;
  show_rubric: boolean;
}

export interface TaskLite {
  collection?: TaskCollection;
  linked_questions_locked?: boolean;
  linked_question_replacement_locked?: boolean;
  task_id: string;
  name: string;
  owner_id: string;
  status: TaskStatus;
  workflow_revision: number;
  semester_id?: string | null;
  course_id?: string | null;
  tag_ids?: string[];
  needs_attention?: boolean;
  progress_percent?: number | null;
  eta_seconds?: number | null;
  extract_job_id?: string | null;
  parse_job_id?: string | null;
  grading_job_id?: string | null;
  final_result_version?: number;
  final_result_updated_at?: number | null;
  final_result_dirty?: boolean;
  analysis_status?: "not_generated" | "generating" | "ready" | "stale";
  analysis_result_version?: number | null;
  analysis_generated_at?: number | null;
  analysis_error?: string | null;
  last_failed_job_id?: string | null;
  problem_file_name?: string | null;
  submission_file_name?: string | null;
  pending_submission_file_name?: string | null;
  submission_identity_mode?: SubmissionIdentityMode;
  submission_roster_name?: string | null;
  submission_recognition_provider_id?: string | null;
  question_recognition_provider_id?: string | null;
  reference_file_name?: string | null;
  test_cases_file_name?: string | null;
  reference_parse_job_id?: string | null;
  test_cases_parse_job_id?: string | null;
  ai_completion_job_id?: string | null;
  last_ai_completion_job_id?: string | null;
  ai_completion_error?: string | null;
  grading_setup_configured?: boolean;
  problem_count: number;
  student_count: number;
  manual_student_count_required?: boolean;
  manual_question_count_required?: boolean;
  submission_source_summary?: SubmissionSourceSummary;
  kb_docs: Record<string, KBDoc>;
  kb_doc_count: number;
  error?: string | null;
  created_at: number;
  updated_at: number;
}

export interface Task extends TaskLite {
  problem_data: Record<string, ProblemInfo>;
  student_data: Record<string, StudentSubmission>;
  submission_sources?: SubmissionSourceOutcome[];
}

export interface TaskStateSnapshot extends TaskLite {
  submission_sources?: SubmissionSourceOutcome[];
  progress?: JobProgress | null;
  active_job_id?: string | null;
  active_operation_status?: string | null;
  queue_reason?: "user_busy" | "server_busy" | null;
  active_operation?:
    | "question_preparation"
    | "problem_extraction"
    | "submission_recognition"
    | "grading"
    | "material_import"
    | "ai_completion"
    | null;
}

export type TaskListResponse = Record<string, TaskLite>;

export interface TaskMetadataPatch {
  name?: string | null;
  semester_id?: string | null;
  course_id?: string | null;
  tag_ids?: string[];
  expected_metadata?: { name: string; semester_id: string | null; course_id: string | null; tag_ids: string[] };
}

export interface TaskMutationResponse {
  workflow_revision?: number;
  status: "started" | "already_running" | "already_done" | "success" | "ok" | string;
  task_id?: string;
  job_id?: string;
  run_status?: "queued" | "running" | "completed" | "partial_failed" | "failed";
  unchanged?: boolean;
  problem_count?: number;
  student_count?: number;
  file_count?: number;
}

export interface TaskResultResponse {
  status: "completed" | TaskStatus | "not_found";
  task_id: string;
  grading_run_id?: string;
  grading_run_status?: "completed" | "partial_failed";
  primary_provider_id?: string | null;
  retry_scope?: "full_batch" | "failed_only" | null;
  results?: StudentResult[];
  problem_data?: Record<string, ProblemInfo>;
  student_data?: Record<string, StudentSubmission>;
  timestamp?: number;
  error?: string | null;
}

export interface TeacherCommentsResponse {
  comments: Record<string, string>;
}

export interface CorrectionReviewResponse {
  status: "ok";
  unchanged: boolean;
  student_id: string;
  q_id: string;
  correction: Correction;
  workflow_revision: number;
}

export interface RequiredResultReview {
  student_id: string;
  q_id: string;
  reasons: string[];
  confirmed: boolean;
}

export interface TaskFinalizationResponse {
  collection_ready_count?: number;
  status?: "ok" | "already_done";
  unchanged?: boolean;
  task_id: string;
  task_status: TaskStatus;
  workflow_revision: number;
  ready_for_confirmation: boolean;
  required_review_count: number;
  confirmed_required_count: number;
  remaining_review_count: number;
  remaining_reviews: RequiredResultReview[];
  final_result_version: number;
  final_result_updated_at?: number | null;
  final_result_dirty: boolean;
  analysis_status: "not_generated" | "generating" | "ready" | "stale";
  analysis_result_version?: number | null;
  analysis_generated_at?: number | null;
  analysis_error?: string | null;
  available_result_versions: number;
  source_cleanup?: SourceCleanupSummary;
}

export type ResultArtifactStatus = "not_generated" | "ready" | "stale" | "historical";

export interface ResultArtifactFile {
  artifact_id: "grades_csv" | "learning_report_md" | "published_answers_md" | "published_answers_tex" | "formal_result_json";
  title: string;
  title_en: string;
  filename: string;
  media_type: string;
  size_bytes: number;
  sha256: string;
}

export interface ResultArtifactVersion {
  version: number;
  current: boolean;
  status: ResultArtifactStatus;
  confirmed_at?: number | null;
  generated_at?: number | null;
  bundle_filename?: string;
  files: ResultArtifactFile[];
}

export interface ResultArtifactIndex {
  task_id: string;
  current_result_version: number;
  analysis_status: TaskFinalizationResponse["analysis_status"];
  analysis_result_version?: number | null;
  versions: ResultArtifactVersion[];
}

export interface GenerateResultArtifactsResponse extends Omit<TaskFinalizationResponse, "status"> {
  status: "ok" | "already_done";
  unchanged: boolean;
  artifacts: ResultArtifactIndex;
}
