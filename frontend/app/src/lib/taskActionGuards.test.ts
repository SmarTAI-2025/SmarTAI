import { describe, expect, it } from "vitest";
import { APIError } from "@/api/client";
import type { ProviderFailure } from "@/types";
import {
  backgroundErrorTitle,
  classifyRecoverableError,
  isCurrentResultArtifactReady,
  isWorkflowRevisionConflictCode,
} from "./taskActionGuards";

describe("task contract compatibility", () => {
  it("explains a skipped vision call with or without page details", () => {
    const code = "material_ocr_confirmation_required";
    expect(classifyRecoverableError(code).description).toContain("这份资料需要图片识别");
    const error = new APIError(422, code, { detail: { code, failed_pages: [2, 2, 4, -1] } });
    const info = classifyRecoverableError(error, { locale: "en-US", taskId: "a" });
    expect(info.description).toContain("did not receive PDF pages 2, 4");
    expect(info.actionHref).toBe("/tasks/a/upload/problems");
  });

  it.each(["zh-CN", "en-US"] as const)("requests an upload when the original cannot be restored (%s)", locale => {
    const info = classifyRecoverableError("submission_retry_source_unavailable", { locale });
    expect(info).toMatchObject({ actionKind: "reupload", retryUnavailable: true });
    expect(info.description).toContain("ZIP");
  });

  it.each([
    ["question_rubric_review_failed", "评分标准未通过复核", "Scoring criteria did not pass review"],
    ["question_materials_not_generated", "标答和评分标准未生成", "Reference answer and rubric were not generated"],
  ])("distinguishes missing and rejected rubric recovery for %s", (code, zh, en) => {
    expect(classifyRecoverableError(code)).toMatchObject({ title: zh, actionKind: "retry", tone: "danger" });
    expect(classifyRecoverableError(code, { locale: "en-US" }).title).toBe(en);
  });
  it.each(["zh-CN", "en-US"] as const)("keeps shared provider quota and permission failures provider-neutral (%s)", locale => {
    for (const code of ["provider_quota_exceeded", "provider_permission_denied"]) {
      for (const error of [code, new APIError(422, "private diagnostic", { detail: { code } })]) {
        const info = classifyRecoverableError(error, { locale });
        expect(info.actionKind).toBe("byok");
        expect(info.title + info.description).not.toMatch(/OCR|百度|Baidu|private diagnostic/i);
        expect(info.description).toMatch(locale === "zh-CN" ? /服务商/ : /provider/);
        if (code === "provider_quota_exceeded") {
          expect(info.description).toMatch(locale === "zh-CN" ? /切换模型/ : /switch models/);
          expect(info.showUsageLinks).toBe(true);
        }
      }
    }
    const ocr = classifyRecoverableError("ocr_credential_not_found", { locale });
    expect(ocr.description).toMatch(locale === "zh-CN" ? /百度 Unlimited-OCR/ : /Baidu Unlimited-OCR/);
  });

  it.each(["zh-CN", "en-US"] as const)("shows the single-source packaging correction (%s)", locale => {
    const info = classifyRecoverableError("submission_programming_multiple_files", { locale });
    expect(info.actionKind).toBe("reupload");
    expect(info.description).toContain(locale === "zh-CN" ? "每题一份独立源码" : "one self-contained source file per question");
  });

  it.each(["pdf_evidence_busy", "source_extent_unavailable"])("offers retained-result retry for local PDF failure %s", code => {
    for (const locale of ["zh-CN", "en-US"] as const) {
      const info = classifyRecoverableError(code, { locale });
      expect(info.actionKind).toBe("retry");
      expect(info.description).toContain(locale === "zh-CN" ? "已保存结果会保留" : "saved results are retained");
      expect(info.description).not.toMatch(/管理员|administrator/);
    }
  });

  it.each(["zh-CN", "en-US"] as const)("retires implicit saved-text organization without offering a model retry (%s)", locale => {
    const info = classifyRecoverableError("saved_text_recovery_retired", { locale });
    expect(info.retryUnavailable).toBe(true);
    expect(info.description).toContain(locale === "zh-CN" ? "新建任务" : "Create a new task");
    expect(info.actionHref).toBe("/tasks/new");
  });
  it.each(["question_preparation_artifact_invalid", "question_preparation_artifact_conflict"])("explains retained recognition content for %s in both languages", code => {
    for (const locale of ["zh-CN", "en-US"] as const) {
      const info = classifyRecoverableError(code, { locale });
      expect(info.title).toBe(locale === "zh-CN" ? "题目结果保存或恢复未完成" : "Question results could not be saved or restored");
      expect(info.description).toContain(locale === "zh-CN" ? "已保存的识别内容仍保留" : "Saved recognition content is retained");
      expect(info.actionKind).toBe("retry");
    }
  });
  it.each(["zh-CN", "en-US"] as const)("routes required transcription repairs to review (%s)", (locale) => {
    const result = classifyRecoverableError("submission_recognition_blocked", { locale, taskId: "task" });
    expect(result.actionHref).toBe("/tasks/task/submissions");
    expect(result.tone).toBe("danger");
    expect(result.description).toContain(locale === "zh-CN" ? "补齐识别失败" : "Repair failed transcriptions");
  });
  it.each(["zh-CN", "en-US"] as const)("identifies local capacity pressure without blaming the model (%s)", (locale) => {
    const info = classifyRecoverableError("provider_capacity_unavailable", { locale });
    expect(info.actionKind).toBe("retry");
    expect(info.description).toContain(locale === "zh-CN" ? "尚未向模型发送" : "not sent to the model");
  });
  it.each([
    [{ max_side: 8192 }, "最长边超过 8192", "longest image edge exceeds 8192"],
    [{ max_pixels: 16000000 }, "宽 × 高）超过 16,000,000", "16,000,000 total pixels"],
    [{ max_pixels: 30000000 }, "宽 × 高）超过 30,000,000", "30,000,000 total pixels"],
    [{}, "总像素（宽 × 高）或最长边", "total pixel count or longest image edge"],
  ] as const)("uses the image limit reported by the upload service", (detail, zh, en) => {
    const error = new APIError(413, "image_pixel_limit_exceeded", { detail: { code: "image_pixel_limit_exceeded", ...detail } });
    expect(classifyRecoverableError(error).description).toContain(zh);
    expect(classifyRecoverableError(error, { locale: "en-US" }).description).toContain(en);
  });

  it("offers scope correction without claiming a missing question was recognized", () => {
    const info = classifyRecoverableError("question_targets_incomplete", { locale: "zh-CN", taskId: "task" });
    expect(info.title).toBe("未找齐指定题目");
    expect(info.description).toContain("题号");
    expect(info.description).toContain("已上传资料仍保留");
  });
  it.each(["zh-CN", "en-US"] as const)("explains failed question extraction while preserving retry and hiding raw text (%s)", (locale) => {
    for (const error of ["problem_extraction_failed", new APIError(422, "private extraction diagnostic", {
      detail: { code: "problem_extraction_failed" },
    })]) {
      const info = classifyRecoverableError(error, { locale, taskId: "task" });
      expect(info.title).toBe(locale === "zh-CN" ? "题目准备未完成" : "Question preparation did not complete");
      expect(info.description).toBe(locale === "zh-CN"
        ? "请检查原文件和识别描述后重试，也可以人工继续补充题目。"
        : "Check the source file and recognition instructions, then retry, or continue manually to add questions.");
      expect(info.actionKind).toBe("retry");
      expect(info.actionLabel).toBe(locale === "zh-CN" ? "重新尝试" : "Try again");
      expect(info.actionHref).toBeUndefined();
      expect(info.tone).toBe("danger");
      expect(info.description).not.toContain("private extraction diagnostic");
    }
  });
  it("explains recitation with the failed page instead of blaming image support", () => {
    const info = classifyRecoverableError(new APIError(422, "provider_recitation_blocked", {
      detail: { code: "provider_recitation_blocked", failed_pages: [8], processed_pages: [1, 2, 3] },
    }), { locale: "zh-CN", returnTo: "/tasks/test/upload/problems" });
    expect(info.description).toContain("PDF 第 8 页");
    expect(info.description).toContain("RECITATION");
    expect(info.description).toContain("不代表模型缺少图片能力");
    expect(info.actionLabel).toBe("更换模型");
    expect(info.actionHref).toContain("returnTo=");
  });
  it("routes uncertain transcription to the existing answer review", () => {
    const result = classifyRecoverableError(new APIError(409, "submission_recognition_needs_review", {
      detail: { code: "submission_recognition_needs_review" },
    }), { locale: "en-US", taskId: "task" });
    expect(result.actionHref).toContain("submissions?filter=review");
    expect(result.description).toContain("flagged answers");
  });
  it.each(["target_location_needs_hint", "target_selection_limit_exceeded", "recognition_budget_exhausted", "recognition_timeout"])(
    "offers range adjustment for %s without claiming a fresh submit", (code) => {
      const result = classifyRecoverableError(new APIError(422, code, { detail: { code } }), { locale: "en-US" });
      expect(result.title).toBe("Recognition coverage is incomplete");
      expect(result.description).toContain("no extra paid calls");
    },
  );
  it("keeps concurrent recognition on a refresh action", () => {
    const result = classifyRecoverableError(new APIError(422, "recognition_already_running", {
      detail: { code: "recognition_already_running" },
    }), { locale: "en-US", taskId: "task" });
    expect(result.actionKind).toBe("refresh");
    expect(result.description).toContain("Check its progress");
  });
  it.each(["stale_revision", "task_workflow_changed", "version_conflict", "workflow_revision_conflict"])(
    "treats %s as a workflow revision conflict",
    (code) => {
      expect(isWorkflowRevisionConflictCode(code)).toBe(true);
    },
  );

  it("does not expose current downloads while the formal result is dirty", () => {
    expect(isCurrentResultArtifactReady({
      finalResultDirty: true,
      status: "ready",
      fileCount: 5,
    })).toBe(false);
  });

  it("exposes ready artifacts only for a clean version with files", () => {
    expect(isCurrentResultArtifactReady({
      finalResultDirty: false,
      status: "ready",
      fileCount: 5,
    })).toBe(true);
    expect(isCurrentResultArtifactReady({
      finalResultDirty: false,
      status: "ready",
      fileCount: 0,
    })).toBe(false);
  });
});

