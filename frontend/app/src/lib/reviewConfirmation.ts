import type { PreparationIssue, ProblemInfo, StudentAnswerInfo, StudentSubmission, SubmissionSourceOutcome, Task } from "@/types";
import { confidenceValue, confidenceNeedsAttention } from "./confidencePolicy";
import { formatSubmissionFlag, genericAnswerReviewLabel, hasQuestionType, incompleteSubmissionLabel, isUnclearAnswerFlag, questionIssueCodeLabel, reviewProviderFailureLabel, unclearAnswerLabel } from "./reviewLabels";
import { isProgrammingProblem } from "./questionPreparation";
import { rubricReviewDetail } from "./rubricReviewText";

export type ReviewAttention = "none" | "advisory" | "blocking";
export function questionConfidence(issue: PreparationIssue, problem?: ProblemInfo): number | null {
  const explicit = confidenceValue(issue.details?.confidence);
  if (explicit !== null) return explicit;
  const field = issue.field === "answer" ? "reference_answer" : issue.field === "rubric" ? "criterion" : issue.field === "programming_tests" ? "test_cases" : null;
  return confidenceValue(field ? problem?.material_provenance?.[field]?.confidence : undefined);
}
function questionHasLowConfidence(issue: PreparationIssue, problem?: ProblemInfo): boolean {
  return confidenceNeedsAttention(questionConfidence(issue, problem));
}
export function questionIssueSeverity(issue: PreparationIssue, problem?: ProblemInfo): ReviewAttention {
  if (questionHasMissingEvidence(issue)) return issue.field === "answer" ? "advisory" : "blocking";
  if (issue.details?.reason === "conflicting_printed_formula") return issue.status === "open" ? "advisory" : "none";
  if (issue.status !== "open") return "none";
  if (["low_confidence", "recognition_partial", "recognition_needs_review"].includes(issue.code)) {
    return questionHasLowConfidence(issue, problem) ? "advisory" : "none";
  }
  if (issue.field === "answer") return "advisory";
  if (issue.code === "manual_completion_required") {
    const fields = issue.details?.required_fields;
    if (Array.isArray(fields) && fields.some(field => ["number", "type", "stem", "criterion"].includes(String(field)))) {
      return problem && !manualQuestionFieldsMissing(issue, problem) ? "none" : "blocking";
    }
    return "advisory";
  }
  if (issue.severity === "blocking" || ["manual_completion_required", "source_conflict", "ambiguous_question_match"].includes(issue.code)) return "blocking";
  return issue.severity === "warning" ? "advisory" : "none";
}

function questionHasMissingEvidence(issue: PreparationIssue): boolean {
  const coverage = issue.details?.coverage as Record<string, unknown[]> | undefined;
  const failed = Boolean(issue.details?.error_code) || ["failed_pages", "unprocessed_pages", "missing_targets"].some(key => Boolean(coverage?.[key]?.length));
  if (issue.details?.reason === "conflicting_printed_formula") return issue.status !== "resolved" && failed;
  return ["recognition_partial", "recognition_needs_review"].includes(issue.code) && issue.status !== "resolved"
    && (issue.details?.incomplete === true || issue.severity === "blocking"
      || Boolean(issue.details?.error_code) || ["failed_pages", "unprocessed_pages", "missing_targets"].some(key => Boolean(coverage?.[key]?.length)));
}

/** Qualitative OCR labels are not numeric probabilities or failures. */
export function questionIssueNeedsReview(issue: PreparationIssue): boolean {
  return questionIssueSeverity(issue) !== "none";
}

function onlyUnverifiedTargets(issue: PreparationIssue): boolean {
  const coverage = issue.details?.coverage as Record<string, unknown[]> | undefined;
  return Boolean(coverage?.unverified_targets?.length && !issue.details?.error_code
    && !(issue.details?.confidence_reasons as string[] | undefined)?.includes("low_confidence_content")
    && !["failed_pages", "unprocessed_pages", "missing_targets"].some(key => coverage?.[key]?.length));
}

