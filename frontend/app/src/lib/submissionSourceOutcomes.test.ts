import { describe, expect, it } from "vitest";
import type { SubmissionSourceOutcome } from "@/types";
import { getSubmissionPageErrorLabel, getSubmissionSourceReasonCopy } from "./submissionSourceOutcomes";
import { classifyRecoverableError } from "./taskActionGuards";

it.each(["zh-CN", "en-US"] as const)("explains the separate lossless preparation limit in %s", locale => {
  const copy = getSubmissionSourceReasonCopy(source({ reason_code: "image_response_too_large" }), locale);
  expect(copy.description).toContain("8 MiB");
  expect(copy.description).toMatch(/裁去|crop/i);
  const upload = classifyRecoverableError("image_response_too_large", { locale });
  expect(upload.description).toBe(copy.description);
});

function source(overrides: Partial<SubmissionSourceOutcome>): SubmissionSourceOutcome {
  return {
    source_id: "src-1",
    file_id: "file-1",
    file_name: "student.png",
    content_type: "image/png",
    size_bytes: 1024,
    status: "failed",
    internal_status: "parse_failed",
    reason_code: "submission_parse_failed",
    failure_phase: "recognition",
    retryable: true,
    matched_answer_count: 0,
    unknown_question_ids: [],
    job_id: "job-1",
    attempt: 1,
    created_at: 1,
    ...overrides,
  };
}