describe("grading retry recovery guidance", () => {
  it("routes missing questions to the exact preparation stage", () => {
    const info = classifyRecoverableError(
      new APIError(409, "questions_required", {
        detail: { code: "questions_required" },
      }),
      { locale: "en-US", taskId: "task-1" },
    );

    expect(info.title).toBe("This task has no questions to grade");
    expect(info.actionHref).toBe("/tasks/task-1/upload/problems");
    expect(info.actionKind).toBe("reupload");
  });

  it("routes an explicit recognition failure to its domain instead of a generic 409 refresh", () => {
    const info = classifyRecoverableError(
      new APIError(409, "submission_sources_failed", {
        detail: { code: "submission_sources_failed" },
      }),
      { locale: "en-US", taskId: "task-1" },
    );

    expect(info.title).toBe("Some submissions failed recognition");
    expect(info.actionHref).toBe("/tasks/task-1/submissions/progress");
    expect(info.title).not.toContain("state has changed");
  });

  it("routes unresolved identity to submission review", () => {
    const info = classifyRecoverableError(
      new APIError(409, "submission_identities_unresolved", {
        detail: { code: "submission_identities_unresolved" },
      }),
      { locale: "en-US", taskId: "task-1" },
    );

    expect(info.actionHref).toBe("/tasks/task-1/submissions");
    expect(info.actionLabel).toBe("Review student identities");
  });

  it("keeps workflow busy domain-specific while still offering refresh", () => {
    const info = classifyRecoverableError(
      new APIError(409, "workflow_busy", {
        detail: { code: "workflow_busy" },
      }),
      { locale: "en-US", taskId: "task-1" },
    );

    expect(info.title).toBe("The task is still processing");
    expect(info.actionKind).toBe("refresh");
  });

  it("does not mislabel an unknown 409 as a revision conflict", () => {
    const info = classifyRecoverableError(
      new APIError(409, "domain_conflict", {
        detail: { code: "domain_conflict" },
      }),
      { locale: "en-US", taskId: "task-1" },
    );

    expect(info.title).toBe("This action did not complete");
    expect(info.actionKind).toBe("retry");
  });

  it("uses task-state copy only for an actual workflow revision conflict", () => {
    const info = classifyRecoverableError(
      new APIError(409, "workflow_revision_conflict", {
        detail: { code: "workflow_revision_conflict" },
      }),
      { locale: "en-US", taskId: "task-1" },
    );

    expect(info.title).toBe("The task state has changed");
    expect(info.actionKind).toBe("refresh");
  });
});