export function recognitionIssueLabel(issue: PreparationIssue, locale: string, view: "overview" | "detail" = "overview"): string | null {
  if (issue.code === "max_score_conflict") {
    const { stem_max_score: printed, teacher_max_score: chosen } = issue.details ?? {};
    if (typeof printed === "number" && typeof chosen === "number") return locale === "zh-CN"
      ? `题干标注 ${printed} 分，已按您设置的 ${chosen} 分计分。请核对。`
      : `The question shows ${printed} points. Your setting of ${chosen} points applies. Please check.`;
    return locale === "zh-CN" ? "题干分值与您的设置不同，已按您的设置计分。请核对。"
      : "The printed score differs from your setting. Your setting applies. Please check.";
  }
  if (issue.details?.reason === "tests_need_review_after_stem_edit") return locale === "zh-CN"
    ? "题干已修改，请核对现有测试样例。"
    : "The question changed. Review the existing test cases.";
  if (issue.details?.reason === "required_programming_tests_missing") return locale === "zh-CN"
    ? "评分标准包含测试得分，但测试样例尚未准备完成。请重试或补齐后再批改。"
    : "The rubric awards test points, but the test cases are missing. Retry or complete them before grading.";
  if (issue.details?.reason === "subpart_points_conflict" && Array.isArray(issue.details.differences)) {
    const zh = locale === "zh-CN";
    const parts = issue.details.differences.map(({ label, printed, rubric }) => zh
      ? `${label} 题干 ${printed} 分，评分标准 ${rubric} 分` : `${label} shows ${printed} points in the question and ${rubric} in the rubric`);
    return zh ? parts.join("；") + "。请核对。" : parts.join(". ") + ". Please review.";
  }
  if (issue.details?.reason === "alternative_cap_review") {
    const caps = issue.details.alternative_caps;
    const values = Array.isArray(caps) ? caps.filter((cap): cap is { label: string; maximum: number; total: number } =>
      cap && typeof cap === "object" && typeof cap.maximum === "number" && typeof cap.total === "number") : [];
    const amounts = [...new Set(values.map(cap => locale === "zh-CN"
      ? `最高 ${cap.maximum} 分（本问满分 ${cap.total} 分）` : `at most ${cap.maximum} of ${cap.total} points`))].join("；");
    return locale === "zh-CN" ? `其他解法${amounts ? `设为${amounts}，` : "的得分上限偏低，"}未找到对应的教师限制，请确认。`
      : `Alternative methods ${amounts || "have a reduced score cap"}; no corresponding teacher restriction was found. Please review.`;
  }
  if (issue.field === "rubric" && (issue.details?.rubric_review_draft || issue.details?.invalid_fields
    || issue.details?.reason === "invalid_structured_rubric")) return view === "detail"
    ? rubricReviewDetail(issue, locale) : locale === "zh-CN" ? "评分标准待补全。" : "Complete the rubric.";
  if (issue.details?.review_display_reason === "confirm_rubric") return locale === "zh-CN"
    ? "评分标准文字已保存，请确认本题以生成评分规则。"
    : "The rubric text is saved. Confirm this question to prepare its grading rules.";
  if (issue.details?.review_display_reason === "missing_type") return locale === "zh-CN"
    ? "请选择题型。" : "Select the question type.";
  if (issue.details?.review_display_reason === "missing_number") return locale === "zh-CN"
    ? "请补齐题号。" : "Enter the question number.";
  if (issue.code === "source_conflict" && issue.details?.reason === "test_case_output_conflict") return locale === "zh-CN"
    ? "测试用例中，同一输入对应了不同预期输出，请核对。"
    : "Test cases have different expected outputs for the same input. Please review.";
  if (issue.details?.reason === "programming_test_award_unset") return locale === "zh-CN"
    ? "请在评分标准中保存测试配分。填 0 表示测试不单独计分。"
    : "Save the test points in the rubric. Enter 0 for no separate test award.";
  if (issue.details?.review_display_reason === "missing_answer") return locale === "zh-CN"
    ? "缺少标答（可选），可按需补充。" : "The reference answer is optional; add one if helpful.";
  if (issue.details?.review_display_reason === "missing_tests") return locale === "zh-CN"
    ? "测试样例尚未提供，请核对或补充。" : "Test cases have not been provided. Review or add them.";
  if (issue.code === "generation_failed") {
    if (issue.field === "answer" && issue.details?.reason === "code_output_unavailable") return locale === "zh-CN"
      ? "无法根据题面程序和输入核实标答，请核对原题后重试或手动填写。"
      : "The reference answer could not be verified from the given program and input. Check the question, then retry or enter the answer.";
    const labels: Record<string, [string, string]> = {
      stem: ["题干缺失，请对照原件补齐。", "Question text is missing. Complete it against the source."],
      answer: ["标答未生成，可重试或人工补充（可选）。", "The reference answer was not generated; retry or add it manually (optional)."],
      rubric: ["评分标准未生成或不完整，请重试或补齐。", "Rubric not generated or incomplete. Retry or complete it."],
      programming_tests: ["测试样例未生成，请核对或补充。", "Test cases were not generated. Review or add them."],
    };
    if (labels[issue.field]) {
      const label = labels[issue.field][locale === "zh-CN" ? 0 : 1];
      const failure = reviewProviderFailureLabel(issue.details?.provider_error_code,
        issue.details?.provider_http_status, locale);
      if (failure) return locale === "zh-CN" ? `${label}${failure}。` : `${label} ${failure}.`;
      return label;
    }
  }
  if (issue.code === "math_rubric_advisory" && ["rubric_low_confidence", "teacher_rule_interpretation", "supplemented_primary"].includes(String(issue.details?.reason))) {
    const message = issue.details?.message;
    if (typeof message === "string" && message.trim()) return message;
  }
  if (issue.code === "math_rubric_advisory" && issue.details?.reason === "rubric_low_confidence") return locale === "zh-CN"
    ? "评分标准置信度较低，请核对评分依据与配分。" : "Low confidence in the rubric. Review its scoring criteria and allocations.";
  if (issue.code === "math_rubric_advisory" && issue.details?.reason === "supplemented_primary") return locale === "zh-CN"
    ? "AI 补充了本题评分标准，请核对并确认是否采用。" : "AI added scoring rules for this question. Review them and confirm whether to use them.";
  if (issue.code === "teacher_material_unclear") return locale === "zh-CN"
    ? "教师资料中有内容识别不清，请对照原件核对。" : "Part of the supplied material was unclear. Check it against the source.";
  if (issue.code === "rubric_supplemented") return locale === "zh-CN"
    ? "教师资料中未找到本题评分标准，已由 AI 补齐，请核对并确认是否采用。"
    : "The supplied materials had no rubric for this question. Please review the AI-generated rubric.";
  if (issue.code === "reference_answer_supplemented") return locale === "zh-CN"
    ? "教师资料中未找到本题标答，已由 AI 补齐，请核对。"
    : "The supplied materials had no answer for this question. Please review the AI-generated reference answer.";
  if (issue.code === "math_rubric_advisory") return locale === "zh-CN"
    ? "本题评分标准有待核对的内容。" : "Some rubric details need review.";
  if (issue.details?.review_display_reason === "empty_stem") return locale === "zh-CN"
    ? "题干为空，请对照原件补齐。" : "Question text is empty. Complete it against the source.";
  if (issue.details?.review_display_reason === "missing_rubric") return locale === "zh-CN"
    ? "评分标准缺失或不完整，请补齐。" : "The rubric is missing or incomplete. Complete it.";
  if (issue.details?.review_display_reason === "rubric_conflict") return locale === "zh-CN"
    ? "小问分值缺失、重复或合计与大题满分冲突，请修正。"
    : "Subpart points are missing, duplicated, or inconsistent with the question maximum. Correct them.";
  if (issue.code === "manual_completion_required" && questionIssueSeverity(issue) === "advisory") return locale === "zh-CN"
    ? "部分补充资料未完成，建议核对。" : "Some supplementary materials are incomplete; review suggested.";
  if (issue.code === "manual_completion_required") return locale === "zh-CN"
    ? "请补齐缺失资料。"
    : "Complete the missing materials.";
  if (issue.code === "ambiguous_question_match") return locale === "zh-CN"
    ? "资料无法唯一匹配到本题，请对照原件核对内容。"
    : "The source cannot be uniquely matched to this question. Check the content against the original.";
  if (issue.code === "unmapped_source_content") return locale === "zh-CN"
    ? "原文件中有内容尚未匹配，请核对本题是否完整。"
    : "Some source content is unmatched. Check whether this question is complete.";
  if (!["recognition_partial", "recognition_needs_review", "low_confidence"].includes(issue.code) && !questionHasLowConfidence(issue)) return null;
  const zh = locale === "zh-CN";
  if (issue.details?.reason === "conflicting_printed_formula" && !questionHasMissingEvidence(issue)) {
    const items = issue.details.formula_items;
    if (Array.isArray(items)) {
      const readings = items.flatMap(item => {
        if (!Number.isInteger(item?.position) || item.position < 1 || item.position > 96
            || !Array.isArray(item.readings) || item.readings.length !== 2
            || !item.readings.every((v: unknown) => typeof v === "string" && v.length > 0 && v.length <= 160)) return [];
        const [first, second] = item.readings;
        return [zh ? `第 ${item.position} 项读作\\(${first}\\) 或 \\(${second}\\)` : `Item ${item.position} was read as \\(${first}\\) or \\(${second}\\)`];
      });
      if (readings.length) return zh ? `${readings.join("。")}，请对照原图核对。` : `Check the source image. ${readings.join(". ")}.`;
    }
    return zh ? "本题公式待核对。请对照原图检查底数、上下标和运算符。"
      : "Review this question’s formulas against the original image, including bases, subscripts, superscripts and operators.";
  }
  const coverage = issue.details?.coverage as Record<string, unknown[]> | undefined;
  const reasons = [
    ["failed_pages", "识别失败的页码", "Pages that failed recognition"],
    ["unprocessed_pages", "尚未处理的页码", "Unprocessed pages"],
    ["missing_targets", "未找到的题号", "Question numbers not found"],
  ].flatMap(([key, cn, en]) => coverage?.[key]?.length ? [`${zh ? cn : en}：${coverage[key].join(", ")}`] : []);
  if (reasons.length) return reasons.join("；");
  if (issue.details?.error_code) {
    const failure = reviewProviderFailureLabel(issue.details?.provider_error_code ?? issue.details.error_code,
      issue.details?.provider_http_status, locale);
    if (failure) return zh ? `来源读取失败。${failure}。` : `Source reading failed. ${failure}.`;
    return zh ? "来源读取失败，请重试或修正原件后继续。"
      : "Source reading failed. Retry or correct the source before continuing.";
  }
  if (issue.code === "recognition_partial" && issue.details?.reason === "incomplete_question_text") return zh
    ? "题干可能缺少条件。请补传完整题图，或在人工处理中补齐题干。若是独立小问，请写明作答要求并保存。"
    : "The question may be missing a condition. Upload the full question or complete its text during manual review. For a standalone subquestion, state what to do and save.";
  if (issue.code === "recognition_partial" && (issue.details?.incomplete === true || issue.severity === "blocking")) return zh
    ? "来源内容不完整，请对照原件补齐。"
    : "Source content is incomplete. Complete it against the original.";
  if (questionHasLowConfidence(issue)) return zh
    ? `置信度 ${questionConfidence(issue)} 较低，建议核对确认。`
    : `Low confidence (${questionConfidence(issue)}); review suggested.`;
  if (onlyUnverifiedTargets(issue)) return zh
    ? "已定位题号；请对照原文件确认题干完整。这是常规确认，尚未发现具体缺失。"
    : "Question numbers were located. Confirm the complete wording against the source; no specific omission was detected.";
  return zh ? "来源提示可对照原文件核对；尚无本题严重识别错误的证据。" : "The source recommends checking the original; this does not identify a blocking error in this question.";
}

