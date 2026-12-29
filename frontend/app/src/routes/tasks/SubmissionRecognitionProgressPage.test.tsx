import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { I18nProvider } from "@/i18n/I18nProvider";
import { APIError } from "@/api/client";
import type { Task, TaskStateSnapshot, SubmissionSourceOutcome, JobProgress } from "@/types";
import { SubmissionRecognitionProgressPage } from "./SubmissionRecognitionProgressPage";

let detail: Partial<Task>;
let snapshot: Partial<TaskStateSnapshot> | undefined;
let progress: Partial<JobProgress> | null;
const manuallyComplete = vi.fn();
const retryRecognition = vi.fn();
vi.mock("@/api/hooks/byok", () => ({
  useByokConnections: () => ({ data: [] }),
  useBindByokModel: () => ({ mutateAsync: vi.fn() }),
  useRefreshByokConnection: () => ({ mutate: vi.fn() }),
}));

vi.mock("@/api/hooks/tasks", () => ({
  useTask: () => ({ data: detail, refetch: vi.fn() }),
  useRetrySubmissionRecognition: () => ({ isPending: false, mutateAsync: retryRecognition }),
  useManuallyCompleteSubmissionRecognition: () => ({ isPending: false, mutateAsync: manuallyComplete }),
}));
vi.mock("@/api/hooks", () => ({ useStageProviders: () => ({
  data: ["test-provider", "replacement"].map(provider_id => ({ provider_id, model: provider_id, provider_type: "openai", enabled: true })),
}) }));
vi.mock("@/hooks/useTaskProgress", () => ({
  useTaskProgress: () => ({ data: snapshot, progress, refetch: vi.fn() }),
}));
vi.mock("@/components/new-task/NewTaskStepper", () => ({ NewTaskStepper: () => null }));

const source = (status: SubmissionSourceOutcome["status"]): SubmissionSourceOutcome => ({
  source_id: "synthetic-source", file_id: "synthetic-file", file_name: "synthetic.txt",
  content_type: "text/plain", size_bytes: 20, status, internal_status: "parsed",
  retryable: status === "failed", matched_answer_count: 1, unknown_question_ids: [],
  job_id: "new-job", attempt: 1, created_at: 1,
});
function show() {
  const page = () => <I18nProvider><MemoryRouter initialEntries={["/tasks/T/submissions/progress"]}><Routes>
    <Route path="/tasks/:taskId/submissions/progress" element={<SubmissionRecognitionProgressPage />} />
    <Route path="/tasks/:taskId/grading/progress" element={<h1>Grading recovery</h1>} />
    <Route path="/tasks/:taskId/results" element={<h1>Results</h1>} />
    <Route path="/tasks/:taskId/submissions" element={<h1>作答校对页面</h1>} />
    <Route path="/tasks/:taskId/submissions/upload" element={<h1>作答上传页面</h1>} />
  </Routes></MemoryRouter></I18nProvider>;
  const view = render(page());
  return () => view.rerender(page());
}
beforeEach(() => {
  window.localStorage.setItem("smartai_locale", "zh-CN");
  manuallyComplete.mockReset().mockResolvedValue({ status: "ready_for_review" });
  retryRecognition.mockReset().mockResolvedValue({ status: "started" });
  progress = null;
  detail = { task_id: "T", status: "parsing_submissions", parse_job_id: "new-job", workflow_revision: 1,
    submission_sources: [source("processing")],
    submission_source_summary: { uploaded: 1, parsed: 0, failed: 0, pending: 1, identity_needs_review: 0 } };
  snapshot = { ...detail, status: "submissions_ready", workflow_revision: 2,
    submission_sources: [source("identity_needs_review")],
    submission_source_summary: { uploaded: 1, parsed: 0, failed: 0, pending: 0, identity_needs_review: 1 } };
});

