import { compareStudentIds } from "@/lib/sortValues";
import { sortQuestions } from "@/lib/questionOrder";
import type { Correction, ProblemInfo, StepScore, StudentAnswerInfo, StudentResult, StudentSubmission, Task, TaskResultResponse } from "@/types";
import type { Locale } from "@/i18n/messages";
import type { ReviewAttention } from "@/lib/reviewConfirmation";
import { confidenceNeedsAttention, confidenceValue } from "@/lib/confidencePolicy";
import { reviewProviderFailureLabel } from "@/lib/reviewLabels";
import { backgroundErrorTitle } from "@/lib/taskActionGuards";
export { LOW_CONFIDENCE_THRESHOLD } from "@/lib/confidencePolicy";

export type CorrectionScoreSource =
  | "ai_untouched"
  | "teacher_confirmed_same"
  | "teacher_changed"
  | "hard_failure";

const HARD_FAILURE_METHODS = new Set(["all_failed", "quota_exhausted", "paused"]);
const HARD_FAILURE_REASONS = new Set([
  "llm_failed",
  "quota_exhausted",
  "invalid_score_scale",
  "missing_correction",
  "missing_student_result",
]);

export interface StudentSummary {
  id: string;
  number?: string;
  name: string;
  corrections: Correction[];
  answers: StudentAnswerInfo[];
  answerByQuestion: Map<string, StudentAnswerInfo>;
  totalScore: number;
  totalMax: number;
  percent: number | null;
  avgConfidence: number | null;
  lowConfidenceCount: number;
  reviewCount: number;
}

// A student number is a display value. Duplicate numbers must not merge records or routes.
export function studentNumber(student: StudentSummary) {
  return student.number || student.id;
}

export interface ReviewScoreSourceSummary {
  aiUntouched: number;
  teacherConfirmedSame: number;
  teacherChanged: number;
  hardFailure: number;
  total: number;
}

export interface QuestionEntry {
  student: StudentSummary;
  correction: Correction;
  answer?: StudentAnswerInfo;
}

export interface QuestionSummary {
  id: string;
  problem?: ProblemInfo;
  label: string;
  type?: string;
  stem?: string;
  criterion?: string;
  entries: QuestionEntry[];
  count: number;
  avgScore: number | null;
  maxScore: number;
  avgPercent: number | null;
  minScore: number | null;
  maxObservedScore: number | null;
  lowConfidenceCount: number;
  reviewCount: number;
}

export interface ResultsModel {
  task?: Task;
  result?: TaskResultResponse;
  problems: ProblemInfo[];
  students: StudentSummary[];
  questions: QuestionSummary[];
  classAverageScore: number | null;
  classAverageMax: number | null;
  classAveragePercent: number | null;
  lowConfidenceCount: number;
  reviewCount: number;
  timestamp?: number;
}