export function submissionRecognitionIncomplete(task?: Pick<Task, "submission_source_summary" | "submission_sources">): boolean {
  return Boolean(task?.submission_source_summary?.failed || task?.submission_source_summary?.pending
    || task?.submission_sources?.some(source => source.status === "failed" || source.status === "processing"));
}
export function questionReviewConfirmed(problem: ProblemInfo): boolean {
  return problem.review_status === "confirmed" && !problem.rubric_confirmation_required && !questionReviewBlocked(problem) &&
    problem.max_score_review_status === "confirmed" &&
    !(problem.preparation_issues ?? []).some(issue => issue.status === "open" && issue.code !== "math_rubric_advisory");
}
export function questionReviewResolved(problem: ProblemInfo): boolean {
  return problem.review_status === "edited" && questionReviewIssues(problem).length === 0;
}
export interface ReviewBlocker { label: string; href: string }
export function questionReviewBlocked(problem: ProblemInfo): boolean {
  if (!problem.number?.trim() || !hasQuestionType(problem.type) || !problem.stem?.trim() || !problem.criterion?.trim() || problem.rubric_point_summary?.is_valid === false) return true;
  return questionReviewIssues(problem).some(issue => {
    if (issue.severity !== "blocking") return false;
    if (questionHasMissingEvidence(issue)) return true;
    if (issue.code === "manual_completion_required") return manualQuestionFieldsMissing(issue, problem);
    if (["source_conflict", "ambiguous_question_match"].includes(issue.code)) {
      return (problem.preparation_issues ?? []).find(original => original.issue_id === issue.issue_id)?.severity === "blocking";
    }
    return true;
  });
}