describe("submission source reason copy", () => {
  it("keeps the empty-file reason visible during manual review", () => {
    const empty = source({ status: "manual_review", reason_code: "submission_source_empty", size_bytes: 0 });
    expect(getSubmissionSourceReasonCopy(empty, "zh-CN").title).toBe("文件为空，待补交");
    expect(getSubmissionSourceReasonCopy(empty, "en-US").title).toContain("replacement");
  });

  it.each(["zh-CN", "en-US"] as const)("shows how to retry a pixel-limit failure without splitting the submission (%s)", locale => {
    const copy = getSubmissionSourceReasonCopy(source({ reason_code: "image_pixel_limit_exceeded", retryable: false }), locale);
    expect(copy.title).toBe(locale === "zh-CN" ? "图片尺寸超过上限" : "Image dimensions exceed the limit");
    expect(copy.description).toBe(locale === "zh-CN"
      ? "请缩小图片尺寸后重新上传。"
      : "Resize the image to smaller dimensions, then upload it again.");
  });

  it.each(["zh-CN", "en-US"] as const)("explains the shared allowance for the current period (%s)", locale => {
    const item = source({ reason_code: "shared_pool_weekly_limit_reached" });
    const copy = getSubmissionSourceReasonCopy(item, locale);
    expect(copy.description).toBe(locale === "zh-CN"
      ? "已开放的共享模型共用你本期的额度。"
      : "Available shared models use your allowance for the current period.");
  });

  it.each(["zh-CN", "en-US"] as const)("explains saved partial transcriptions on both failure cards (%s)", locale => {
    const pages = { total_pages: 2, processed_pages: [1, 2], failed_pages: [], unprocessed_pages: [], page_errors: [] };
    const item = source({ page_diagnostics: pages, answer_diagnostics: [
      { q_id: "q1", number: "1.1.5", has_content: true, flag: ["unclear_text", "recognition_matching_advisory"] },
      { q_id: "q2", number: "1.1.7", has_content: true, flag: ["unclear_text"] },
      { q_id: "q3", number: "1.1.9", has_content: true, flag: ["unclear_text", "recognition_incomplete"] },
    ] });
    const copy = getSubmissionSourceReasonCopy(item, locale);
    expect(copy.description).toContain("1.1.5, 1.1.9");
    expect(copy.description).not.toContain("1.1.7");
    expect(classifyRecoverableError("submission_parse_failed", { locale, jobId: item.job_id, submissionSources: [item] }).description).toBe(copy.description);
    expect(classifyRecoverableError("submission_parse_failed", { locale, jobId: "other", submissionSources: [item] }).description).not.toContain("1.1.5");
    expect(getSubmissionSourceReasonCopy({ ...item, page_diagnostics: { ...pages, failed_pages: [2] } }, locale).description).not.toContain("1.1.5");
  });

  it.each(["zh-CN", "en-US"] as const)("uses the same teacher page truncation reason on the file and retry card in %s", locale => {
    const code = "teacher_page_output_truncated";
    const copy = getSubmissionSourceReasonCopy(source({ reason_code: code }), locale);
    expect(copy.title).toBe(locale === "zh-CN" ? "资料识别输出达到上限" : "Source transcription reached its output limit");
    expect(classifyRecoverableError(code, { locale })).toMatchObject({ ...copy, actionKind: "retry" });
  });

  it.each([
    ["pdf_render_limit_exceeded", "PDF 页面转图超出限制", "PDF page rendering exceeded its limit"],
    ["pdf_structure_limit_exceeded", "PDF 页面结构无法完整读取", "The PDF page structure could not be read"],
  ])("shows the local cause of %s on the file, page and retry card", (code, zh, en) => {
    for (const locale of ["zh-CN", "en-US"] as const) {
      const item = source({ reason_code: code, failure_phase: "source_read" });
      const title = locale === "zh-CN" ? zh : en;
      const copy = getSubmissionSourceReasonCopy(item, locale);
      expect(copy.title).toBe(title);
      expect(copy.nextStep).toContain(locale === "zh-CN" ? "人工继续处理" : "continue manually");
      expect(getSubmissionPageErrorLabel(item, { page: 1, error_code: code }, locale)).toContain(title);
      const recovery = classifyRecoverableError(code, { locale });
      expect(recovery).toMatchObject({ title, actionKind: "retry" });
      expect(recovery.description).toContain(copy.description);
      expect(recovery.description).toContain(copy.nextStep);
    }
  });

  it.each(["failed", "manual_review"] as const)("explains how to repackage a multi-source submission (%s)", status => {
    const issue = source({status, reason_code: "submission_programming_multiple_files", requires_reupload: true});
    expect(getSubmissionSourceReasonCopy(issue, "zh-CN").description).toContain("每题一份独立源码");
    expect(getSubmissionSourceReasonCopy(issue, "en-US").description).toContain("one self-contained source file per question");
  });

  describe.each([
    {
      code: "question_preparation_time_limit_reached",
      title: ["本次题目处理已达到有效处理时限", "This question preparation run reached its active processing limit"],
      duration: ["有效处理时限，排队不计时", "active processing limit, excluding queue time"],
      saved: ["已保存的题干、参考答案和评分标准会保留", "Saved question text, reference answers, and rubrics are retained"],
      nextStep: ["可重试未完成部分，或人工核对并补齐。", "Retry unfinished work, or review and complete it manually."],
    },
    {
      code: "question_preparation_wall_time_limit_reached",
      title: ["本次题目处理已达到总时限", "This question preparation run reached its total time limit"],
      duration: ["总时限，从开始执行起，包含等待、重试及保存时间", "total time limit, measured from the start of execution, including waits, retries and saving"],
      saved: ["已保存的题干、参考答案和评分标准会保留", "Saved question text, reference answers, and rubrics are retained"],
      nextStep: ["可重试未完成部分，或人工核对并补齐。", "Retry unfinished work, or review and complete it manually."],
    },
    {
      code: "grading_time_limit_reached",
      title: ["本次批改已达到有效处理时限", "This grading run reached its active processing limit"],
      duration: ["有效处理时限，排队不计时", "active processing limit, excluding queue time"],
      saved: ["已保存的批改结果会保留", "Saved grading results are retained"],
      nextStep: ["可重试失败项，或人工核对并补齐分数。", "Retry failed items, or review and complete the scores manually."],
    },
    {
      code: "grading_wall_time_limit_reached",
      title: ["本次批改已达到总时限", "This grading run reached its total time limit"],
      duration: ["总时限，从开始执行起，包含等待、重试及保存时间", "total time limit, measured from the start of execution, including waits, retries and saving"],
      saved: ["已保存的批改结果会保留", "Saved grading results are retained"],
      nextStep: ["可重试失败项，或人工核对并补齐分数。", "Retry failed items, or review and complete the scores manually."],
    },
  ])("$code", ({ code, title, duration, saved, nextStep }) => {
    it.each(["zh-CN", "en-US"] as const)("explains the task, deadline, retained work, and continuation options (%s)", locale => {
      const index = locale === "zh-CN" ? 0 : 1;
      const copy = getSubmissionSourceReasonCopy(source({ reason_code: code }), locale);
      expect(copy.title).toBe(title[index]);
      expect(copy.description).toContain(duration[index]);
      expect(copy.description).toContain(saved[index]);
      expect(copy.nextStep).toBe(nextStep[index]);
      expect(JSON.stringify(copy)).not.toMatch(/_time_limit_reached|管理员|administrator/);
    });

    it.each(["zh-CN", "en-US"] as const)("labels the page using its own deadline rather than the source reason (%s)", locale => {
      const item = source({ reason_code: "provider_submit_uncertain" });
      const label = getSubmissionPageErrorLabel(item, { page: 2, error_code: code, status_code: 504 }, locale);
      expect(label).toBe(locale === "zh-CN" ? `第 2 页：${title[0]} (HTTP 504)` : `Page 2: ${title[1]} (HTTP 504)`);
      expect(label).not.toContain(code);
    });
  });

  it.each(["zh-CN", "en-US"] as const)("explains work-time exhaustion and both continuation options (%s)", locale => {
    const copy = getSubmissionSourceReasonCopy(source({ reason_code: "submission_time_limit_reached" }), locale);
    expect(copy.description).toContain(locale === "zh-CN" ? "有效处理时限，排队不计时" : "active processing limit, excluding queue time");
    expect(copy.nextStep).toContain(locale === "zh-CN" ? "人工继续处理" : "continue manually");
    expect(JSON.stringify(copy)).not.toMatch(/管理员|administrator/);
  });

  it.each(["zh-CN", "en-US"] as const)("explains the total deadline measured from the start of execution, including waits, retries and saving (%s)", locale => {
    const item = source({ reason_code: "submission_wall_time_limit_reached" });
    const copy = getSubmissionSourceReasonCopy(item, locale);
    expect(copy.description).toContain(locale === "zh-CN" ? "总时限，从开始执行起，包含等待、重试及保存时间" : "total time limit, measured from the start of execution, including waits, retries and saving");
    expect(copy.description).toContain(locale === "zh-CN" ? "结构化作答已保留" : "structured answers are retained");
    expect(copy.nextStep).toContain(locale === "zh-CN" ? "重试失败项" : "Retry failed files");
    expect(copy.nextStep).toContain(locale === "zh-CN" ? "人工继续处理" : "continue manually");
    expect(getSubmissionPageErrorLabel(item, { page: 2, error_code: item.reason_code! }, locale)).toContain(copy.title);
  });

  it.each(["zh-CN", "en-US"] as const)("does not diagnose a database outage from a generic save failure (%s)", locale => {
    const copy = getSubmissionSourceReasonCopy(source({ reason_code: "submission_outcome_persistence_failed" }), locale);
    expect(copy.nextStep).toContain(locale === "zh-CN" ? "先重试失败项" : "Retry failed files first");
    expect(copy.nextStep).toContain(locale === "zh-CN" ? "再次保存失败" : "saving fails again");
    expect(JSON.stringify(copy)).not.toMatch(/数据库|database/);
  });

  it.each(["zh-CN", "en-US"] as const)("keeps local PDF failures actionable and distinct from model failures (%s)", (locale) => {
    for (const reason_code of ["pdf_evidence_busy", "source_extent_unavailable", "recognition_response_invalid"]) {
      const item = source({ reason_code });
      const copy = getSubmissionSourceReasonCopy(item, locale);
      expect(copy.nextStep).toContain(locale === "zh-CN" ? "重试失败项" : "Retry failed files");
      expect(JSON.stringify(copy)).not.toMatch(/管理员|administrator/);
      expect(getSubmissionPageErrorLabel(item, { page: 1, error_code: reason_code }, locale)).toContain(copy.title);
    }
    const local = getSubmissionSourceReasonCopy(source({ reason_code: "pdf_evidence_busy" }), locale);
    expect(local.description).toContain(locale === "zh-CN" ? "不是模型服务报错" : "not a model-service error");
    const invalid = getSubmissionSourceReasonCopy(source({ reason_code: "recognition_response_invalid" }), locale);
    expect(invalid.description).toContain(locale === "zh-CN" ? "不表示学生答错" : "does not mean the student's answer is wrong");
  });

  it.each([
    ["source_docx_incomplete", "DOCX 内容尚未完整读取", "DOCX reading is incomplete"],
    ["source_docx_busy", "DOCX 读取正忙", "DOCX extraction is busy"],
    ["source_docx_timeout", "DOCX 读取超时", "DOCX extraction timed out"],
  ])("routes %s to actionable DOCX guidance instead of generic failure", (code, zhTitle, enTitle) => {
    for (const [locale, title] of [["zh-CN", zhTitle], ["en-US", enTitle]] as const) {
      const copy = getSubmissionSourceReasonCopy(source({ reason_code: code, failure_phase: "source_read" }), locale);
      expect(copy.title).toBe(title);
      expect(copy.description).toContain(locale === "zh-CN" ? "不是学生答错" : "not a student mistake");
      expect(copy.nextStep?.trim().length).toBeGreaterThan(0);
    }
  });

  it("describes incomplete pages in the submission workflow", () => {
    const item = source({ reason_code: "question_source_incomplete" });
    const zh = getSubmissionSourceReasonCopy(item, "zh-CN");
    const en = getSubmissionSourceReasonCopy(item, "en-US");
    expect(zh.description).toContain("部分页面尚未读完");
    expect(zh.description).not.toContain("题目生成");
    expect(en.description).toContain("Some pages could not be read");
    expect(en.description).not.toContain("question generation");
    expect(zh.nextStep).toContain("文件与模型设置未变时");
    expect(en.nextStep).toContain("if the file and model settings are unchanged");
  });

  it("shows the actual page error without deriving an HTTP code from it", () => {
    const item = source({ reason_code: "provider_submit_uncertain" });
    const error = { page: 2, error_code: "provider_upstream_unavailable" };
    expect(getSubmissionPageErrorLabel(item, error, "zh-CN")).toBe("第 2 页：模型服务暂时不可用");
    expect(getSubmissionPageErrorLabel(item, { ...error, status_code: 503 }, "en-US")).toBe("Page 2: The model service is temporarily unavailable (HTTP 503)");
    expect(getSubmissionSourceReasonCopy(item, "zh-CN").nextStep).toContain("已保留原文件和已完成的识别结果");
    for (const status_code of [null, 0, 999, Number.NaN]) {
      expect(getSubmissionPageErrorLabel(item, { ...error, status_code }, "en-US")).not.toContain("HTTP");
    }
    expect(getSubmissionPageErrorLabel(item, { page: 3, error_code: "unrecognized_code" }, "zh-CN")).toContain("该页尚未成功识别");
  });

  it.each(["zh-CN", "en-US"] as const)("explains that local capacity pressure leaves the request unsent (%s)", (locale) => {
    const copy = getSubmissionSourceReasonCopy(source({
      reason_code: "provider_capacity_unavailable",
      failure_phase: "ocr",
    }), locale);

    expect(copy.description).toContain(locale === "zh-CN" ? "尚未向模型发送本次请求" : "this request was not sent to the model");
    expect(copy.description).toContain(locale === "zh-CN" ? "任务资料已保留" : "Your task data is preserved");
    expect(copy.nextStep).toContain(locale === "zh-CN" ? "稍后重试" : "Retry later");
  });

  it.each(["zh-CN", "en-US"] as const)("labels an unsent page request separately from the source's uncertain request (%s)", (locale) => {
    const item = source({ reason_code: "provider_submit_uncertain" });
    const label = getSubmissionPageErrorLabel(item, { page: 2, error_code: "provider_capacity_unavailable" }, locale);

    expect(label).toBe(locale === "zh-CN" ? "第 2 页：等待调用资源超时" : "Page 2: Timed out waiting for model capacity");
    expect(getSubmissionSourceReasonCopy(item, locale).nextStep).toBe(locale === "zh-CN"
      ? "已保留原文件和已完成的识别结果。" : "The source and completed recognition results are retained.");
  });

  it.each([
    ["invalid_source_role", "资料角色无法识别", "The source role is not recognized"],
    ["programming_tests_json_invalid", "编程测试 JSON 无效", "Programming-test JSON is invalid"],
    ["source_docx_invalid", "DOCX 文件结构无效", "The DOCX structure is invalid"],
    ["source_empty", "文件为空", "The file is empty"],
    ["source_filename_too_long", "文件名过长", "The filename is too long"],
    ["source_too_large", "文件超过上传上限", "The file exceeds the upload limit"],
    ["source_type_not_allowed", "此角色不允许该文件类型", "This file type is not allowed for this role"],
    ["submission_source_type_not_allowed", "学生作答不允许该文件类型", "This file type is not allowed for student submissions"],
  ])("routes upload-contract reason %s to actionable bilingual guidance", (code, zhTitle, enTitle) => {
    for (const [locale, title] of [["zh-CN", zhTitle], ["en-US", enTitle]] as const) {
      const copy = getSubmissionSourceReasonCopy(source({ reason_code: code, failure_phase: "source_read" }), locale);
      expect(copy.title).toBe(title);
      expect(copy.description.trim().length).toBeGreaterThan(0);
      expect(copy.nextStep?.trim().length).toBeGreaterThan(0);
    }
  });

  it.each(["zh-CN", "en-US"] as const)("explains the OCR role prohibition without granting an opt-in in %s", (locale) => {
    const copy = getSubmissionSourceReasonCopy(source({
      reason_code: "material_ocr_not_allowed_for_role", failure_phase: "source_read", retryable: false,
    }), locale);
    expect(copy.title).toBe(locale === "zh-CN" ? "此类资料不允许 OCR" : "OCR is not allowed for this material role");
    expect(copy.description).toMatch(locale === "zh-CN" ? /评分标准.*编程测试/ : /rubrics.*programming tests/i);
    expect(copy.nextStep).toContain("PDF");
    expect(copy.nextStep).toContain("TXT");
    expect(copy.nextStep).toContain("MD");
    expect(copy.nextStep).toContain("JSON");
    expect(copy.nextStep).not.toMatch(/启用|开启|enable|switch.*model/i);
  });

  it.each([
    ["shared_pool_daily_limit_reached", "recognition", "共享模型日额度已用完。", "Shared model daily allowance exhausted."],
    ["shared_pool_disabled", "recognition", "平台共享模型当前关闭。", "The shared model pool is disabled."],
    ["question_source_pages_out_of_range", "source_read", "请调整识别范围", "Adjust the recognition scope"],
    ["question_source_incomplete", "source_read", "资料尚未完整读取", "Source reading is incomplete"],
    ["provider_overloaded", "ocr", "OCR：模型服务当前拥堵", "OCR: The model service is busy"],
    [
      "submission_model_field_too_long",
      "structured_parse",
      "识别结果格式有误",
      "The recognition result has an invalid format",
    ],
    [
      "submission_outcome_persistence_failed",
      "outcome_persistence",
      "逐文件识别结果保存未完成",
      "Per-file outcomes were not fully saved",
    ],
    [
      "student_identity_conflict",
      "identity",
      "学生身份发生冲突",
      "The student identity conflicts",
    ],
    [
      "submission_source_content_type_mismatch",
      "source_read",
      "文件内容与扩展名或类型不一致",
      "The file contents do not match its name or declared type",
    ],
    [
      "pdf_extraction_busy",
      "source_read",
      "PDF 读取服务正忙",
      "PDF extraction is busy",
    ],
    [
      "submission_archive_member_too_large",
      "archive",
      "压缩包中的这份文件过大",
      "This archive member is too large",
    ],
    [
      "submission_archive_member_unreadable",
      "archive",
      "压缩包中的这份文件无法读取",
      "This archive member could not be read",
    ],
    [
      "submission_archive_member_unsafe_path",
      "archive",
      "压缩包成员路径不安全",
      "This archive member has an unsafe path",
    ],
    [
      "provider_endpoint_non_public_address",
      "ocr",
      "OCR：中转站域名解析到非公网地址",
      "OCR: The relay hostname resolved to a non-public address",
    ],
  ])("has exact bilingual copy for newly public reason %s", (
    reasonCode,
    failurePhase,
    expectedZhTitle,
    expectedEnTitle,
  ) => {
    const overrides: Partial<SubmissionSourceOutcome> = {
      reason_code: reasonCode,
      failure_phase: failurePhase,
    };
    if (reasonCode === "student_identity_conflict") {
      overrides.status = "identity_needs_review";
      overrides.internal_status = "identity_conflict";
      overrides.student_candidate = "S008";
    }

    const zhCopy = getSubmissionSourceReasonCopy(source(overrides), "zh-CN");
    const enCopy = getSubmissionSourceReasonCopy(source(overrides), "en-US");

    expect(zhCopy.title).toBe(expectedZhTitle);
    expect(enCopy.title).toBe(expectedEnTitle);
    expect(zhCopy.title).not.toBe("这份作答未完成识别");
    expect(enCopy.title).not.toBe("This submission was not recognized");
    expect(zhCopy.description).not.toBe("");
    expect(enCopy.description).not.toBe("");
    expect(zhCopy.nextStep).not.toBe("");
    expect(enCopy.nextStep).not.toBe("");
  });

  it("distinguishes a selected model's vision rejection from a missing model", () => {
    const copy = getSubmissionSourceReasonCopy(source({
      reason_code: "provider_vision_not_supported",
      failure_phase: "ocr",
    }), "zh-CN");

    expect(copy.title).toContain("图片读取未完成");
    expect(copy.description).toContain("已保留");
    expect(copy.nextStep).toContain("验证图片能力");
  });

  it("identifies a provider timeout in the OCR phase as an OCR model failure", () => {
    const zhCopy = getSubmissionSourceReasonCopy(source({
      reason_code: "provider_timeout",
      failure_phase: "ocr",
    }), "zh-CN");
    const enCopy = getSubmissionSourceReasonCopy(source({
      reason_code: "provider_timeout",
      failure_phase: "ocr",
    }), "en-US");

    expect(zhCopy.title).toBe("OCR：模型响应超时");
    expect(zhCopy.description).toContain("OCR 模型调用");
    expect(enCopy.title).toBe("OCR: The model timed out");
  });

  it("states that no_matching_answer is not a wrong student answer", () => {
    const copy = getSubmissionSourceReasonCopy(source({
      internal_status: "no_matching_answer",
      reason_code: "no_matching_answer",
      failure_phase: "question_matching",
      unknown_question_ids: ["q99"],
    }), "zh-CN");

    expect(copy.description).toContain("题号与当前任务不匹配");
    expect(copy.description).toContain("核对文件和题号");
    expect(copy.nextStep).toContain("q99");
  });

  it("distinguishes no detected answers from unmatched question IDs", () => {
    const copy = getSubmissionSourceReasonCopy(source({
      internal_status: "no_matching_answer",
      reason_code: "no_answer_content_detected",
      failure_phase: "answer_detection",
    }), "zh-CN");

    expect(copy.title).toContain("没有提取到任何作答内容");
    expect(copy.description).toContain("未找到作答内容");
    expect(copy.description).toContain("空白页、封面或不完整");
  });

  it("explains that duplicate identities preserve both files", () => {
    const copy = getSubmissionSourceReasonCopy(source({
      status: "identity_needs_review",
      internal_status: "identity_conflict",
      reason_code: "duplicate_student_identity",
      failure_phase: "identity",
      student_candidate: "S003",
    }), "zh-CN");

    expect(copy.description).toContain("没有用后一份覆盖前一份");
    expect(copy.nextStep).toContain("修正身份");
  });
});