export function buildResultsModel(task?: Task, result?: TaskResultResponse, studentOrder: "name" | "id" = "name"): ResultsModel {
  const rawProblems = result?.problem_data ?? task?.problem_data ?? {};
  const rawStudentData = result?.student_data ?? task?.student_data ?? {};
  const problems = sortQuestions(Object.values(rawProblems));
  const problemOrder = new Map(problems.map((problem, index) => [problem.q_id, index]));
  const submissions = Object.values(rawStudentData);
  const submissionById = new Map(submissions.map((submission) => [submission.stu_id, submission]));
  const students = (result?.results ?? []).map((studentResult) =>
    buildStudentSummary(studentResult, submissionById.get(studentResult.student_id), problemOrder),
  );

  if (studentOrder === "id") {
    students.sort((a, b) => compareStudentIds(studentNumber(a), studentNumber(b)));
  } else {
    students.sort((a, b) => compareStudentNames(a.name, b.name) || studentNumber(a).localeCompare(studentNumber(b), undefined, { numeric: true }));
  }

  const qIds = new Set(problems.map((problem) => problem.q_id));
  for (const student of students) {
    for (const correction of student.corrections) {
      qIds.add(correction.q_id);
    }
  }

  const entriesByQuestion = new Map<string, QuestionEntry[]>();
  const answersByStudent = new Map(submissions.map(s => [s.stu_id, s.stu_ans ?? []]));
  for (const student of students) {
    answersByStudent.set(student.id, student.answers);
    for (const correction of student.corrections) {
      const entries = entriesByQuestion.get(correction.q_id) ?? [];
      entries.push({
        student,
        correction,
        answer: student.answerByQuestion.get(correction.q_id),
      });
      entriesByQuestion.set(correction.q_id, entries);
    }
  }

  const responseCounts = new Map<string, number>();
  for (const answers of answersByStudent.values()) {
    for (const id of new Set(answers.filter(a => a.content?.trim()).map(a => a.q_id))) {
      responseCounts.set(id, (responseCounts.get(id) ?? 0) + 1);
    }
  }
  const questions = Array.from(qIds)
    .sort((a, b) => compareQuestionIds(a, b, problemOrder))
    .map((qId) => buildQuestionSummary(qId, rawProblems[qId], entriesByQuestion.get(qId) ?? [], responseCounts.get(qId) ?? 0));

  const studentsWithResolvedScores = students.filter((student) => student.totalMax > 0);
  const classAverageScore = averageOrNull(studentsWithResolvedScores.map((student) => student.totalScore));
  const classAverageMax = averageOrNull(studentsWithResolvedScores.map((student) => student.totalMax));
  const classAveragePercent = averageOrNull(students.map((student) => student.percent));
  const lowConfidenceCount = students.reduce((sum, student) => sum + student.lowConfidenceCount, 0);
  const reviewCount = students.reduce((sum, student) => sum + student.reviewCount, 0);

  return {
    task,
    result,
    problems,
    students,
    questions,
    classAverageScore,
    classAverageMax,
    classAveragePercent,
    lowConfidenceCount,
    reviewCount,
    timestamp: result?.timestamp,
  };
}

export function problemLabel(problem?: Pick<ProblemInfo, "q_id" | "number"> | null, fallbackId?: string) {
  const number = String(problem?.number ?? "").trim();
  if (number) {
    return `Q${number.replace(/^q\s*/i, "")}`;
  }
  return String(problem?.q_id ?? fallbackId ?? "题目");
}

function roundAIScore(value: number, maxScore: number, decimals = 1): number {
  const [coefficient, exponent = "0"] = String(value).split("e");
  const shifted = Number(`${coefficient}e${Number(exponent) + decimals}`);
  const rounded = Number.isFinite(shifted) ? Math.round(shifted) / (10 ** decimals) : value;
  return value <= maxScore ? Math.min(rounded, maxScore) : rounded;
}

export function scoringRows(steps: StepScore[] = []) {
  return steps.flatMap(step => step.programming_test_suite || step.deductions == null
    ? [{ ...step, deduction: false }]
    : [
      ...(step.awards ?? []).map(item => ({ ...step, item_id: item.item_id, desc: item.desc, score: item.points, is_correct: item.is_correct, deduction: false })),
      ...step.deductions.map(item => ({ ...step, desc: item.desc, score: -item.points, is_correct: false, deduction: true })),
    ]);
}

export function formatEvidenceAmount(value: number, signed = false) {
  // Preserve small nonzero charges. Long recurring values are explicitly
  // approximate; neither net-score rounding nor another part changes a charge.
  const magnitude = Math.abs(value);
  const shown = Number(magnitude.toPrecision(6));
  return `${shown === magnitude ? "" : "≈"}${value < 0 ? "-" : signed && value > 0 ? "+" : ""}${shown}`;
}

export function formatScoringRow(row: ReturnType<typeof scoringRows>[number]) {
  return row.deduction || row.awards != null ? formatEvidenceAmount(row.score) : formatScore(row.score, undefined, row.part_id ? 2 : 1);
}