function manualQuestionFieldsMissing(issue: PreparationIssue, problem: ProblemInfo): boolean {
  const fields = issue.details?.required_fields;
  return Array.isArray(fields) && fields.some((field: unknown) => field === "type" ? !hasQuestionType(problem.type)
    : (field === "number" || field === "stem" || field === "criterion") && !problem[field]?.trim());
}

export function questionReviewNextBlocked(problem: ProblemInfo, { confirming = false } = {}): boolean {
  return questionReviewIssues(problem).some(issue => issue.severity === "blocking"
    && !(confirming && issue.details?.review_display_reason === "confirm_rubric"));
}

export function questionReviewIssues(problem: ProblemInfo): PreparationIssue[] {
  // Published material is read-only. Withheld fields are not preparation errors.
  if (problem.material_presence) return [];
  const confirmed = problem.review_status === "confirmed";
  const issues: PreparationIssue[] = (problem.preparation_issues ?? []).flatMap(issue => {
    // The aggregate handoff marker repeats field-specific checks below.
    if (issue.code === "manual_completion_required" && Array.isArray(issue.details?.required_fields)) return [];
    const severity = questionIssueSeverity(issue, problem);
    if (severity === "none" || (confirmed && severity === "advisory")) return [];
    const confidence = questionConfidence(issue, problem);
    return [{ ...issue, severity: severity === "blocking" ? "blocking" as const : "warning" as const,
      details: { ...issue.details, ...(confidence !== null ? { confidence } : {}) } }];
  });
  function add(field: PreparationIssue["field"], code: PreparationIssue["code"], reason: string, severity: PreparationIssue["severity"] = "blocking") {
    if (issues.some(issue => issue.field === field && issue.severity === severity
      && (field !== "source" || issue.details?.review_display_reason === reason))) return;
    issues.push({ issue_id: `review:${problem.q_id}:${reason}`, q_id: problem.q_id, field, code,
      severity, status: "open", details: { review_display_reason: reason } });
  }
  if (!problem.number?.trim()) add("source", "manual_completion_required", "missing_number");
  if (!hasQuestionType(problem.type)) add("source", "manual_completion_required", "missing_type");
  if (!problem.stem?.trim()) add("stem", "parse_anomaly", "empty_stem");
  if (!problem.criterion?.trim()) add("rubric", "manual_completion_required", "missing_rubric");
  if (problem.rubric_point_summary?.is_valid === false) add("rubric", "rubric_step_reference_conflict", "rubric_conflict");
  if (problem.rubric_confirmation_required && problem.criterion?.trim())
    add("rubric", "manual_completion_required", "confirm_rubric");
  if (!confirmed && !problem.reference_answer?.trim()) add("answer", "generation_failed", "missing_answer", "warning");
  if (!confirmed && isProgrammingProblem(problem) && !problem.test_cases?.length) {
    if (!issues.some(issue => issue.field === "programming_tests")) {
      add("programming_tests", "generation_failed", "missing_tests", "warning");
    }
  }
  return issues.sort((a, b) => Number(b.severity === "blocking") - Number(a.severity === "blocking"));
}