it.each(["zh-CN", "en-US"] as const)("zero quota source reports no allowance rather than exhaustion (%s)", locale => {
  const copy = getSubmissionSourceReasonCopy(source({ reason_code: "provider_zero_quota" }), locale);
  expect(JSON.stringify(copy)).toContain(locale === "zh-CN" ? "当前无可用配额" : "No quota is currently available");
  expect(JSON.stringify(copy)).not.toMatch(/已用完|耗尽|exhausted|midnight/);
});

it.each(["zh-CN", "en-US"] as const)("explains retained archives on infrastructure failures (%s)", locale => {
  const copy = getSubmissionSourceReasonCopy(source({ reason_code: "submission_archive_processing_unavailable", failure_phase: "archive", retryable: true }), locale);
  expect(copy.description).toContain(locale === "zh-CN" ? "原文件已保留" : "original is preserved");
  expect(copy.description).toContain(locale === "zh-CN" ? "本轮尚未进入作答识别" : "Recognition did not start");
  expect(copy.nextStep).toContain(locale === "zh-CN" ? "稍后重试" : "Retry later");
});


it("uses the saved question diagnostics for incomplete content without reclassifying unrelated files", () => {
  const item = source({ job_id: "current", reason_code: "submission_parse_invalid",
    answer_diagnostics: [{ q_id: "q3", number: "1.1.20", has_content: true,
      flag: ["recognition_incomplete", "recognition_invalid_fields:content"] }] });
  const copy = getSubmissionSourceReasonCopy(item, "zh-CN");
  expect(copy.title).toBe("部分题目的作答内容未完整识别");
  expect(copy.description).toContain("1.1.20");
  for (const locale of ["zh-CN", "en-US"] as const) {
    expect(classifyRecoverableError("submission_parse_invalid", { locale, jobId: "current", submissionSources: [item] }))
      .toMatchObject({ title: getSubmissionSourceReasonCopy(item, locale).title, actionKind: "retry" });
  }
  expect(classifyRecoverableError("submission_parse_invalid", { jobId: "other", submissionSources: [item] }).description)
    .not.toContain("1.1.20");
});


it("asks the teacher to verify a doubtful blank against the original", () => {
  const record = source({ reason_code: "submission_parse_invalid", answer_diagnostics: [{
    q_id: "q1", number: "1.1.5", has_content: false, recognition_confidence: .98,
    flag: ["recognition_incomplete", "recognition_manual_pending", "recognition_invalid_fields:content"],
  }] });
  const copy = getSubmissionSourceReasonCopy(record, "zh-CN");
  expect(copy.title).toContain("暂未确认是否空白");
  expect(copy.description).toContain("1.1.5");
});