export function formatScore(value: number | null | undefined, maxScore?: number, decimals?: number) {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return "--";
  }
  if (Number.isInteger(value)) {
    return String(value);
  }
  if (value === maxScore) return String(value);
  // Effective scores were already rounded under the correction's own policy.
  // Preserve a stored hundredth when the caller formats that score or its sum.
  const precision = decimals ?? (Math.abs(value * 10 - Math.round(value * 10)) > 1e-8 &&
    Math.abs(value * 100 - Math.round(value * 100)) < 1e-8 ? 2 : 1);
  const rounded = roundAIScore(value, Number.POSITIVE_INFINITY, precision);
  return precision === 1 ? rounded.toFixed(1) : String(rounded);
}

export function correctionScoreDecimals(correction: Pick<Correction, "steps">) {
  return correction.steps?.some(step => step.part_id) ? 2 : 1;
}

export function aiCorrectionScore(correction: Correction): number | null {
  if (hasHardFailureSignal(correction)) return null;
  if (isFiniteScore(correction.provisional_score)) return roundAIScore(correction.provisional_score, correction.max_score, correctionScoreDecimals(correction));
  if (!isFiniteScore(correction.teacher_score) && isFiniteScore(correction.score)) return roundAIScore(correction.score, correction.max_score, correctionScoreDecimals(correction));
  return null;
}

export function effectiveCorrectionScore(correction: Correction): number | null {
  if (isFiniteScore(correction.teacher_score)) return correction.teacher_score;
  if (hasHardFailureSignal(correction)) return null;
  if (isFiniteScore(correction.score)) return roundAIScore(correction.score, correction.max_score, correctionScoreDecimals(correction));
  return aiCorrectionScore(correction);
}

export function correctionScoreSource(correction: Correction): CorrectionScoreSource {
  if (isFiniteScore(correction.teacher_score)) {
    const aiScore = aiCorrectionScore(correction);
    return aiScore !== null && Math.abs(correction.teacher_score - aiScore) < 1e-9
      ? "teacher_confirmed_same"
      : "teacher_changed";
  }
  return effectiveCorrectionScore(correction) === null ? "hard_failure" : "ai_untouched";
}

export function formatCorrectionScoreSource(correction: Correction, locale: Locale): string {
  if (hasReviewSignal(correction)) {
    if (effectiveCorrectionScore(correction) === null) return locale === "en-US" ? "No valid score · action required" : "无法给出分数 · 需要处理";
    return locale === "en-US" ? "Review pending" : "待复核";
  }
  if (!isCorrectionReviewConfirmed(correction)) return locale === "en-US" ? "Current score" : "当前采用分数";
  return correctionScoreSource(correction) === "teacher_changed"
    ? locale === "en-US" ? "Teacher changed the score" : "教师已修改分数"
    : locale === "en-US" ? "Teacher confirmed" : "教师已确认";
}

export function summarizeReviewScoreSources(corrections: Correction[]): ReviewScoreSourceSummary {
  const summary: ReviewScoreSourceSummary = {
    aiUntouched: 0,
    teacherConfirmedSame: 0,
    teacherChanged: 0,
    hardFailure: 0,
    total: 0,
  };
  for (const correction of corrections) {
    if (!hasReviewSignal(correction) && !isCorrectionReviewConfirmed(correction)) continue;
    summary.total += 1;
    const source = hasReviewSignal(correction)
      ? effectiveCorrectionScore(correction) === null ? "hard_failure" : "ai_untouched"
      : correctionScoreSource(correction);
    if (source === "ai_untouched") summary.aiUntouched += 1;
    else if (source === "teacher_confirmed_same") summary.teacherConfirmedSame += 1;
    else if (source === "teacher_changed") summary.teacherChanged += 1;
    else summary.hardFailure += 1;
  }
  return summary;
}

export function correctionReviewDraftScore(correction: Correction): string {
  const score = effectiveCorrectionScore(correction);
  return score === null ? "" : String(score);
}

export function reviewConfirmationScore(correction: Correction, draftScore: string): number | null {
  const normalized = draftScore.trim();
  if (normalized) {
    const score = Number(normalized);
    return Number.isFinite(score) ? score : null;
  }
  return aiCorrectionScore(correction);
}