/** Detail copy derives missing fields from the current row, not stale failure markers. */
export function questionReviewNotes(problem: ProblemInfo, locale: string, fallbackLabel: (code: string) => string,
  { splitMissingFields = false, view = "overview" }: { splitMissingFields?: boolean; view?: "overview" | "detail" } = {}) {
  if (problem.material_presence) return [];
  const issues = questionReviewIssues(problem);
  const missing = [
    [!problem.number?.trim(), "题号", "question number"],
    [!hasQuestionType(problem.type), "题型", "question type"],
    [!problem.stem?.trim(), "题干", "question text"],
    [!problem.criterion?.trim(), "评分标准", "rubric"],
  ] as const;
  const names = missing.filter(([absent]) => absent).map(([, zh, en]) => locale === "zh-CN" ? zh : en);
  const answerMissing = !problem.reference_answer?.trim();
  const generatedFields = new Set(issues.filter(issue => issue.code === "generation_failed" && !issue.details?.review_display_reason).map(issue => issue.field));
  const missingNames = names.filter(name => !generatedFields.has(({ "题干": "stem", "question text": "stem", "评分标准": "rubric", "rubric": "rubric" } as Record<string, PreparationIssue["field"]>)[name]));
  const notes = issues.filter(issue => !(issue.code === "parse_anomaly"
    && !issue.details?.rubric_review_draft && !issue.details?.invalid_fields
    && ((issue.field === "rubric" && !problem.criterion?.trim()) || (issue.field === "stem" && !problem.stem?.trim())
      || (issue.field === "answer" && answerMissing))))
    .filter(issue => !((names.length || answerMissing) && ((issue.code === "manual_completion_required" && issue.details?.review_display_reason !== "confirm_rubric")
    || ["missing_number", "missing_type", "empty_stem", "missing_rubric", "missing_answer"].includes(String(issue.details?.review_display_reason)))))
    .map(issue => ({
      label: recognitionIssueLabel(issue, locale, view) ?? fallbackLabel(issue.code),
      severity: issue.severity === "blocking" ? "blocking" as const : "advisory" as const,
    }));
  if (splitMissingFields) {
    const labels = locale === "zh-CN" ? {
      "题号": "请补齐题号。", "题型": "请选择题型。",
      "题干": "题干缺失，请对照原件补齐。", "评分标准": "评分标准缺失或不完整，请补齐。",
    } : {
      "question number": "Enter the question number.", "question type": "Select the question type.",
      "question text": "Question text is missing. Complete it against the source.",
      rubric: "The rubric is missing or incomplete. Complete it.",
    };
    for (const name of missingNames) notes.push({ label: labels[name]!, severity: "blocking" });
  } else if (missingNames.length) {
    notes.push({ label: locale === "zh-CN" ? `请补齐缺失的${missingNames.join("、")}。`
      : `Complete the missing ${missingNames.join(", ")}.`, severity: "blocking" });
  }
  if (answerMissing && problem.review_status !== "confirmed" && !generatedFields.has("answer")) {
    notes.push({ label: locale === "zh-CN"
      ? "缺少标答（可选），可按需补充。"
      : "The reference answer is optional; add one if helpful.", severity: "advisory" });
  }
  // Identical failure labels are one message, with the strongest severity.
  const unique = new Map<string, typeof notes[number]>();
  for (const note of notes) if (!unique.has(note.label) || note.severity === "blocking") unique.set(note.label, note);
  return [...unique.values()].sort((a, b) => Number(b.severity === "blocking") - Number(a.severity === "blocking"));
}