describe("question source recovery guidance", () => {
  it("routes a missing vision provider to BYOK before a job starts", () => {
    const info = classifyRecoverableError(
      new APIError(422, "vision_provider_required", {
        detail: { code: "vision_provider_required" },
      }),
      { locale: "zh-CN", returnTo: "/tasks/task-1/upload/problems" },
    );

    expect(info.actionKind).toBe("byok");
    expect(info.actionHref).toContain("/settings/byok");
    expect(info.description).toContain("支持图片识别的模型");
  });

  it("routes role or MIME rejection back to file selection", () => {
    const info = classifyRecoverableError(
      new APIError(415, "source_type_not_allowed", {
        detail: { code: "source_type_not_allowed" },
      }),
      { locale: "zh-CN" },
    );

    expect(info.actionKind).toBe("reupload");
    expect(info.actionLabel).toBe("重新选择文件");
  });

  it("explains the exact file-size limit instead of reporting a format problem", () => {
    const info = classifyRecoverableError(
      new APIError(413, "source_too_large", {
        detail: { code: "source_too_large", max_bytes: 5 * 1024 * 1024 },
      }),
      { locale: "zh-CN" },
    );

    expect(info.actionKind).toBe("reupload");
    expect(info.description).toContain("5 MB");
    expect(info.description).not.toContain("格式");
    expect(info.technicalDetails).toContainEqual({ label: "文件上限", value: "5 MB" });
  });

  it("distinguishes owner source-storage quota from file and model limits", () => {
    const info = classifyRecoverableError(
      new APIError(413, "source_storage_quota_exceeded", {
        detail: {
          code: "source_storage_quota_exceeded",
          used_bytes: 500 * 1024 * 1024,
          limit_bytes: 512 * 1024 * 1024,
          requested_bytes: 20 * 1024 * 1024,
        },
      }),
      { locale: "zh-CN" },
    );

    expect(info.title).toBe("原文件空间已满");
    expect(info.actionKind).toBe("reupload");
    expect(info.actionLabel).toBe("选择更小文件");
    expect(info.description).toContain("本次文件未保存");
    expect(info.description).not.toContain("正在清理");
    expect(info.description).toContain("稍后重试");
    expect(info.title).not.toContain("模型");
    expect(info.technicalDetails).toContainEqual({ label: "原文件额度", value: "512 MB" });
  });

  it.each(["zh-CN", "en-US"] as const)("suggests using only the question source if library space is full (%s)", locale => {
    const error = new APIError(413, "knowledge_storage_quota_exceeded", { error: { code: "knowledge_storage_quota_exceeded" } });
    const info = classifyRecoverableError(error, { locale, returnTo: "/tasks/t/upload/problems" });
    expect(info.description).toContain(locale === "zh-CN" ? "取消勾选" : "uncheck");
  });

  it("classifies knowledge storage quota before the generic provider quota branch", () => {
    const info = classifyRecoverableError(
      new APIError(413, "knowledge_storage_quota_exceeded", {
        error: { code: "knowledge_storage_quota_exceeded" },
      }),
      { locale: "zh-CN" },
    );

    expect(info.title).toBe("知识库空间不足");
    expect(info.actionKind).toBe("reupload");
    expect(info.description).toContain("等待自动完成后再上传");
    expect(info.title).not.toContain("模型");
  });

  it.each([
    "question_preparation_source_unavailable",
    "question_preparation_retry_source_unavailable",
  ])("routes %s to selecting source material again", (code) => {
    const info = classifyRecoverableError(
      new APIError(409, code, {
        detail: { code },
      }),
      { locale: "zh-CN", taskId: "task-1" },
    );

    expect(info.title).toBe("资料来源已变化");
    expect(info.actionKind).toBe("reselect");
    expect(info.actionLabel).toBe("重新选择资料");
  });
});