describe("submission recognition completion", () => {
  it("opens finalized results from the current snapshot while detail still shows recognition", async () => {
    snapshot = { ...snapshot, status: "finalized" };
    show();
    expect(await screen.findByText("Results")).toBeVisible();
  });

  it("routes a later grading failure to its own recovery actions", async () => {
    snapshot = { ...detail, status: "error", grading_job_id: "grading", last_failed_job_id: "grading" };
    show();
    expect(await screen.findByText("Grading recovery")).toBeVisible();
    expect(retryRecognition).not.toHaveBeenCalled();
    expect(manuallyComplete).not.toHaveBeenCalled();
  });

  it.each(["zh-CN", "en-US"])("counts every current failure without promoting the first error (%s)", locale => {
    window.localStorage.setItem("smartai_locale", locale);
    const zh = locale === "zh-CN";
    const rows = Array.from({ length: 125 }, (_, i) => ({
      ...source("failed"), source_id: String(i), file_name: `upload-${String(i).padStart(3, "0")}.pdf`,
      reason_code: i === 0 ? "submission_parse_invalid" : "submission_archive_processing_unavailable",
      size_bytes: i === 0 ? 1024 : null, matched_answer_count: i === 0 ? 6 : 0,
      answer_required_diagnostic_count: i === 0 ? 1 : 0,
    }));
    snapshot = { ...detail, status: "error", last_failed_job_id: "new-job", error: "submission_parse_invalid",
      submission_sources: rows, submission_source_summary: { uploaded: 125, parsed: 0, failed: 125, pending: 0, identity_needs_review: 0 } };
    const rerender = show();
    const summary = screen.getByRole("alert").textContent;
    expect(summary).toContain(zh ? "124 份文件：压缩包内文件暂时无法处理" : "124 files: Archive member processing");
    expect(summary).toContain(zh ? "1 份文件：作答识别结果未通过校验" : "1 file: Submission recognition results failed validation");
    expect(screen.getByText(zh ? /1 条作答需要逐题核对/ : /1 response needs action/)).toBeVisible();
    expect(screen.queryByText(/184 B| · —/)).toBeNull();
    expect(screen.queryByText("upload-124.pdf")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: zh ? "查看全部 125 份文件" : "Show all 125 files" }));
    expect(screen.getByText("upload-124.pdf")).toBeVisible();
    snapshot = { ...snapshot, error: "submission_batch_incomplete", submission_sources: [...rows].reverse() };
    rerender();
    expect(screen.getByRole("alert")).toHaveTextContent(zh ? "124 份文件" : "124 files");
    snapshot = { ...snapshot, error: "provider_timeout", submission_sources: undefined, submission_source_summary: undefined };
    rerender();
    expect(screen.queryByText("upload-000.pdf")).toBeNull();
    expect(screen.queryByText("synthetic.txt")).toBeNull();
  });

  it.each([false, true])("keeps unread members retryable after a memory stop with an invalid first file (worker failure %s)", async workerFailed => {
    const rows = [archiveFailure()];
    if (workerFailed) rows.push({ ...source("failed"), source_id: "pdf", reason_code: "submission_memory_busy" });
    snapshot = { ...detail, status: "error", last_failed_job_id: "new-job", error: "submission_memory_busy",
      submission_recognition_provider_id: "test-provider", submission_sources: rows,
      submission_source_summary: { uploaded: 2 + rows.length, parsed: 0, failed: rows.length, pending: 2, identity_needs_review: 0 } };
    show();
    expect(screen.getByRole("alert")).toHaveTextContent("服务器可用内存持续不足");
    expect(screen.getByText(/2 份未开始/)).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "重试失败项" }));
    await waitFor(() => expect(retryRecognition).toHaveBeenCalledTimes(1));
  });

  it.each([
    ["provider_vision_not_supported", "recognition_result_save_unavailable"],
    ["recognition_result_save_unavailable", "recognition_result_save_unavailable"],
    ["recognition_result_save_timeout", "recognition_result_save_timeout"],
  ])("directs teachers to file details for mixed image and save failures (%s, %s)", (stageError, saveError) => {
    snapshot = { ...detail, status: "error", last_failed_job_id: "new-job", error: stageError,
      submission_sources: [
        { ...source("failed"), source_id: "scan", reason_code: "provider_vision_not_supported" },
        { ...source("failed"), source_id: "saved", reason_code: saveError },
      ],
      submission_source_summary: { uploaded: 2, parsed: 0, failed: 2, pending: 0, identity_needs_review: 0 } };
    show();
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent("2 份文件未完成识别");
    expect(alert).toHaveTextContent("请查看每份文件的详情");
    expect(alert).not.toHaveTextContent(/改选模型|更换模型/);
    expect(screen.getByText("图片读取未完成")).toBeVisible();
    expect(screen.getByText(saveError === "recognition_result_save_timeout" ? "识别结果保存超时" : "识别结果暂时无法保存")).toBeVisible();
  });

  it("shows both causes when a saved batch has image and timeout failures", () => {
    const files = Array.from({ length: 31 }, (_, i) => ({
      ...source(i < 19 ? "parsed" : "failed"), source_id: "source-" + i, file_id: "file-" + i,
      reason_code: i < 19 ? null : i < 27 ? "provider_vision_not_supported" : "recognition_timeout",
    }));
    snapshot = { ...detail, status: "error", error: "provider_vision_not_supported", last_failed_job_id: "new-job",
      submission_sources: files, submission_source_summary: { uploaded: 31, parsed: 19, failed: 12, pending: 0, identity_needs_review: 0 } };
    show();
    expect(screen.getByText("12 份文件未完成识别")).toBeVisible();
    expect(screen.getByRole("alert")).toHaveTextContent("8 份文件：图片读取未完成");
    expect(screen.getByRole("alert")).toHaveTextContent("4 份文件：识别超时");
  });

  it.each(["submission_time_limit_reached", "submission_wall_time_limit_reached"])("offers retry and manual review with retained results after %s", async code => {
    const wallTime = code === "submission_wall_time_limit_reached";
    snapshot = { ...detail, status: "error", last_failed_job_id: "new-job", error: code,
      submission_sources: [{ ...source("failed"), reason_code: code }],
      submission_source_summary: { uploaded: 1, parsed: 0, failed: 1, pending: 0, identity_needs_review: 0 } };
    show();
    expect(screen.getByRole("heading", { name: wallTime ? "本次识别已达到总时限" : "本次识别已达到处理时限" })).toBeVisible();
    expect(screen.getByRole("button", { name: "重试失败项" })).toBeInTheDocument();
    expect(screen.getByText(wallTime ? /总时限，从开始执行起，包含等待、重试及保存时间。已完成的识别和结构化作答已保留/ : /有效处理时限，排队不计时。已完成的识别和结构化作答已保留/)).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "人工继续处理" }));
    expect(await screen.findByRole("heading", { name: "作答校对页面" })).toBeVisible();
  });

  it.each(["error", "submissions_paused"] as const)("shows an immediate handoff view during a slow %s request and restores recovery after rejection", async status => {
    snapshot = { ...detail, status, last_failed_job_id: "new-job", error: "operation_cancelled" };
    let reject!: (error: unknown) => void;
    manuallyComplete.mockImplementationOnce(() => new Promise((_resolve, fail) => { reject = fail; }));
    show();
    fireEvent.click(screen.getByRole("button", { name: "人工继续处理" }));
    expect(screen.queryByText("正在打开人工复核")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "正在打开…" })).toBeDisabled();
    if (status === "submissions_paused") expect(screen.getByRole("button", { name: "正在打开…" })).toHaveAttribute("aria-busy", "true");
    expect(screen.queryByRole("heading", { name: "作答校对页面" })).not.toBeInTheDocument();
    reject(new Error("Recovery request failed"));
    expect(await screen.findByRole("button", { name: "人工继续处理" })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "人工继续处理" }));
    expect(await screen.findByRole("heading", { name: "作答校对页面" })).toBeVisible();
    expect(manuallyComplete).toHaveBeenCalledTimes(2);
  });
  it.each(["started", "already_running"])("rejects a retired %s handoff instead of entering implicit AI recovery", async responseStatus => {
    snapshot = { ...detail, status: "submissions_paused", last_failed_job_id: "new-job", error: "operation_cancelled" };
    manuallyComplete.mockResolvedValue({ status: responseStatus });
    const view = () => <I18nProvider><MemoryRouter initialEntries={["/tasks/T/submissions/progress"]}><Routes>
      <Route path="/tasks/:taskId/submissions/progress" element={<SubmissionRecognitionProgressPage />} />
      <Route path="/tasks/:taskId/submissions" element={<h1>作答校对页面</h1>} />
    </Routes></MemoryRouter></I18nProvider>;
    render(view());
    fireEvent.click(screen.getByRole("button", { name: "人工继续处理" }));
    expect(await screen.findByRole("heading", { name: "此旧整理任务已停用" })).toBeVisible();
    expect(screen.queryByRole("heading", { name: "作答校对页面" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "重试失败项" })).not.toBeInTheDocument();
  });
  it("keeps direct visits to retired jobs out of both retry and retired manual recovery", async () => {
    snapshot = { ...detail, status: "error", last_failed_job_id: "new-job", error: "saved_text_recovery_retired" };
    show();
    expect(screen.getByRole("heading", { name: "此旧整理任务已停用" })).toBeVisible();
    const models = screen.getByRole("combobox", { name: "配置名称" });
    fireEvent.change(models, { target: { value: "replacement" } });
    expect(models).toHaveValue("replacement");
    expect(screen.queryByRole("button", { name: "重试失败项" })).not.toBeInTheDocument();
    expect(manuallyComplete).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "人工继续处理" })).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "新建任务" })).toHaveAttribute("href", "/tasks/new");
  });
  it("opens manual review from a paused task without a model selection", async () => {
    snapshot = { ...detail, status: "submissions_paused", last_failed_job_id: "new-job", error: "operation_cancelled" };
    show();
    expect(manuallyComplete).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "人工继续处理" }));
    expect(await screen.findByRole("heading", { name: "作答校对页面" })).toBeInTheDocument();
    expect(manuallyComplete).toHaveBeenCalledWith({ taskId: "T", jobId: "new-job", expectedWorkflowRevision: 1 });
  });
  it("shows a recorded provider 503 while waiting for a selected model", () => {
    snapshot!.status = "error";
    snapshot!.error = "provider_submit_uncertain";
    snapshot!.last_failed_job_id = "new-job";
    progress = { provider_failures: [{ code: "provider_upstream_unavailable", http_status: 503 }] };
    show();
    expect(screen.getByRole("heading", { name: "模型服务暂时不可用" })).toBeInTheDocument();
    expect(screen.getByText(/HTTP 503/)).toHaveTextContent("原文件和已保存的结果均已保留");
    expect(screen.queryByText(/计费/)).toBeNull();
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(screen.getByRole("button", { name: "重试失败项" })).toBeDisabled();
  });

  it.each(["processing", "failed"] as const)("opens identity review despite stale %s detail", async (status) => {
    detail.submission_sources = [source(status)];
    show();
    expect(await screen.findByRole("heading", { name: "作答校对页面" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "重试失败项" })).not.toBeInTheDocument();
  });
  it("opens review when recognition succeeded", async () => {
    snapshot!.submission_sources = [source("parsed")];
    snapshot!.submission_source_summary = { uploaded: 1, parsed: 1, failed: 0, pending: 0, identity_needs_review: 0 };
    show();
    expect(await screen.findByRole("heading", { name: "作答校对页面" })).toBeInTheDocument();
  });

  it("keeps previous upload failures out of a new recognition snapshot", () => {
    detail = { ...detail, submission_sources: [source("failed")],
      submission_source_summary: { uploaded: 1, parsed: 0, failed: 1, pending: 0, identity_needs_review: 0 } };
    snapshot = { ...snapshot, status: "parsing_submissions", parse_job_id: "next-job",
      submission_sources: undefined, submission_source_summary: undefined };
    show();
    expect(screen.queryByText("synthetic.txt")).not.toBeInTheDocument();
  });

  it("keeps real failed files on recovery despite previously successful detail", () => {
    detail = { ...snapshot };
    snapshot!.submission_sources = [source("failed")];
    snapshot!.submission_source_summary = { uploaded: 1, parsed: 0, failed: 1, pending: 0, identity_needs_review: 0 };
    show();
    expect(screen.getByRole("heading", { name: "作答识别未完成" })).toBeInTheDocument();
    expect(screen.queryByText("作答校对页面")).not.toBeInTheDocument();
  });
  it("does not hide a terminal error when every file was read", () => {
    snapshot!.status = "error";
    snapshot!.error = "provider_timeout";
    show();
    expect(screen.getByRole("heading", { name: "作答识别未完成" })).toBeInTheDocument();
  });
  it("uses completed detail before the first progress snapshot arrives", async () => {
    detail = { ...snapshot }; snapshot = undefined;
    show();
    expect(await screen.findByRole("heading", { name: "作答校对页面" })).toBeInTheDocument();
  });
  const archiveFailure = (reason = "submission_archive_nested_unsupported"): SubmissionSourceOutcome => ({
    ...source("failed"), internal_status: "parse_failed", file_name: "inner.zip",
    reason_code: reason, failure_phase: "archive", retryable: false, requires_reupload: true,
  });
  it.each(["submission_archive_nested_unsupported", "submission_archive_directories_only", "submission_archive_invalid"])("requires another upload for %s while retaining manual review", async reason => {
    snapshot = { ...detail, status: "error", last_failed_job_id: "new-job", error: reason,
      submission_recognition_provider_id: "test-provider", submission_sources: [archiveFailure(reason)] };
    show();
    expect(screen.queryByRole("button", { name: "重试失败项" })).not.toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "配置名称" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "人工继续处理" })).toBeEnabled();
    fireEvent.click(screen.getByRole("link", { name: "返回修改配置" }));
    expect(await screen.findByRole("heading", { name: "作答上传页面" })).toBeVisible();
    expect(retryRecognition).not.toHaveBeenCalled();
  });
  it("does not retry healthy siblings when only the nested archive failed", async () => {
    snapshot = { ...detail, status: "submissions_ready", parse_job_id: "new-job",
      submission_sources: [source("parsed"), { ...archiveFailure(), source_id: "nested-source" }],
      submission_source_summary: { uploaded: 2, parsed: 1, failed: 1, pending: 0, identity_needs_review: 0 } };
    show();
    expect(screen.queryByRole("button", { name: "重试失败项" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "人工继续处理" }));
    expect(await screen.findByRole("heading", { name: "作答校对页面" })).toBeVisible();
  });
  it.each(["provider_timeout", "provider_auth_failed", "media_inspection_busy", "media_inspection_timeout",
    "media_inspection_unavailable", "media_inspection_failed", "media_inspection_resource_limit", "image_processing_failed"])("still retries mixed failures after recoverable %s", async reason => {
    snapshot = { ...detail, status: "error", last_failed_job_id: "new-job", error: "submission_archive_nested_unsupported",
      submission_recognition_provider_id: "test-provider", submission_sources: [archiveFailure(), {
        ...source("failed"), source_id: "model-source", reason_code: reason, failure_phase: "recognition",
        retryable: reason === "provider_timeout",
      }] };
    show();
    fireEvent.click(screen.getByRole("button", { name: "重试失败项" }));
    expect(retryRecognition).toHaveBeenCalledOnce();
    expect(retryRecognition).toHaveBeenCalledWith(expect.objectContaining({ taskId: "T", jobId: "new-job" }));
  });
  it.each(["zh-CN", "en-US"])("handles the backend reupload guard with a stale snapshot in %s", async locale => {
    window.localStorage.setItem("smartai_locale", locale);
    snapshot = { ...detail, status: "error", last_failed_job_id: "new-job", error: "submission_parse_failed",
      submission_recognition_provider_id: "test-provider" };
    retryRecognition.mockRejectedValueOnce(new APIError(409, "Repack and upload", {
      error: { code: "submission_retry_requires_reupload" },
    }));
    const pollAgain = show();
    const retryLabel = locale === "zh-CN" ? "重试失败项" : "Retry failed items";
    fireEvent.click(screen.getByRole("button", { name: retryLabel }));
    expect(await screen.findByText(locale === "zh-CN" ? /剩余失败项需要重新整理文件/ : /The remaining failures require corrected files/)).toBeVisible();
    const models = screen.getByRole("combobox", { name: locale === "zh-CN" ? "配置名称" : "Preset name" });
    fireEvent.change(models, { target: { value: "replacement" } });
    expect(models).toHaveValue("replacement");
    expect(screen.queryByRole("button", { name: retryLabel })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: locale === "zh-CN" ? "人工继续处理" : "Continue manually" })).toBeEnabled();
    expect(retryRecognition).toHaveBeenCalledOnce();
    snapshot = { ...snapshot, last_failed_job_id: "another-job" };
    pollAgain();
    const retry = screen.getByRole("button", { name: retryLabel });
    await waitFor(() => expect(retry).toBeEnabled());
    fireEvent.click(retry);
    expect(retryRecognition).toHaveBeenLastCalledWith(expect.objectContaining({
      jobId: "another-job", recognitionProviderId: "replacement",
    }));
  });
  it("keeps pending sibling recovery available instead of inferring failure from the archive error alone", () => {
    snapshot = { ...detail, status: "submissions_paused", last_failed_job_id: "new-job", error: "operation_cancelled",
      submission_recognition_provider_id: "test-provider",
      submission_sources: [archiveFailure(), { ...source("processing"), source_id: "pending-source" }] };
    show();
    expect(screen.getByRole("button", { name: "继续识别" })).toBeEnabled();
  });
  it.each(["submission_source_empty", "submission_source_content_type_mismatch", "submission_source_unsupported",
    "image_mode_unsupported", "image_orientation_invalid", "image_multiframe_unsupported",
    "image_pixel_limit_exceeded", "image_input_too_large"])("requires reupload for an inner ZIP mixed with %s", async reason => {
    snapshot = { ...detail, status: "error", last_failed_job_id: "new-job", error: "submission_archive_nested_unsupported",
      submission_recognition_provider_id: "test-provider", submission_sources: [
        { ...archiveFailure(), requires_reupload: true },
        { ...source("failed"), source_id: "invalid-file", reason_code: reason, failure_phase: "source_read", retryable: false, requires_reupload: true },
      ] };
    show();
    expect(screen.queryByRole("button", { name: "重试失败项" })).not.toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "配置名称" })).toBeEnabled();
    expect(screen.getByRole("link", { name: "返回修改配置" })).toHaveAttribute("href", "/tasks/T/submissions/upload");
    fireEvent.click(screen.getByRole("button", { name: "人工继续处理" }));
    expect(await screen.findByRole("heading", { name: "作答校对页面" })).toBeVisible();
    expect(retryRecognition).not.toHaveBeenCalled();
  });
  it("retries the unfinished mixed batch on one teacher action", () => {
    snapshot = { ...detail, status: "error", last_failed_job_id: "new-job", error: "provider_submit_uncertain",
      submission_recognition_provider_id: "test-provider", submission_sources: [archiveFailure(), {
        ...source("failed"), source_id: "uncertain-source", reason_code: "provider_submit_uncertain",
        failure_phase: "ocr", retryable: false, requires_reupload: false,
      }] };
    show();
    expect(retryRecognition).not.toHaveBeenCalled();
    expect(screen.queryByRole("checkbox")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "重试失败项" }));
    expect(retryRecognition).toHaveBeenCalledWith(expect.objectContaining({ acknowledgePossibleDuplicateCall: true }));
  });
});