export function questionReviewBlockers(problems: ProblemInfo[], taskId: string, locale: string): ReviewBlocker[] {
  if (!problems.length) return [{ label: locale === "zh-CN" ? "请先建立题目行并填写内容" : "Create question rows and enter their content first", href: `/tasks/${taskId}/questions#question-count` }];
  return problems.flatMap(problem => questionReviewNotes(problem, locale,
    code => questionIssueCodeLabel(code, locale), { splitMissingFields: true })
    .filter(note => note.severity === "blocking").map(note => ({
      label: `${locale === "zh-CN" ? `第 ${problem.number || problem.q_id} 题` : `Question ${problem.number || problem.q_id}`} · ${note.label}`,
      href: `/tasks/${taskId}/questions/${encodeURIComponent(problem.q_id)}/content#question-${encodeURIComponent(problem.q_id)}`,
    })));
}

export function answerMetadataConfirmationAllowed(answer?: StudentAnswerInfo): boolean {
  // The server recomputes this marker from saved evidence, never client flags.
  if (!answer?.content?.trim() || !answer.flag?.includes("recognition_metadata_review")) return false;
  const fields = answer.flag.filter(flag => flag.startsWith("recognition_invalid_fields:"))
    .flatMap(flag => flag.split(":", 2)[1].split(","));
  return fields.length > 0 && fields.every(field => ["number", "type", "flag", "recognition_confidence"].includes(field))
    && !answer.flag.some(flag => ["parse_failed", "no_matching_answer", "recognition_incomplete", "recognition_paused", "provider_submit_uncertain"].includes(flag)
      || flag.startsWith("recognition_failed_pages:") || flag.startsWith("recognition_unprocessed_pages:"));
}
export function answerReviewBlocked(answer?: StudentAnswerInfo): boolean {
  if (answer?.flag?.includes("answer_assignment_conflict")) return true;
  if (answer?.content?.trim() && answer.flag?.includes("recognition_matching_review")
    && !answer.flag.some(flag => ["parse_failed", "no_matching_answer", "recognition_incomplete", "recognition_paused", "provider_submit_uncertain"].includes(flag)
      || flag.startsWith("recognition_failed_pages:") || flag.startsWith("recognition_unprocessed_pages:") || flag.startsWith("recognition_invalid_fields:"))) return false;
  if (answerMetadataConfirmationAllowed(answer)) return false;
  return Boolean(answer?.flag?.some(flag => ["recognition_failed", "parse_failed", "no_matching_answer", "recognition_manual_pending"].includes(flag)
    || flag.startsWith("recognition_invalid_fields:")));
}
export function answerReviewNextBlocked(answer?: StudentAnswerInfo): boolean {
  return answerReviewBlocked(answer) || Boolean(answer?.flag?.some(flag => ["recognition_matching_review", "recognition_metadata_review"].includes(flag)));
}

export function studentIdentityIssue(value: string): "required" | "placeholder" | null {
  if (!value?.trim()) return "required";
  // Match the ingestion default exactly; do not reject a teacher's edited name.
  return value.trim() === "[Unknown Student]" ? "placeholder" : null;
}

export function studentIdentityInvalid(student: StudentSubmission): boolean {
  return [student.stu_id, student.stu_name].some(value => studentIdentityIssue(value) !== null);
}

export function duplicateIdentityReview(student: StudentSubmission, sources: SubmissionSourceOutcome[] = []): boolean {
  if (!student.source_id || student.identity_status !== "needs_review" || studentIdentityInvalid(student)) return false;
  const source = sources.find(item => item.source_id === student.source_id);
  if (source?.reason_code !== "duplicate_student_identity") return false;
  const filename = source.file_name.split(/[\\/]/).pop();
  return student.stu_name !== filename && source.student_candidate !== filename;
}