describe("background task failure guidance", () => {
  it.each([
    ["question_manual_completion_required", "/tasks/task-1/questions"],
    ["question_preparation_manual_unavailable", "/tasks/task-1/upload/problems"],
  ])("provides teacher guidance for %s without asking for an automatic model retry", (code, href) => {
    const info = classifyRecoverableError(new APIError(409, code, { detail: { code } }), { locale: "zh-CN", taskId: "task-1" });
    expect(info.actionKind).toBe("reselect");
    expect(info.actionHref).toBe(href);
    expect(info.description).not.toContain("未预期的错误");
  });
  it("explains a provider timeout without collapsing it into a generic failure", () => {
    const info = classifyRecoverableError("provider_timeout", {
      locale: "zh-CN",
      phase: "question_preparation",
      jobId: "op-timeout",
    });

    expect(info.title).toBe("模型响应超时");
    expect(info.description).toContain("稍后重试");
    expect(info.actionKind).toBe("retry");
    expect(info.tone).toBe("warning");
    expect(info.technicalDetails).toContainEqual({ label: "错误代码", value: "provider_timeout" });
    expect(info.technicalDetails).toContainEqual({ label: "任务编号", value: "op-timeout" });
  });

  it("distinguishes an empty extracted answer list from mismatched question IDs", () => {
    const info = classifyRecoverableError("no_answer_content_detected", {
      locale: "zh-CN",
      phase: "answer_detection",
      jobId: "op-empty-answer",
    });

    expect(info.title).toBe("没有提取到任何作答内容");
    expect(info.description).toContain("未找到作答内容");
    expect(info.actionKind).toBe("reupload");
  });

  it("does not claim an original was saved when source persistence failed", () => {
    const info = classifyRecoverableError("submission_source_persistence_failed", {
      locale: "zh-CN",
      phase: "source_persistence",
      jobId: "op-storage",
    });

    expect(info.title).toBe("原文件保存未完成");
    expect(info.description).toContain("原文件未能保存");
    expect(info.description).not.toContain("原文件已经保存");
    expect(info.actionKind).toBe("reupload");
  });

  it("explains an unreachable provider as a network/VPN problem", () => {
    const info = classifyRecoverableError("provider_unreachable", { locale: "zh-CN" });

    expect(info.title).toBe("无法连接模型服务");
    expect(info.description).toContain("检查模型配置");
    expect(info.actionKind).toBe("retry");
    expect(info.tone).toBe("warning");
  });

  it("does not mislabel an uncertain question-generation request as OCR-only", () => {
    const info = classifyRecoverableError("provider_submit_uncertain", {
      locale: "zh-CN",
      phase: "question_preparation",
      jobId: "op-question-generation",
    });

    expect(info.title).toBe("未收到模型结果");
    expect(info.description).toContain("无法确定具体原因");
    expect(info.description).not.toContain("百度");
    expect(info.actionKind).toBe("refresh");
  });

  it.each(["zh-CN", "en-US"] as const)("keeps the provider's 503 visible alongside the retry safeguard (%s)", (locale) => {
    const info = classifyRecoverableError("provider_submit_uncertain", {
      locale, providerFailures: [{ code: "provider_upstream_unavailable", http_status: 503 }],
    });
    expect(info.title).toBe(locale === "zh-CN" ? "模型服务暂时不可用" : "The model service is temporarily unavailable");
    expect(info.description).toContain("HTTP 503");
    expect(info.description).toContain(locale === "zh-CN" ? "请稍后重试" : "Please try again shortly");
    expect(info.description).not.toContain(locale === "zh-CN" ? "重试可能再次消耗额度" : "Retrying may use additional quota");
    expect(info.description).toContain(locale === "zh-CN" ? "原文件和已保存的结果" : "Originals and saved results");
    expect(info.technicalDetails.map((item) => item.value)).toContain("503");
    expect(info.actionKind).toBe("refresh");
  });

  it("does not borrow the last provider diagnostic from multiple calls or files", () => {
    const single = { code: "provider_recitation_blocked", pages: [8] } as const;
    for (const context of [
      { providerFailures: [{ code: "provider_timeout" }, single] as ProviderFailure[] },
      { providerFailures: [{ ...single, pages: [8] }], submissionSources: [
        { status: "failed", reason_code: "provider_submit_uncertain" }, { status: "parsed" },
      ] as import("@/types").SubmissionSourceOutcome[] },
    ]) {
      const info = classifyRecoverableError("provider_submit_uncertain", context);
      expect(info.title).toBe("未收到模型结果");
      expect(info.description).not.toMatch(/RECITATION|PDF 第 8 页/);
    }
  });

  it("distinguishes a timeout from a provider HTTP failure", () => {
    const info = classifyRecoverableError("provider_submit_uncertain", {
      providerFailures: [{ code: "provider_timeout", http_status: null }],
    });
    expect(info.title).toBe("模型响应超时");
    expect(info.description).not.toContain("HTTP");
    expect(info.description).not.toContain("计费");
  });

  it.each(["zh-CN", "en-US"] as const)("preserves the failed page and refusal alongside retry consent (%s)", (locale) => {
    const info = classifyRecoverableError("provider_submit_uncertain", {
      locale, providerFailures: [{ code: "provider_recitation_blocked", pages: [8] }],
    });
    expect(info.description).toContain(locale === "zh-CN" ? "PDF 第 8 页" : "PDF pages: 8");
    expect(info.description).toContain("RECITATION");
    expect(info.description).not.toContain(locale === "zh-CN" ? "重试可能再次消耗额度" : "Retrying may use additional quota");
    expect(info.actionKind).toBe("refresh");
  });

  it("shows invalid recognition without inventing a refusal or an upstream status", () => {
    const info = classifyRecoverableError("provider_submit_uncertain", {
      providerFailures: [{ code: "recognition_response_invalid", http_status: 422, pages: [8] }],
    });
    expect(info.description).toContain("PDF 第 8 页");
    expect(info.description).toContain("未通过有效性校验");
    expect(info.description).not.toMatch(/RECITATION|HTTP|无法确定具体原因/);
  });

  it("filters malformed page evidence and never exposes raw values", () => {
    const info = classifyRecoverableError("provider_submit_uncertain", {
      providerFailures: [{ code: "provider_content_blocked", pages: [0, 8, 8, 1.5, true, "PRIVATE", 10001] }] as unknown as ProviderFailure[],
    });
    expect(info.description).toContain("PDF 第 8 页");
    expect(info.description).not.toMatch(/PRIVATE|true|10001|1\.5/);
  });

  it("shows a direct invalid recognition error with its failed page", () => {
    const info = classifyRecoverableError("recognition_response_invalid", {
      providerFailures: [{ code: "recognition_response_invalid", pages: [8] }],
    });
    expect(info.description).toContain("PDF 第 8 页");
    expect(info.title).toBe("识别结果无法使用");
    expect(info.description).not.toContain("RECITATION");
  });

  it.each([{}, [null], [{ code: "__proto__" }], [{ code: "constructor" }], [{ code: "PRIVATE_PROVIDER_BODY" }]].map((providerFailures) => ({ providerFailures })))(
    "ignores malformed or unknown diagnostic fields: $providerFailures", ({ providerFailures }) => {
      const info = classifyRecoverableError("provider_submit_uncertain", {
        providerFailures: providerFailures as ProviderFailure[],
      });
      expect(info.title).toBe("未收到模型结果");
      expect(info.description).toContain("无法确定具体原因");
      expect(JSON.stringify(info)).not.toContain("PRIVATE_PROVIDER_BODY");
    },
  );

  it.each([true, "503", 422, 600, 503.1])("does not present an invalid upstream HTTP status: %s", (status) => {
    const info = classifyRecoverableError("provider_submit_uncertain", {
      providerFailures: [{ code: "provider_upstream_unavailable", http_status: status }] as ProviderFailure[],
    });
    expect(info.description).not.toContain("HTTP");
    expect(info.technicalDetails.some((item) => item.label === "供应商 HTTP 状态")).toBe(false);
  });

  it("routes an auth failure to BYOK with an access/quota explanation", () => {
    const info = classifyRecoverableError("provider_auth_failed", {
      locale: "zh-CN",
      returnTo: "/tasks/t1/problems/progress",
    });

    expect(info.title).toBe("模型密钥或授权无效");
    expect(info.description).toContain("模型权限和可用额度");
    expect(info.actionKind).toBe("byok");
    expect(info.actionHref).toContain("/settings/byok");
    expect(info.actionHref).toContain("returnTo=");
  });

  it("routes a relay protocol mismatch to BYOK without exposing the raw endpoint", () => {
    const info = classifyRecoverableError(
      new APIError(502, "upstream rejected https://relay.example.edu/v1/messages", {
        detail: {
          code: "provider_endpoint_protocol_mismatch",
          message: "upstream rejected https://relay.example.edu/v1/messages",
        },
      }),
      { locale: "zh-CN", returnTo: "/tasks/t1/problems/progress" },
    );

    expect(info.title).toBe("中转站响应与所选 API 协议不一致");
    expect(info.actionKind).toBe("byok");
    expect(info.actionHref).toContain("/settings/byok");
    expect(info.description).not.toContain("relay.example.edu");
  });

  it("explains a blocked non-public relay address without exposing the endpoint", () => {
    const info = classifyRecoverableError(
      new APIError(502, "blocked https://relay.example.edu/v1", {
        detail: {
          code: "provider_endpoint_non_public_address",
          message: "blocked https://relay.example.edu/v1",
        },
      }),
      { locale: "zh-CN", returnTo: "/tasks/t1/problems/progress" },
    );

    expect(info.title).toBe("中转站域名解析到非公网地址");
    expect(info.actionKind).toBe("byok");
    expect(info.description).toContain("已阻止");
    expect(info.description).not.toContain("relay.example.edu");
  });

  it("treats a temporary relay failure as retryable", () => {
    const info = classifyRecoverableError("provider_upstream_unavailable", { locale: "zh-CN" });

    expect(info.title).toBe("模型服务暂时不可用");
    expect(info.actionKind).toBe("retry");
    expect(info.tone).toBe("warning");
    expect(info.description).toContain("任务资料已保留");
  });

  it.each(["zh-CN", "en-US"] as const)("explains a persisted grading provider failure in %s", (locale) => {
    const info = classifyRecoverableError("grading_provider_transient", { locale });
    expect(info.title).toContain(locale === "zh-CN" ? "模型服务临时故障" : "temporary model-service failure");
    expect(info.description).toContain(locale === "zh-CN" ? "仅重试失败项" : "Retry only the failed items");
    expect(info.actionKind).toBe("retry");
  });

  it.each(["zh-CN", "en-US"] as const)("explains programming test material failures in %s", (locale) => {
    const info = classifyRecoverableError("programming_test_material_needs_review", { locale, taskId: "T" });
    expect(info.description).toContain(locale === "zh-CN" ? "预期结果和参考程序" : "expected results and reference program");
    expect(info.actionHref).toBe("/tasks/T/grading/progress");
  });

  it.each(["zh-CN", "en-US"] as const)("routes uncomparable returns to manual review in %s", (locale) => {
    const info = classifyRecoverableError("programming_return_value_unavailable", { locale, taskId: "T" });
    expect(info.title).toContain(locale === "zh-CN" ? "返回值" : "return values");
    expect(info.description).toContain(locale === "zh-CN" ? "尚未评分" : "ungraded");
    expect(info.description).toContain(locale === "zh-CN" ? "人工补齐" : "manually");
    expect(info.description).not.toMatch(/JSON|OCI|programming_/);
    expect(info.actionHref).toBe("/tasks/T/grading/progress");
  });

  it("routes an unsafe image payload back to file selection", () => {
    const info = classifyRecoverableError("provider_image_payload_invalid", { locale: "zh-CN" });

    expect(info.title).toBe("图片无法读取");
    expect(info.actionKind).toBe("reupload");
    expect(info.description).toContain("JPG、PNG 或 WebP");
  });

  it("routes a vision-required background failure to BYOK with OCR-specific copy", () => {
    const info = classifyRecoverableError("vision_provider_required", { locale: "zh-CN" });

    expect(info.title).toBe("尚未选择可用的视觉模型");
    expect(info.description).toContain("支持图片识别的模型");
    expect(info.actionKind).toBe("byok");
  });

  it("keeps a selected model's vision rejection on the current stage", () => {
    const info = classifyRecoverableError("provider_vision_not_supported", {
      locale: "zh-CN",
      returnTo: "/tasks/t1/submissions/upload",
    });

    expect(info.title).toBe("图片读取未完成");
    expect(info.description).toContain("用当前模型直接重试");
    expect(info.description).toContain("原文件和已完成步骤均已保留");
    expect(info.actionKind).toBe("retry");
    expect(info.actionHref).toBeUndefined();
  });

  it("reports distinct image and timeout outcomes for the current recognition job", () => {
    const row = { status: "failed", job_id: "active", reason_code: "provider_vision_not_supported" } as const;
    const sources = [{ ...row }, { ...row, reason_code: "recognition_timeout" }, { ...row, job_id: "old" }];
    const result = classifyRecoverableError("provider_vision_not_supported", {
      locale: "zh-CN", jobId: "active", submissionSources: sources as NonNullable<Parameters<typeof classifyRecoverableError>[1]>["submissionSources"],
    });
    expect(result.title).toBe("2 份文件未完成识别");
    expect(result.description).toContain("1 份文件：图片读取未完成");
    expect(result.description).toContain("1 份文件：识别超时");
  });

  it.each(["zh-CN", "en-US"] as const)("only attributes rate limits to a model with provider evidence (%s)", locale => {
    const limited = (code?: string) => classifyRecoverableError(
      new APIError(429, "Too many requests", code ? { detail: { code } } : undefined, 12), { locale });
    for (const code of ["source_docx_busy", "media_inspection_busy"]) {
      expect(limited(code).title).toBe(classifyRecoverableError(code, { locale }).title);
    }
    for (const info of [limited("analytics_rate_limited"), limited()]) {
      expect(info).toMatchObject({ actionKind: "retry", retryAfterSeconds: 12 });
      expect(info.showUsageLinks).toBeFalsy();
      expect(info.description).not.toMatch(/模型|服务商|model|provider/i);
    }
    expect(limited("provider_rate_limited").showUsageLinks).toBe(true);
  });

  it("treats a bare provider rate-limit code as retryable", () => {
    const info = classifyRecoverableError("provider_rate_limited", { locale: "en-US" });

    expect(info.actionKind).toBe("retry");
    expect(info.tone).toBe("warning");
  });

  it("does not call provider overload a daily account limit", () => {
    const info = classifyRecoverableError("provider_overloaded", { locale: "zh-CN" });
    expect(info.title).toBe("模型服务当前拥堵");
    expect(info.description).toContain("并非已确认的每日额度耗尽");
    expect(info.actionKind).toBe("retry");
  });

  it("retains grading failure diagnostics for recovery", () => {
    const info = classifyRecoverableError("grading_failed", {
      locale: "zh-CN",
      phase: "error",
      jobId: "run-1",
    });

    expect(info.title).toBe("本次批改没有完成");
    expect(info.description).toContain("任务资料已保留");
    expect(info.description).toContain("联系管理员");
    expect(info.technicalDetails).toContainEqual({ label: "错误代码", value: "grading_failed" });
    expect(info.technicalDetails).toContainEqual({ label: "任务编号", value: "run-1" });
  });

  it("routes changed grading configuration back to grading setup", () => {
    const info = classifyRecoverableError("grading_provider_configuration_changed", {
      locale: "zh-CN",
      phase: "grading",
      jobId: "run-config",
    });

    expect(info.title).toContain("模型配置已经变化");
    expect(info.actionKind).toBe("adjust_experts");
    expect(info.actionLabel).toBe("调整批改设置");
    expect(info.technicalDetails).toContainEqual({
      label: "错误代码",
      value: "grading_provider_configuration_changed",
    });
  });

  it("distinguishes a result persistence failure from model failure", () => {
    const info = classifyRecoverableError("grading_persistence_failed", {
      locale: "zh-CN",
      jobId: "run-db",
    });

    expect(info.title).toBe("批改结果保存失败");
    expect(info.description).toContain("结果未能完整保存");
    expect(info.actionKind).toBe("retry");
  });

  it("summarizes mixed failures by file count for the current job", () => {
    const submissionSources = [
      { job_id: "now", status: "failed", reason_code: "submission_parse_invalid" },
      { job_id: "now", status: "failed", reason_code: "submission_archive_processing_unavailable" },
      { job_id: "now", status: "failed", reason_code: "submission_archive_processing_unavailable" },
      { job_id: "old", status: "failed", reason_code: "submission_parse_invalid" },
    ] as import("@/types").SubmissionSourceOutcome[];
    for (const sources of [submissionSources, [...submissionSources].reverse()]) {
      const context = { submissionSources: sources, jobId: "now" };
      const zh = classifyRecoverableError("submission_batch_incomplete", context);
      const en = classifyRecoverableError("submission_batch_incomplete", { ...context, locale: "en-US" });
      expect(zh.title).toBe("3 份文件未完成识别");
      expect(zh.description).toBe("2 份文件：压缩包内文件暂时无法处理 · 1 份文件：作答识别结果未通过校验。 请查看每份文件的详情。");
      expect(en.title).toBe("3 files need further processing");
      expect(en.description).toBe("2 files: Archive member processing is temporarily unavailable · 1 file: Submission recognition results failed validation. See each file’s details.");
      expect(zh.actionKind).toBe("retry");
    }

    const sameReason = classifyRecoverableError("submission_parse_invalid", {
      jobId: "now",
      submissionSources: submissionSources.slice(0, 3).map(source => ({
        ...source, reason_code: "submission_parse_invalid",
      })),
    });
    expect(sameReason.title).toBe("作答识别结果未通过校验");
    expect(sameReason.description).toBe("请查看失败文件的提示，重试未通过的部分。");
  });

  it("explains an empty OCR result instead of using submission_parse_failed", () => {
    const info = classifyRecoverableError("ocr_empty_result", { locale: "zh-CN" });

    expect(info.title).toBe("OCR 没有读到可用文字");
    expect(info.description).toContain("不能据此判定模型不支持图片");
    expect(info.actionKind).toBe("reupload");
  });

  it("translates a bare code via backgroundErrorTitle but keeps real event text", () => {
    expect(backgroundErrorTitle("grading_failed", "zh-CN")).toBe("本次批改没有完成");
    expect(backgroundErrorTitle("provider_timeout", "en-US")).toBe("The model took too long to respond");
    // A real, human-readable event message must not be replaced by a generic title.
    expect(backgroundErrorTitle("OCR returned empty text for answers.pdf", "zh-CN"))
      .toBe("OCR returned empty text for answers.pdf");
    expect(backgroundErrorTitle(null, "zh-CN")).toBe("");
    expect(backgroundErrorTitle("", "zh-CN")).toBe("");
  });
});