export function correctionReviewReasonIds(correction: Correction): string[] {
  return Array.from(new Set(
    [...(correction.review_reasons ?? []), ...(correction.initial_review_reasons ?? [])]
      .flatMap((reason) => reason.split(","))
      .map((reason) => reason.trim())
      .filter(Boolean),
  ));
}

export function formatPercent(value: number | null | undefined) {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return "--";
  }
  return `${Math.round(value)}%`;
}

export function formatConfidence(value: number | null | undefined) {
  const confidence = confidenceValue(value);
  return confidence === null ? "--" : `${Math.round(confidence * 100)}%`;
}

export function isLowConfidence(correction: Correction) {
  return !hasSavedCorrectionReview(correction) && (validExpertResults(correction).length
    ? validExpertResults(correction).some(expert => confidenceNeedsAttention(expert.confidence))
    : confidenceNeedsAttention(correction.confidence));
}

export function hasUnknownConfidence(correction: Correction) {
  const experts = validExpertResults(correction);
  return experts.length ? experts.some(expert => confidenceValue(expert.confidence) === null)
    : confidenceValue(correction.confidence) === null;
}

export function hasReviewSignal(correction: Correction) {
  return correctionReviewAttention(correction) !== "none";
}

export function isCorrectionReviewConfirmed(correction: Correction): boolean {
  return Number.isFinite(correction.teacher_score) && correction.review_status === "confirmed" && !correctionReviewBlocked(correction);
}

export function correctionReviewResolved(correction: Correction): boolean {
  return correction.review_status === "edited" && hasSavedCorrectionReview(correction) && !correctionReviewNextBlocked(correction);
}

/** A saved edit resolves general advice without implying score confirmation. */
export function hasSavedCorrectionReview(correction: Correction): boolean {
  return validReviewScore(correction.teacher_score, correction.max_score)
    && (correction.review_status === "edited" || correction.review_status === "confirmed");
}

function validReviewScore(value: number | null | undefined, maxScore: number): boolean {
  return typeof value === "number" && Number.isFinite(value) && Number.isFinite(maxScore) && maxScore > 0 && value >= 0 && value <= maxScore;
}

export function correctionReviewBlocked(correction: Correction): boolean {
  return !validReviewScore(effectiveCorrectionScore(correction), correction.max_score);
}

/** One pending-review rule for the review queue, analysis, filters and charts. */
export function correctionReviewAttention(correction: Correction): ReviewAttention {
  if (correctionReviewNextBlocked(correction)) return "blocking";
  return !hasSavedCorrectionReview(correction) && (isLowConfidence(correction) || hasUnknownConfidence(correction) || hasPartialExperts(correction) || hasExpertDisagreement(correction)
    || correctionReviewReasonIds(correction).some(reason => MATH_REVIEW_REASONS.includes(reason))
    || programmingAdvisoryReasons(correction).length > 0) ? "advisory" : "none";
}

export function programmingAdvisoryReasons(correction: Correction): string[] {
  return correctionReviewReasonIds(correction).filter(reason => reason === "programming_interface_only" || reason === "programming_extra_boundary");
}

const programmingReviewReasons = ["programming_partial_evidence_conflict", "programming_teacher_tests_passed_deduction", "programming_teacher_tests_failed_full_credit",
  "programming_code_review_only"];

export function pendingProgrammingReview(correction: Correction): string | undefined {
  const reasons = new Set(correctionReviewReasonIds(correction));
  for (const expert of correction.expert_results ?? []) {
    const evidence = expert.programming_evidence;
    if (expert.error_kind || evidence?.contract !== "smartai.programming_evidence" || evidence.score_status !== "provisional") continue;
    if (evidence.partial_check?.status === "confirmed") reasons.add("programming_partial_evidence_conflict");
    if (evidence.score_review_reason && programmingReviewReasons.includes(evidence.score_review_reason)) reasons.add(evidence.score_review_reason);
    else if (evidence.execution_status !== "executed") reasons.add("programming_code_review_only");
  }
  const reason = programmingReviewReasons.find((id) => reasons.has(id));
  if (!reason || (validReviewScore(correction.teacher_score, correction.max_score) &&
      (correction.review_status === "confirmed" || correction.teacher_score !== aiCorrectionScore(correction)))) return undefined;
  return reason;
}