export function studentIdentityReviewBlocked(student: StudentSubmission, sources: SubmissionSourceOutcome[] = []): boolean {
  if (studentIdentityInvalid(student)) return true;
  // Confirming one original with the unsuffixed ID must not bind it to its sibling.
  const matching = sources.filter(source => source.source_id === student.source_id
    || (source.student_candidate === student.stu_id && (!student.source_id || source.reason_code !== "duplicate_student_identity")));
  return Boolean(student.source_id && student.identity_status !== "matched") || matching.some(source => source.resolution_status !== "identity_resolved"
    && (source.status === "identity_needs_review" || source.internal_status === "identity_conflict"));
}
export function submissionReviewBlockers(task: Task | undefined, locale: string, studentId?: string): ReviewBlocker[] {
  return collectSubmissionBlockers(task, locale, studentId, "next");
}

type AnswerDetailLink = (studentId: string, questionId: string) => string;

export function submissionConfirmationBlockers(task: Task | undefined, locale: string, studentId?: string, scope: "all" | "student" = "all", detail?: AnswerDetailLink): ReviewBlocker[] {
  return collectSubmissionBlockers(task, locale, studentId, scope, detail);
}

function collectSubmissionBlockers(task: Task | undefined, locale: string, studentId: string | undefined, scope: "next" | "all" | "student", detail?: AnswerDetailLink): ReviewBlocker[] {
  if (!task) return [];
  const confirming = scope !== "next";
  const zh = locale === "zh-CN";
  const allStudents = Object.values(task.student_data ?? {});
  if (!allStudents.length) return [{ label: zh ? "请先添加学生或填写人数建立学生行" : "Add students or enter a student count first", href: `/tasks/${task.task_id}/submissions#student-count` }];
  const student = allStudents.find(item => item.stu_id === studentId);
  const sources = (task.submission_sources ?? []).filter(source => {
    if (studentId && source.source_id !== student?.source_id && source.student_candidate !== studentId) return false;
    if (source.status === "failed" || source.status === "processing") return true;
    const unresolvedIdentity = source.resolution_status !== "identity_resolved" && (source.status === "identity_needs_review" || source.internal_status === "identity_conflict");
    return unresolvedIdentity && !allStudents.some(item => item.source_id === source.source_id || item.stu_id === source.student_candidate);
  });
  const sourceIssues = sources.map(source => ({ label: `${source.file_name} · ${zh ? "识别未完成，请重试或修正原文件" : "Recognition incomplete; retry or correct the source"}`, href: `/tasks/${task.task_id}/submissions/upload#source-${encodeURIComponent(source.source_id)}` }));
  const students = allStudents.filter(item => !studentId || item.stu_id === studentId);
  const identities = students.filter(item => confirming ? studentIdentityInvalid(item) : studentIdentityReviewBlocked(item, task.submission_sources)).flatMap(item => {
    const fields = [
      ...(studentIdentityIssue(item.stu_name) ? [zh ? "学生姓名" : "student name"] : []),
      ...(studentIdentityIssue(item.stu_id) ? [zh ? "学号" : "student ID"] : []),
    ];
    return (fields.length ? fields : [zh ? "学生姓名、学号" : "student name and ID"]).map(field => ({
      label: `${item.stu_name || item.stu_id} · ${zh ? `请修正${field}` : `Correct the ${field}`}`,
      href: `/tasks/${task.task_id}/students/${encodeURIComponent(item.stu_id)}?identity=edit`,
    }));
  });
  if (scope === "student") return [...sourceIssues, ...identities];
  const answers = students.flatMap(item => item.stu_ans.filter(confirming ? answerReviewBlocked : answerReviewNextBlocked)
    .flatMap(answer => answerReviewNotes(answer, locale, true).filter(note => note.severity === "blocking").map(note => ({
      label: `${item.stu_name || item.stu_id} · ${zh ? `第 ${answer.number || answer.q_id} 题` : `Question ${answer.number || answer.q_id}`} · ${note.label}`,
      href: detail?.(item.stu_id, answer.answer_id ?? answer.q_id)
        ?? `/tasks/${task.task_id}/students/${encodeURIComponent(item.stu_id)}?question=${encodeURIComponent(answer.answer_id ?? answer.q_id)}`,
    }))));
  return [...sourceIssues, ...identities, ...answers];
}