describe("unusable upload recovery", () => {
  it.each([
    ["source_empty", "文件为空", "empty"],
    ["source_content_type_not_allowed", "扩展名", "extension"],
    ["pdf_invalid", "重新导出", "export"],
    ["pdf_encrypted", "解锁", "Unlock"],
    ["image_invalid", "JPG", "JPG"],
    ["image_format_mismatch", "扩展名", "extension"],
    ["image_pixel_limit_exceeded", "像素", "pixel"],
  ])("explains %s and offers replacement instead of a futile retry", (code, zh, en) => {
    for (const [locale, expected] of [["zh-CN", zh], ["en-US", en]] as const) {
      const info = classifyRecoverableError(new APIError(400, code, { detail: { code } }), { locale });
      expect(info.actionKind).toBe("reupload");
      expect(info.description).toContain(expected);
    }
  });
});

it.each(["zh-CN", "en-US"] as const)("keeps raw unknown server details out of copy while preserving recovery (%s)", locale => {
  const error = new APIError(409, "SELECT private_column FROM internal_table; task=asg_private", { detail: { code: "future_conflict" } });
  const info = classifyRecoverableError(error, { locale });
  expect(info.actionKind).toBe("retry");
  expect(info.description).not.toMatch(/SELECT|internal_table|asg_private|future_conflict/);
  expect(error.status).toBe(409);
  expect(error.message).toContain("SELECT");
});