export function correctionReviewNextBlocked(correction: Correction): boolean {
  return correctionReviewBlocked(correction) || Boolean(pendingScoreReview(correction));
}

export function pendingScoreReview(correction: Correction): string | undefined {
  if (correctionReviewReasonIds(correction).includes("math_method_review_incomplete") &&
      !hasSavedCorrectionReview(correction)) {
    return "math_method_review_incomplete";
  }
  return pendingProgrammingReview(correction);
}

export function validExpertResults(correction: Correction) {
  return correction.expert_results?.filter(expert => !expert.error_kind && validReviewScore(expert.score, correction.max_score)) ?? [];
}

export function hasPartialExperts(correction: Correction): boolean {
  const valid = validExpertResults(correction);
  return (valid.length > 0 && valid.length < (correction.expert_results?.length ?? 0))
    || (validReviewScore(effectiveCorrectionScore(correction), correction.max_score)
      && correctionReviewReasonIds(correction).some(reason => ["partial_experts", "degraded_to_single"].includes(reason)));
}

function validExpertScores(correction: Correction): number[] {
  return validExpertResults(correction).map(expert => expert.score);
}

export function getExpertScoreSpread(correction: Correction): number {
  const scores = validExpertScores(correction);
  return scores.length ? Math.max(...scores) - Math.min(...scores) : 0;
}

export function hasExpertDisagreement(correction: Correction): boolean {
  const scores = validExpertScores(correction);
  if (scores.length < 2) return false;
  const mean = scores.reduce((sum, score) => sum + score, 0) / scores.length;
  const variance = scores.reduce((sum, score) => sum + (score - mean) ** 2, 0) / scores.length;
  // Match backend.domain.grading_review, including the exact 12% boundary.
  return Math.sqrt(variance) / correction.max_score > 0.12 + Number.EPSILON;
}

export const MATH_REVIEW_REASONS = [
  "math_expert_disagreement", "math_verification_conflict", "math_proof_concern", "math_alternative_method",
  "math_model_review", "math_scoring_uncertainty",
];

/** Display categories only: keep numeric disagreement filters/priority unchanged. */
export function mathReviewLabels(correction: Correction, locale: Locale): string[] {
  if (hasSavedCorrectionReview(correction)) return [];
  const reasons = correctionReviewReasonIds(correction);
  const specific = MATH_REVIEW_REASONS.slice(0, 4).filter(reason => reasons.includes(reason)
    || (reason === "math_expert_disagreement" && hasExpertDisagreement(correction)));
  const visible = specific.length ? specific : reasons.includes("math_model_review")
    ? ["math_model_review"] : reasons.includes("math_scoring_uncertainty") ? ["math_scoring_uncertainty"] : [];
  return visible.map(reason => reviewReasonLabel(reason, locale));
}