export function answerReviewNotes(answer: StudentAnswerInfo | undefined, locale: string, splitInvalidFields = false, compact = false): Array<{ label: string; severity: "blocking" | "advisory" }> {
  const partial = answer?.review_status === "edited" ? answer.reviewed_field : undefined;
  const saved = answer?.review_status === "confirmed" || (answer?.review_status === "edited" && !partial);
  if (!answer || (saved && !answerReviewNextBlocked(answer))) return [];
  const confidence = confidenceValue(answer.recognition_confidence);
  const metadataOnly = answerMetadataConfirmationAllowed(answer);
  const matchingOnly = answer.flag?.includes("recognition_matching_review");
  const assignmentFlags = ["recognition_matching_advisory", "recognition_matching_review", "question_identifier_conflict", "question_identifier_mismatch", "identifier_mismatch"];
  const flags = (answer.flag ?? []).flatMap(flag => splitInvalidFields && flag.startsWith("recognition_invalid_fields:")
    ? flag.slice("recognition_invalid_fields:".length).split(",").map(field => `recognition_invalid_fields:${field}`) : [flag])
    .filter(flag => !["manual_blank_confirmed", "recognition_needs_review", "recognition_metadata_review", "ocr_only_structure_requires_teacher_review",
    "recognition_very_low_confidence", "very_low_confidence", "recognition_low_confidence", "low_confidence"].includes(flag)
    && !flag.startsWith("recognition_confidence:") && !flag.startsWith("answer_recognition_confidence:")
    && !flag.startsWith("recognition_failed_pages:") && !flag.startsWith("recognition_unprocessed_pages:")
    && !((metadataOnly || matchingOnly) && ["recognition_failed", "recognition_manual_pending"].includes(flag)));
  const required = new Set(["answer_assignment_conflict", "recognition_matching_review", "recognition_failed", "parse_failed", "no_matching_answer", "recognition_manual_pending", "recognition_paused", "recognition_incomplete", "submission_source_empty"]);
  const specificFailure = flags.some(flag => flag.startsWith("recognition_invalid_fields:")
    || ["no_matching_answer", "parse_failed", "recognition_matching_review", "answer_assignment_conflict", "recognition_paused", "recognition_incomplete", "submission_source_empty"].includes(flag));
  const blankRecognitionFailure = !answer.content?.trim() && !specificFailure
    && flags.some(flag => ["recognition_failed", "recognition_manual_pending"].includes(flag));
  const pageFailure = answerReviewNextBlocked(answer) && (blankRecognitionFailure || flags.includes("recognition_incomplete"));
  const directionalBoundary = flags.some(flag => flag === "recognition_boundary_previous_page_failed"
    || flag === "recognition_boundary_next_page_failed");
  const blankWithFailedPages = !answer.content?.trim()
    && answer.flag?.some(flag => flag.startsWith("recognition_failed_pages:"));
  const visibleFlags = flags.filter(flag => (!partial || required.has(flag) || flag.startsWith("recognition_invalid_fields:")
    || (partial === "content" ? assignmentFlags.includes(flag) : !assignmentFlags.includes(flag)))
    && !(directionalBoundary && flag === "recognition_boundary_uncertain")
    && !(pageFailure && ["recognition_failed", "recognition_manual_pending", "recognition_incomplete"].includes(flag))
    && !(flag === "recognition_uncertain" && flags.includes("recognition_boundary_uncertain"))
    && !(specificFailure && ["recognition_failed", "recognition_manual_pending"].includes(flag))
    && !(flag === "recognition_manual_pending" && flags.includes("recognition_failed"))
    && !(flag === "parse_failed" && flags.some(item => item.startsWith("recognition_invalid_fields:"))));
  const lowConfidence = !saved && partial !== "content" && confidence !== null && confidenceNeedsAttention(confidence);
  const unclear = visibleFlags.some(isUnclearAnswerFlag);
  const notes = visibleFlags.filter(flag => !isUnclearAnswerFlag(flag)).map(flag => ({
    label: flag === "recognition_incomplete" ? incompleteSubmissionLabel(answer, locale, compact) : formatSubmissionFlag(flag, locale),
    severity: required.has(flag) || flag.startsWith("recognition_invalid_fields:") ? "blocking" as const : "advisory" as const,
  }));
  if (pageFailure && !flags.includes("submission_source_empty")) notes.unshift({ severity: "blocking", label: incompleteSubmissionLabel(answer, locale, compact) });
  if (unclear || lowConfidence) {
    notes.unshift({ severity: "advisory", label: unclear ? unclearAnswerLabel(locale, lowConfidence ? confidence : undefined)
      : locale === "zh-CN" ? `作答识别置信度较低（${confidence}），建议对照原文件核对。`
        : `Low confidence in the answer transcription (${confidence}). Check it against the original.` });
  }
  const generic = genericAnswerReviewLabel(locale);
  const unique = new Map<string, typeof notes[number]>();
  for (const note of notes) {
    if ((saved || blankWithFailedPages) && note.severity !== "blocking") continue;
    if (note.label === generic && notes.some(other => other.severity === note.severity && other.label !== generic)) continue;
    unique.set(`${note.severity}:${note.label}`, note);
  }
  return [...unique.values()];
}