describe("roster import validation", () => {
  it.each(["zh-CN", "en-US"] as const)("gives roster-specific recovery guidance without leaking file contents (%s)", locale => {
    const cases = [
      ["submission_roster_unsupported", "CSV", "CSV"],
      ["submission_roster_delimiter_mismatch", "制表符", "tabs"],
      ["submission_roster_decode_failed", "UTF-8", "UTF-8"],
      ["submission_roster_empty", "学生记录", "student records"],
      ["submission_roster_too_large", "大小上限", "size limit"],
      ["submission_roster_rows_invalid", "列数", "column count"],
      ["submission_roster_invalid", "双引号", "quotes"],
      ["submission_roster_headers_invalid", "学号列", "student-ID"],
    ];
    for (const [code, zh, en] of cases) {
      const info = classifyRecoverableError(new APIError(422, "private roster cell contents", {
        error: { code, message: "private roster cell contents" },
      }), { locale });
      expect(info.description).toContain(locale === "zh-CN" ? zh : en);
      expect(info.description).not.toContain("private roster cell contents");
      expect(info.actionKind).toBe("reupload");
    }
  });
});
describe("upload error details", () => {
  it.each(["zh-CN", "en-US"] as const)("keeps archive infrastructure failures retryable (%s)", locale => {
    const info = classifyRecoverableError("submission_archive_processing_unavailable", { locale });
    expect(info.actionKind).toBe("retry");
    expect(info.description).toContain(locale === "zh-CN" ? "原文件已保留" : "original is preserved");
    expect(info.description).toContain(locale === "zh-CN" ? "管理员" : "administrator");
  });
  it.each(["zh-CN", "en-US"] as const)("uses the server's format list and distinguishes the library (%s)", locale => {
    const rejected = classifyRecoverableError(new APIError(415, "source_type_not_allowed", { detail: { code: "source_type_not_allowed", accepted_extensions: [".pdf", ".json", "<script>"] } }), { locale });
    expect(rejected.description).toContain("PDF / JSON");
    expect(rejected.description).not.toContain("<script>");
    const library = classifyRecoverableError("source_library_type_not_allowed", { locale });
    expect(library.description).toContain(locale === "zh-CN" ? "取消" : "Turn off");
  });
  it.each(["submission_archive_empty", "submission_archive_member_too_large", "submission_archive_member_unreadable", "submission_archive_member_unsafe_path", "source_mime_type_not_allowed"])("has specific bilingual guidance for %s", code => {
    for (const locale of ["zh-CN", "en-US"] as const) {
      const info = classifyRecoverableError(code, { locale });
      expect(info.actionKind).toBe("reupload");
      expect(info.description).not.toMatch(/请检查文件格式与内容后重新选择|Check the file format and content, then choose it again/);
    }
  });
});