const GRADING_FAILURE_LABELS: Record<string, [string, string]> = {
  zero_quota: ["模型当前无可用额度", "The model has no available quota"],
  daily_quota_exhausted: ["模型今日额度已用完", "The model’s daily quota is exhausted"],
  operation_cancelled: ["批改已停止", "Grading was stopped"],
  not_completed: ["本题批改尚未完成", "Grading for this answer did not finish"],
  invalid_score_scale: ["模型分数不符合本题的计分范围", "The model’s score does not use the question’s score scale"],
  missing_student_result: ["未取得该学生的评分结果", "No grading result was returned for this student"],
  programming_execution_unavailable: ["隔离执行服务暂不可用", "The isolated execution service is unavailable"],
  native_runner_unavailable: ["C/C++ 测试服务不可用", "The C/C++ test service is unavailable"],
  toolchain_unavailable: ["编译服务不可用", "The compilation service is unavailable"],
  native_header_unavailable: ["缺少程序所需的头文件", "A required header is missing"],
  native_main_required: ["未找到单文件程序所需的 main 入口", "The single-file program has no required main entry point"],
  native_standard_unsupported: ["执行环境不支持所需的 C/C++ 语言标准", "The runner does not support the required C/C++ standard"],
  programming_return_value_unavailable: ["无法核对函数返回值", "The function’s return value could not be checked"],
  programming_reference_conflict: ["参考程序未通过本题测试", "The reference program failed the question’s tests"],
  programming_conflicting_expectations: ["同一测试输入对应不同的预期结果", "The same test input has different expected results"],
  programming_case_configuration_invalid: ["测试样例与题目要求不匹配", "The test cases do not match the question requirements"],
  programming_cases_unavailable: ["这组测试样例无法运行", "These test cases could not be run"],
  programming_input_domain_unverified: ["无法确认测试输入满足题目限制", "The test inputs could not be verified against the question requirements"],
  programming_no_cases: ["未取得可用的测试样例", "No usable test cases were available"],
  programming_preparation_interrupted: ["测试样例准备中断", "Test preparation was interrupted"],
  programming_mapping_invalid: ["无法确定本题对应的源码或函数", "The source or function assigned to this question is unclear"],
  programming_source_encoding_unavailable: ["无法按声明编码读取源码", "The source could not be read using its declared encoding"],
  programming_source_too_large: ["源码超过单文件执行上限", "The source exceeds the single-file execution limit"],
  programming_language_unsupported: ["执行环境不支持该作答语言", "The runner does not support the language used in this answer"],
  programming_unverified_zero: ["零分缺少可核实的执行依据", "The zero score lacks verified execution evidence"],
  mode_unsupported: ["执行环境不支持本题的测试调用方式", "The runner does not support the required test call mode"],
  contract_invalid: ["执行结果无法与本题测试对应", "The execution results could not be matched to the question’s tests"],
  provider_auth_failed: ["模型服务未接受凭据", "The model service rejected the credentials"],
  provider_permission_denied: ["当前账户无权调用该模型", "This account cannot use the model"],
  provider_model_not_found: ["模型服务找不到所选模型", "The selected model was not found"],
  provider_model_or_endpoint_not_found: ["模型或接入地址未找到", "The model or endpoint was not found"],
  provider_request_rejected: ["模型服务拒绝了请求", "The model service rejected the request"],
  provider_content_blocked: ["模型因内容策略停止输出", "The model stopped under its content policy"],
  provider_recitation_blocked: ["模型因原文复述限制停止输出", "The model stopped under its recitation policy"],
  provider_submit_uncertain: ["服务商是否接收请求尚未确认", "It is unclear whether the provider received the request"],
  shared_pool_weekly_limit_reached: ["本期共享额度不足", "The shared allowance is exhausted"],
  shared_pool_budget_pending: ["共享额度正在被其他请求占用", "Other requests are using the shared allowance"],
  shared_pool_usage_unavailable: ["共享模型用量暂时无法结算", "Shared model usage could not be settled"],
  shared_pool_billing_unavailable: ["共享模型计费配置暂不可用", "Shared model billing is unavailable"],
  shared_pool_request_too_large: ["本次请求超过共享模型单次限制", "The request exceeds the shared model limit"],
};

export function reviewReasonLabel(reason: string, locale: Locale = "zh-CN") {
  if (reason === "programming_execution_contract_invalid") reason = "contract_invalid";
  if (Object.hasOwn(GRADING_FAILURE_LABELS, reason)) return GRADING_FAILURE_LABELS[reason][locale === "zh-CN" ? 0 : 1];
  if (/^(provider_|shared_pool_)[a-z0-9_]+$/.test(reason)) {
    return reviewProviderFailureLabel(reason, undefined, locale) ?? backgroundErrorTitle(reason, locale);
  }
  const english: Record<string, string> = {
    code_output_unavailable: "The program output or its score could not be verified. Please grade this answer manually.",
    grading_paused: "Paused before grading finished", partial_experts: "Some experts completed",
    high_indecisiveness: "Experts disagree", low_confidence: "Low confidence", score_spread_high: "Large score difference",
    confidence_unavailable: "Confidence not provided; review suggested.",
    programming_extra_boundary: "An additional input produced a different result. See the feedback for the example.",
    programming_partial_evidence_conflict: "The evidence does not support one or more deductions. Check the rubric awards.",
    programming_teacher_tests_passed_deduction: "All teacher tests passed. Review the suggested deduction against the rubric.",
    programming_teacher_tests_failed_full_credit: "A teacher test failed. Review the suggestion of full credit against the rubric.",
    programming_interface_only: "The required function could not be called. Check the score for the implementation.",
    programming_ai_only: "Only AI-generated tests were run. Confirm or adjust the score.",
    programming_code_review_only: "Code review only. Confirm or adjust the score.",
    math_scoring_uncertainty: "Scoring evidence needs checking",
    math_expert_disagreement: "Expert disagreement; review suggested.",
    math_verification_conflict: "Verification evidence still needs checking.",
    math_proof_concern: "Key reasoning evidence needs checking.",
    math_alternative_method: "Different approach from the reference; scored using the alternative rubric. Please check.",
    math_model_review: "The model suggests human review.",
    math_method_review_incomplete: "Check each expert’s score and reasoning.",
    minority_veto: "Outlying expert score", parse_failed: "Could not parse result", degraded_to_single: "Some experts completed",
    transient_llm: "Model network error or timeout", llm_failed: "Model could not grade", quota_exhausted: "Quota exhausted", general: "Teacher review required",
  };
  if (locale === "en-US") return english[reason] ?? "Please review this item";
  const labels: Record<string, string> = {
    code_output_unavailable: "无法核实程序输出或对应得分，请人工评分。",
    grading_paused: "已暂停，批改未完成",
    partial_experts: "部分专家完成",
    high_indecisiveness: "专家分歧较大",
    minority_veto: "个别模型评分偏离较大",
    low_confidence: "置信度偏低",
    confidence_unavailable: "置信度未提供，建议核对确认。",
    programming_extra_boundary: "额外输入的结果与标答有别，可在评语中查看样例。",
    programming_partial_evidence_conflict: "核对发现部分扣分与依据不符，请按教师标准核实分项。",
    programming_teacher_tests_passed_deduction: "教师用例全部通过，请按评分标准复核模型建议的扣分。",
    programming_teacher_tests_failed_full_credit: "有教师用例未通过，请按评分标准复核模型建议的满分。",
    programming_interface_only: "无法按题目要求调用函数，请核对实现思路应得的分数。",
    programming_ai_only: "仅执行了 AI 生成的用例，请确认或修改分数。",
    programming_code_review_only: "仅有源码审查结果，请确认或修改分数。",
    math_scoring_uncertainty: "评分依据仍有疑点，建议核对",
    math_expert_disagreement: "专家分歧，建议复核。",
    math_verification_conflict: "核验结果与评分依据待核对。",
    math_proof_concern: "关键推理依据待核对。",
    math_alternative_method: "解题思路与标答不同，按另解标准评分，请核对。",
    math_model_review: "模型建议人工复核。",
    math_method_review_incomplete: "请核对各专家的评分和依据。",
    score_spread_high: "评分差异较大",
    parse_failed: "模型返回的评分格式无法读取",
    degraded_to_single: "部分专家完成",
    transient_llm: "模型网络或超时错误",
    llm_failed: "模型未完成批改",
    quota_exhausted: "额度不足",
    general: "需要人工确认",
  };
  return labels[reason] ?? "请检查此项";
}

export function clampPercent(value: number | null | undefined) {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return 0;
  }
  return Math.max(0, Math.min(100, value));
}