it.each(["media_inspection_unavailable", "media_inspection_busy", "media_inspection_timeout", "pdf_processing_unavailable", "pdf_ocr_render_failed"])("does not blame the format for temporary processing failure %s", code => {
  const info = classifyRecoverableError(code, { locale: "zh-CN" });
  expect(info.actionKind).toBe("retry");
  expect(info.description).toContain("这不代表文件格式不支持");
});

it("distinguishes local no-send errors from upstream failures and invalid originals", () => {
  expect(classifyRecoverableError("provider_not_enabled").description).toContain("未发送请求");
  for (const code of ["vision_provider_required", "visual_capability_unavailable", "shared_pool_daily_limit_reached", "shared_pool_weekly_limit_reached", "shared_pool_disabled"]) {
    expect(classifyRecoverableError(code).description).toContain("未发送");
  }
  expect(classifyRecoverableError("recognition_route_changed").description).toContain("未按旧配置发送");
  expect(classifyRecoverableError("provider_auth_failed").description).not.toContain("未发送请求");
  expect(classifyRecoverableError("question_source_pages_out_of_range").retryUnavailable).toBe(true);
  expect(classifyRecoverableError("pdf_encrypted").retryUnavailable).toBe(true);
  expect(classifyRecoverableError("provider_timeout").retryUnavailable).toBeFalsy();
});