function buildStudentSummary(
  result: StudentResult,
  submission: StudentSubmission | undefined,
  problemOrder: Map<string, number>,
): StudentSummary {
  const corrections = [...(result.corrections ?? [])].sort((a, b) => compareQuestionIds(a.q_id, b.q_id, problemOrder));
  const answers = result.student_answers?.length ? result.student_answers : (submission?.stu_ans ?? []);
  const answerByQuestion = new Map(answers.map((answer) => [answer.q_id, answer]));
  const resolvedScores = corrections.flatMap((correction) => {
    const score = effectiveCorrectionScore(correction);
    const maxScore = safeNumber(correction.max_score);
    return score === null || maxScore <= 0 ? [] : [{ score, maxScore }];
  });
  const totalScore = Math.min(result.total_cap ?? Infinity, sum(resolvedScores.map((item) => item.score)));
  const totalMax = sum(resolvedScores.map((item) => item.maxScore));
  const confidenceValues = corrections.map((correction) => confidenceValue(correction.confidence)).filter((value): value is number => value !== null);
  const lowConfidenceCount = corrections.filter(isLowConfidence).length;
  const reviewCount = corrections.filter(hasReviewSignal).length;

  return {
    id: result.student_id,
    number: result.student_number,
    name: String(result.student_name || submission?.stu_name || result.student_id),
    corrections,
    answers,
    answerByQuestion,
    totalScore,
    totalMax,
    percent: totalMax > 0 ? (totalScore / totalMax) * 100 : null,
    avgConfidence: confidenceValues.length ? average(confidenceValues) : null,
    lowConfidenceCount,
    reviewCount,
  };
}

function buildQuestionSummary(qId: string, problem: ProblemInfo | undefined, entries: QuestionEntry[], count: number): QuestionSummary {
  const scores = entries
    .map((entry) => effectiveCorrectionScore(entry.correction))
    .filter((value): value is number => value !== null);
  const maxScores = entries.map((entry) => safeNumber(entry.correction.max_score)).filter((value) => value > 0);
  const percents = entries
    .map((entry) => {
      const maxScore = safeNumber(entry.correction.max_score);
      const score = effectiveCorrectionScore(entry.correction);
      return score !== null && maxScore > 0 ? (score / maxScore) * 100 : null;
    })
    .filter((value): value is number => value !== null);

  return {
    id: qId,
    problem,
    label: problemLabel(problem, qId),
    type: problem?.type,
    stem: problem?.stem,
    criterion: problem?.criterion,
    entries,
    count,
    avgScore: averageOrNull(scores),
    maxScore: maxScores.length ? Math.max(...maxScores) : 0,
    avgPercent: percents.length ? average(percents) : null,
    minScore: scores.length ? Math.min(...scores) : null,
    maxObservedScore: scores.length ? Math.max(...scores) : null,
    lowConfidenceCount: entries.filter(({ correction }) => isLowConfidence(correction)).length,
    reviewCount: entries.filter((entry) => hasReviewSignal(entry.correction)).length,
  };
}

function compareQuestionIds(a: string, b: string, problemOrder: Map<string, number>) {
  const aOrder = problemOrder.get(a);
  const bOrder = problemOrder.get(b);
  if (aOrder !== undefined && bOrder !== undefined) {
    return aOrder - bOrder;
  }
  if (aOrder !== undefined) {
    return -1;
  }
  if (bOrder !== undefined) {
    return 1;
  }
  return a.localeCompare(b, undefined, { numeric: true, sensitivity: "base" });
}

function compareStudentNames(a: string, b: string) {
  return a.localeCompare(b, "zh-Hans-CN", { numeric: true, sensitivity: "base" });
}

function sum(values: number[]) {
  return values.reduce((total, value) => total + value, 0);
}

function average(values: number[]) {
  return values.length ? sum(values) / values.length : 0;
}

function averageOrNull(values: Array<number | null>) {
  const clean = values.filter((value): value is number => typeof value === "number" && Number.isFinite(value));
  return clean.length ? average(clean) : null;
}

function safeNumber(value: number | null | undefined) {
  return typeof value === "number" && Number.isFinite(value) ? value : 0;
}

function isFiniteScore(value: number | null | undefined): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

function hasHardFailureSignal(correction: Correction): boolean {
  const reasons = correctionReviewReasonIds(correction);
  if (reasons.some(reason => ["invalid_score_scale", "missing_correction", "missing_student_result"].includes(reason))) return true;
  return validExpertResults(correction).length === 0 && (HARD_FAILURE_METHODS.has(correction.synthesis_method ?? "")
    || reasons.some(reason => HARD_FAILURE_REASONS.has(reason)));
}
