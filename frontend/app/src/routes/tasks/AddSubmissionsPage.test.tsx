import "fake-indexeddb/auto";
import { Blob, File } from "node:buffer";
import { DraftActions, DraftLeaveProvider } from "@/hooks/useDraftLeave";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { createMemoryRouter, RouterProvider, Outlet } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { PageDraftSession } from "@/hooks/usePageDraft";
import { clearPageDrafts, preparePageDraft, readPageDraft, writePageDrafts } from "@/lib/pageDraftStore";
import { initialSubmissionDraft, submissionDraftCodec } from "@/lib/taskPageDrafts";
import { APIError } from "@/api/client";
import { TeacherUploadSession, UnconfirmedUpload, UploadSessionChanged } from "@/api/submissionTransfer";
import { userFacingError } from "@/lib/taskActionGuards";
import { rememberImageReturn } from "@/lib/imageRecoveryNavigation";
import { AddSubmissionsPage } from "./AddSubmissionsPage";
import type { SubmissionSourceOutcome } from "@/types";

const mutateAsync = vi.fn();
const retryMutateAsync = vi.fn();
const providers = vi.hoisted(() => ({ enabled: true }));
const copy = vi.hoisted(() => ({ locale: "zh-CN" }));
const taskState = vi.hoisted(() => ({
  data: {
    task_id: "task-1",
    status: "problems_ready",
    workflow_revision: 0,
    grading_setup_configured: true,
    student_count: 0,
    submission_file_name: null as string | null,
    pending_submission_file_name: null as string | null,
    last_failed_job_id: null as string | null,
    error: null as string | null,
    submission_sources: [] as SubmissionSourceOutcome[],
  },
}));

const inputState = vi.hoisted(() => ({ input: null as unknown }));
beforeEach(() => { vi.spyOn(window, "alert").mockImplementation(() => {}); });
vi.mock("@/api/hooks/byok", () => ({
  useByokConnections: () => ({ data: [] }),
  useBindByokModel: () => ({ mutateAsync: vi.fn() }),
  useRefreshByokConnection: () => ({ mutate: vi.fn() }),
}));
vi.mock("@/api/workflowInputs", () => ({ useWorkflowInput: () => ({ data: { input: inputState.input }, isError: false, isLoading: false }) }));
vi.mock("@/api/hooks", () => ({
  useStageProviders: () => ({
    data: providers.enabled ? [{
      provider_id: "provider-default",
      provider_type: "openai",
      model: "gpt-test",
      enabled: true,
      is_default: true,
    }, { provider_id: "provider-new", provider_type: "moonshot", model: "arbitrary-new-model", enabled: true }] : [],
    isError: false,
    isLoading: false,
  }),
  useTask: () => ({
    data: taskState.data,
    isError: false,
    isLoading: false,
  }),
  useParseSubmissions: () => ({
    isPending: false,
    mutateAsync,
  }),
  useRetrySubmissionRecognition: () => ({
    isPending: false,
    mutateAsync: retryMutateAsync,
  }),
}));

vi.mock("@/components/new-task/NewTaskStepper", () => ({
  NewTaskStepper: () => null,
}));

vi.mock("@/i18n/I18nProvider", () => ({
  useI18n: () => ({ locale: copy.locale, t: (key: string) => key }),
}));

function renderPage(taskId = "task-1", owner = "submission-teacher") {
  const router = createMemoryRouter([{ element: <DraftLeaveProvider><Outlet /><DraftActions /></DraftLeaveProvider>, children: [
    { path: "/tasks/:taskId/submissions/upload", element: <AddSubmissionsPage /> },
    { path: "/tasks/:taskId/submissions/progress", element: <div>progress page</div> },
    { path: "/settings/byok", element: <div>BYOK</div> },
  ] }], { initialEntries: [`/tasks/${taskId}/submissions/upload?mode=teacher`] });
  return { ...render(<PageDraftSession ownerId={owner}><RouterProvider router={router} /></PageDraftSession>), router };
}

describe("AddSubmissionsPage OCR uploads", () => {
  it.each([
    ["submission_source_empty", "文件为空", "empty"],
    ["submission_source_content_type_mismatch", "内容与扩展名", "contents do not match"],
    ["submission_archive_empty", "没有可处理文件", "no processable files"],
    ["submission_archive_invalid", "重新打包", "clean ZIP"],
    ["submission_archive_member_too_large", "单文件上限", "per-file limit"],
    ["submission_archive_member_unreadable", "未加密", "unencrypted"],
    ["submission_archive_limit_exceeded", "安全上限", "safe file-count"],
    ["pdf_encrypted", "本地解锁", "Unlock it locally"],
    ["source_json_invalid", "JSON", "JSON"],
    ["submission_archive_processing_unavailable", "尚不能判定压缩包损坏", "does not establish"],
    ["media_inspection_unavailable", "不代表文件格式不支持", "does not mean"],
  ].flatMap(([code, zh, en]) => [[code, "zh-CN", zh], [code, "en-US", en]]))(
    "preserves actionable HTTP guidance for %s (%s)", async (code, locale, fragment) => {
      copy.locale = locale;
      try {
        const { container } = renderPage();
        fireEvent.change(container.querySelector('input[type="file"]')!, { target: { files: [new File(["synthetic source"], "answers.zip")] } });
        await waitFor(() => expect(screen.getByRole("combobox", { name: locale === "zh-CN" ? "配置名称" : "Preset name" })).toHaveValue("provider-default"));
        const error = new APIError(422, "private provider stack trace", { error: { code, message: "private provider stack trace" } });
        mutateAsync.mockRejectedValueOnce(error);
        fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
        const alert = await screen.findByText(userFacingError(error, locale), { selector: "p[role='alert']" });
        expect(alert).toHaveTextContent(fragment);
        expect(alert).not.toHaveTextContent("private provider stack trace");
        expect(screen.getByText("answers.zip")).toBeInTheDocument();
      } finally { copy.locale = "zh-CN"; }
    },
  );

  it("keeps a pending receipt with its exact selection, resets progress and ignores late callbacks", async () => {
    const { container } = renderPage();
    const picker = container.querySelector('input[type="file"]')!;
    fireEvent.change(picker, { target: { files: [new File(["first"], "same.txt")] } });
    await waitFor(() => expect(screen.getByRole("combobox", { name: "配置名称" })).toHaveValue("provider-default"));
    const start = screen.getByRole("button", { name: "submissionUploadStart" });
    const attempt = { taskId: "task-1", id: "a".repeat(32), revision: 0, session: new TeacherUploadSession() };
    const missing = new UnconfirmedUpload(attempt, "check");
    let reject!: (error: Error) => void;
    mutateAsync.mockImplementationOnce(() => new Promise((_, fail) => { reject = fail; }));
    fireEvent.click(start);
    fireEvent.click(start);
    expect(mutateAsync).toHaveBeenCalledOnce();
    const first = mutateAsync.mock.calls[0][0];
    act(() => { first.transfer.onPhase("uploading"); first.onProgress(89); });
    expect(screen.getByRole("button", { name: "正在上传 89%" })).toBeDisabled();
    await act(async () => reject(missing));
    expect(screen.getByText("same.txt")).toBeVisible();
    const retry = new UnconfirmedUpload(attempt, "retry");
    mutateAsync.mockImplementationOnce(() => new Promise((_, fail) => { reject = fail; }));
    fireEvent.click(screen.getByRole("button", { name: "核对收件" }));
    const second = mutateAsync.mock.calls[1][0];
    expect(second.transfer.previous).toBe(missing);
    act(() => { second.transfer.onPhase("checking"); first.onProgress(95); first.transfer.onPhase("waiting"); });
    expect(screen.getByRole("button", { name: "正在核对收件…" })).toBeDisabled();
    await act(async () => reject(retry));
    expect(screen.getByRole("button", { name: "重新上传" })).toBeEnabled();
    fireEvent.change(picker, { target: { files: [new File(["other"], "same.txt")] } });
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
    expect(mutateAsync.mock.calls[2][0].transfer.previous).toBeUndefined();
    expect(await screen.findByText("progress page")).toBeVisible();
  });

  it("blocks resubmission after an unverified account change", async () => {
    const { container } = renderPage();
    fireEvent.change(container.querySelector('input[type="file"]')!, { target: { files: [new File(["work"], "S1.txt")] } });
    await waitFor(() => expect(screen.getByRole("combobox", { name: "配置名称" })).toHaveValue("provider-default"));
    mutateAsync.mockRejectedValueOnce(new UploadSessionChanged());
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
    expect(await screen.findByText(/无法确认仍是原账号/)).toBeVisible();
    expect(screen.getByRole("button", { name: "submissionUploadStart" })).toBeDisabled();
    expect(screen.getByText("S1.txt")).toBeVisible();
  });

  it("keeps unknown HTTP failures generic instead of exposing raw server details", async () => {
    const { container } = renderPage();
    fireEvent.change(container.querySelector('input[type="file"]')!, { target: { files: [new File(["synthetic source"], "answer.txt")] } });
    await waitFor(() => expect(screen.getByRole("combobox", { name: "配置名称" })).toHaveValue("provider-default"));
    mutateAsync.mockRejectedValueOnce(new APIError(500, "private server path", { error: { code: "unknown_backend_failure", message: "private server path" } }));
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
    const alert = await screen.findByText("submissionUploadErrorGeneric", { selector: "p[role='alert']" });
    expect(alert).not.toHaveTextContent("private server path");
    expect(screen.getByText("answer.txt")).toBeInTheDocument();
  });
  it.each(["answer.txt", "answer.md", "answer.markdown", "answer.pdf", "answer.bmp", "answer.tif", "answer.tiff", "answer.jpeg", "answers.tar.gz"])("accepts the supported submission suffix %s", async filename => {
    const { container } = renderPage();
    const input = container.querySelector('input[type="file"]')!;
    expect(input.getAttribute("accept")).toContain(filename.slice(filename.lastIndexOf(".")));
    fireEvent.change(input, { target: { files: [new File(["synthetic frontend selection"], filename)] } });
    expect(screen.getByText(filename)).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("combobox", { name: "配置名称" })).toHaveValue("provider-default"));
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
    await waitFor(() => expect(mutateAsync).toHaveBeenCalledOnce());
    expect(mutateAsync.mock.calls[0][0].file.name).toBe(filename);
  });

  it.each(["csv", "rst", "tsv"])("rejects .%s submissions from selection and drag/drop without changing roster formats", async suffix => {
    const { container } = renderPage();
    const input = container.querySelector('input[type="file"]')!;
    expect(input.getAttribute("accept")).not.toContain(`.${suffix}`);
    fireEvent.change(input, { target: { files: [new File(["valid answer"], "answer.txt")] } });
    const invalid = new File(["not a supported submission"], `answer.${suffix}`);
    fireEvent.change(input, { target: { files: [invalid] } });
    expect(screen.getByRole("alert")).toHaveTextContent("submissionUploadUnsupported");
    expect(screen.getByText("answer.txt")).toBeInTheDocument();
    fireEvent.drop(screen.getByRole("button", { name: "submissionUploadChoose" }), { dataTransfer: { files: [invalid] } });
    expect(screen.getByRole("alert")).toHaveTextContent("submissionUploadUnsupported");
    expect(screen.queryByText(`answer.${suffix}`)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("radio", { name: "submissionUploadIdentityRoster" }));
    expect(container.querySelectorAll('input[type="file"]')[1]).toHaveAttribute("accept", ".csv,.tsv,.txt");
    expect(mutateAsync).not.toHaveBeenCalled();
  });

  it.each(["csv", "rst"])("does not submit restored .%s draft bytes under the new format contract", async suffix => {
    const owner = "submission-teacher", scope = "submissions:task-1";
    const saved = { ...initialSubmissionDraft(), recognitionProviderId: "provider-default",
      selectedFile: new File(["legacy submission"], `legacy.${suffix}`) };
    const prior = await readPageDraft(owner, scope, submissionDraftCodec);
    await writePageDrafts([preparePageDraft(owner, scope, "older-input-version", saved, submissionDraftCodec, prior.epoch, null)]);
    const { container } = renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "恢复保留的内容" }));
    await screen.findByText(`legacy.${suffix}`);
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
    expect(screen.getByRole("alert")).toHaveTextContent("submissionUploadUnsupported");
    expect(mutateAsync).not.toHaveBeenCalled();
    fireEvent.change(container.querySelector('input[type="file"]')!, { target: { files: [new File(["replacement"], "fixed.txt")] } });
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
    await waitFor(() => expect(mutateAsync).toHaveBeenCalledOnce());
    expect(mutateAsync.mock.calls[0][0].file.name).toBe("fixed.txt");
  });

  it.each(["csv", "rst"])("requires replacement of saved .%s server input before a fresh recognition run", async suffix => {
    inputState.input = { job_id: "prior", stored_file_id: "saved-source", filename: `saved.${suffix}`, available: true,
      identity_mode: "filename", roster_count: 0, recognition_provider_id: "provider-default" };
    renderPage();
    await screen.findByText(`saved.${suffix}`);
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
    expect(screen.getByRole("alert")).toHaveTextContent("submissionUploadUnsupported");
    expect(mutateAsync).not.toHaveBeenCalled();
  });

  it("directs a teacher back to question review when the upload is blocked by question materials", async () => {
    const { container } = renderPage();
    fireEvent.change(container.querySelector('input[type="file"]')!, { target: { files: [new File(["answer"], "answer.txt")] } });
    await waitFor(() => expect(screen.getByRole("combobox", { name: "配置名称" })).toHaveValue("provider-default"));
    mutateAsync.mockRejectedValueOnce(new APIError(409, "question_review_blocked", { error: { code: "question_review_blocked" } }));
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
    expect(await screen.findByText(/请返回「审核题目资料」/, { selector: "p[role='alert']" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "审核题目资料" })).toHaveAttribute("href", "/tasks/task-1/questions");
    expect(screen.queryByText(/若仍失败，请联系管理员/)).not.toBeInTheDocument();
    expect(screen.getByText("answer.txt")).toBeInTheDocument();
  });

  it("keeps a failed request's recovery actions with the file and model that produced it", async () => {
    const { container } = renderPage();
    const input = container.querySelector('input[type="file"]')!;
    const model = screen.getByRole("combobox", { name: "配置名称" });
    await waitFor(() => expect(model).toHaveValue("provider-default"));
    const file = new File(["first"], "answer.png");
    fireEvent.change(input, { target: { files: [file] } });
    const failure = new APIError(422, "failed", { detail: { code: "image_recognition_unconfirmed" } });
    mutateAsync.mockRejectedValueOnce(failure).mockRejectedValueOnce(failure);
    const start = screen.getByRole("button", { name: "submissionUploadStart" });
    fireEvent.click(start);
    await screen.findByRole("button", { name: "暂存并更换模型" });
    fireEvent.change(model, { target: { value: "provider-new" } });
    await waitFor(() => expect(start).toBeEnabled());
    expect(screen.queryByRole("button", { name: "暂存并更换模型" })).toBeNull();
    fireEvent.click(start);
    await screen.findByRole("button", { name: "暂存并更换模型" });
    const replacement = new File(["second"], "answer.png");
    fireEvent.change(input, { target: { files: [replacement] } });
    expect(screen.queryByRole("button", { name: "暂存并更换模型" })).toBeNull();
    fireEvent.click(start);
    await screen.findByText("progress page");
    expect(mutateAsync.mock.calls.map(([request]) => [request.file, request.recognitionProviderId]))
      .toEqual([[file, "provider-default"], [file, "provider-new"], [replacement, "provider-new"]]);
    expect(mutateAsync.mock.calls[2][0].file).toBe(replacement);
  });

  it("clears the pixel-limit warning when a replacement submission is selected", async () => {
    const { container } = renderPage();
    const input = container.querySelector('input[type="file"]')!;
    fireEvent.change(input, { target: { files: [new File(["original"], "large.png")] } });
    await waitFor(() => expect(screen.getByRole("combobox", { name: "配置名称" })).toHaveValue("provider-default"));
    mutateAsync.mockRejectedValueOnce(new APIError(413, "image_pixel_limit_exceeded", { detail: { code: "image_pixel_limit_exceeded", max_pixels: 30000000 } }));
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
    await screen.findByText(/图片总像素.*30,000,000/, { selector: "p[role='alert']" });
    fireEvent.change(input, { target: { files: [new File(["replacement"], "smaller.png")] } });
    expect(screen.getByText("smaller.png")).toBeInTheDocument();
    expect(screen.queryAllByText(/图片总像素/)).toHaveLength(0);
    expect(mutateAsync).toHaveBeenCalledOnce();
  });

  it("shows the same supported-format guidance when the server rejects a submission", async () => {
    const { container } = renderPage();
    fireEvent.change(container.querySelector('input[type="file"]')!, { target: { files: [new File(["synthetic archive"], "answers.zip")] } });
    await waitFor(() => expect(screen.getByRole("combobox", { name: "配置名称" })).toHaveValue("provider-default"));
    mutateAsync.mockRejectedValueOnce(new APIError(422, "submission_source_unsupported", { detail: { code: "submission_source_unsupported" } }));
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
    expect(await screen.findByText("submissionUploadUnsupported", { selector: "p[role='alert']" })).toBeInTheDocument();
    expect(screen.getByText("answers.zip")).toBeInTheDocument();
  });

  it.each(["choose", "drop"])("rejects answers over 20 MiB via %s while keeping the previous selection", async method => {
    const { container } = renderPage();
    const input = container.querySelector('input[type="file"]')!;
    const allowed = new File(["small fixture, reported boundary size"], "limit.txt");
    Object.defineProperty(allowed, "size", { value: 20 * 1024 * 1024 });
    fireEvent.change(input, { target: { files: [allowed] } });
    expect(screen.getByText("limit.txt")).toBeInTheDocument();
    const oversized = new File(["small fixture, reported oversize"], "oversized.txt");
    Object.defineProperty(oversized, "size", { value: 20 * 1024 * 1024 + 1 });
    if (method === "drop") fireEvent.drop(screen.getByRole("button", { name: "submissionUploadChoose" }), { dataTransfer: { files: [oversized] } });
    else fireEvent.change(input, { target: { files: [oversized] } });
    expect(screen.getByRole("alert")).toHaveTextContent("20 MiB");
    expect(screen.getByText("limit.txt")).toBeInTheDocument();
    expect(screen.queryByText("oversized.txt")).not.toBeInTheDocument();
    expect(mutateAsync).not.toHaveBeenCalled();
  });
  it("uses the 5 MiB roster limit for TXT rosters and 20 MiB for an answer photo", async () => {
    const { container } = renderPage();
    fireEvent.click(screen.getByRole("radio", { name: "submissionUploadIdentityRoster" }));
    const inputs = container.querySelectorAll('input[type="file"]');
    for (const [index, name, bytes] of [[0, "answer.jpg", 20], [1, "roster.txt", 5]] as const) {
      const file = new File(["fixture"], name);
      Object.defineProperty(file, "size", { value: bytes * 1024 ** 2 });
      fireEvent.change(inputs[index]!, { target: { files: [file] } });
      expect(screen.getByText(name)).toBeInTheDocument();
    }
    const over = new File(["fixture"], "large.txt");
    Object.defineProperty(over, "size", { value: 5 * 1024 ** 2 + 1 });
    fireEvent.change(inputs[1]!, { target: { files: [over] } });
    expect(screen.getByRole("alert")).toHaveTextContent("5 MiB");
    expect(screen.getByText("roster.txt")).toBeInTheDocument();
  });

  it("checks the 150 MiB ZIP upload boundary and retains an earlier selection", async () => {
    const { container } = renderPage();
    const input = container.querySelector('input[type="file"]')!;
    const selected = new File(["selection"], "class.zip");
    Object.defineProperty(selected, "size", { value: 150 * 1024 ** 2 });
    fireEvent.change(input, { target: { files: [selected] } });
    expect(await screen.findByText("class.zip")).toBeInTheDocument();
    const over = new File(["selection"], "oversized.zip");
    Object.defineProperty(over, "size", { value: 150 * 1024 ** 2 + 1 });
    fireEvent.change(input, { target: { files: [over] } });
    expect(screen.getByRole("alert")).toHaveTextContent("150 MiB");
    expect(screen.getByText("class.zip")).toBeInTheDocument();
    expect(mutateAsync).not.toHaveBeenCalled();
  });

  it.each(["roster.csv", "roster.tsv", "roster.txt"])("keeps %s available only in the roster selector and sends its bytes", async filename => {
    const { container } = renderPage();
    const submissionInput = container.querySelector('input[type="file"]')!;
    expect(submissionInput.getAttribute("accept")).not.toContain(".tsv");
    fireEvent.change(submissionInput, { target: { files: [new File(["answer"], "S1_Alice.txt")] } });
    fireEvent.click(screen.getByRole("radio", { name: "submissionUploadIdentityRoster" }));
    const rosterInput = container.querySelectorAll('input[type="file"]')[1]!;
    expect(rosterInput).toHaveAttribute("accept", ".csv,.tsv,.txt");
    const bytes = filename.endsWith("csv") ? "student_id,name\nS1,Alice\n" : "student_id\tname\nS1\tAlice\n";
    fireEvent.change(rosterInput, { target: { files: [new File([bytes], filename)] } });
    await waitFor(() => expect(screen.getByRole("combobox", { name: "配置名称" })).toHaveValue("provider-default"));
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
    await waitFor(() => expect(mutateAsync).toHaveBeenCalledOnce());
    expect(mutateAsync.mock.calls[0][0].rosterFile.name).toBe(filename);
    expect(await mutateAsync.mock.calls[0][0].rosterFile.text()).toBe(bytes);
  });

  it.each(["zh-CN", "en-US"])("shows the actual roster error and permits replacement without losing answers (%s)", async locale => {
    copy.locale = locale;
    try {
      const { container } = renderPage();
      fireEvent.change(container.querySelector('input[type="file"]')!, { target: { files: [new File(["answer"], "S1_Alice.txt")] } });
      fireEvent.click(screen.getByRole("radio", { name: "submissionUploadIdentityRoster" }));
      const rosterInput = container.querySelectorAll('input[type="file"]')[1]!;
      fireEvent.change(rosterInput, { target: { files: [new File(["student_id,name\nS1,Alice"], "bad.tsv")] } });
      await waitFor(() => expect(screen.getByRole("combobox", { name: locale === "zh-CN" ? "配置名称" : "Preset name" })).toHaveValue("provider-default"));
      const error = new APIError(422, "submission_roster_delimiter_mismatch", { error: { code: "submission_roster_delimiter_mismatch" } });
      mutateAsync.mockRejectedValueOnce(error);
      fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
      await screen.findByText(userFacingError(error, locale), { selector: "p[role='alert']" });
      expect(screen.getByText("S1_Alice.txt")).toBeInTheDocument();
      fireEvent.change(rosterInput, { target: { files: [new File(["student_id\tname\nS1\tAlice"], "fixed.tsv")] } });
      expect(screen.queryByText(userFacingError(error, locale), { selector: "p[role='alert']" })).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
      await waitFor(() => expect(mutateAsync).toHaveBeenCalledTimes(2));
      expect(mutateAsync.mock.calls[1][0].rosterFile.name).toBe("fixed.tsv");
      expect(mutateAsync.mock.calls[1][0].file.name).toBe("S1_Alice.txt");
    } finally { copy.locale = "zh-CN"; }
  });
  it.each(["zh-CN", "en-US"])("localizes upload network errors and keeps selected input (%s)", async locale => {
    copy.locale = locale;
    try {
      const { container } = renderPage();
      fireEvent.change(container.querySelector('input[type="file"]')!, { target: { files: [new File(["answers"], "S003_Li.png", { type: "image/png" })] } });
      await waitFor(() => expect(screen.getByRole("combobox", { name: locale === "zh-CN" ? "配置名称" : "Preset name" })).toHaveValue("provider-default"));
      mutateAsync.mockRejectedValueOnce(new APIError(0, "Network Error"));
      fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
      const alert = await screen.findByText(userFacingError(new APIError(0, "Network Error"), locale), { selector: "p[role='alert']" });
      expect(alert).not.toHaveTextContent("Network Error");
      expect(alert.textContent).toMatch(locale === "zh-CN" ? /网络|连接/ : /connect|network|reach/i);
      expect(screen.getByText("S003_Li.png")).toBeInTheDocument();
      expect(mutateAsync).toHaveBeenCalledOnce();
    } finally { copy.locale = "zh-CN"; }
  });
  beforeEach(async () => {
  inputState.input = null;
    vi.stubGlobal("Blob", Blob); vi.stubGlobal("File", File);
    await clearPageDrafts();

    providers.enabled = true;
    mutateAsync.mockReset();
    retryMutateAsync.mockReset();
    mutateAsync.mockResolvedValue({ status: "started", task_id: "task-1" });
    retryMutateAsync.mockResolvedValue({ status: "started", task_id: "task-retry" });
    taskState.data = {
      task_id: "task-1",
      status: "problems_ready",
      workflow_revision: 0,
      grading_setup_configured: true,
      student_count: 0,
      submission_file_name: null,
      pending_submission_file_name: null,
      last_failed_job_id: null,
      error: null,
      submission_sources: [],
    };
  });

  it.each(["zh-CN", "en-US"])("requires a replacement file after returning from immutable failures (%s)", async locale => {
    copy.locale = locale;
    try {
      Object.assign(taskState.data, { status: "error", last_failed_job_id: "failed-job",
        pending_submission_file_name: "bad.zip", submission_sources: [{
          source_id: "bad", file_id: "bad-file", file_name: "bad.pdf", content_type: "text/plain",
          size_bytes: 8, status: "failed", internal_status: "source_read_failed", reason_code: "submission_source_content_type_mismatch",
          retryable: false, requires_reupload: true, matched_answer_count: 0, unknown_question_ids: [],
          job_id: "failed-job", attempt: 1, created_at: 1,
        }] });
      inputState.input = { job_id: "failed-job", stored_file_id: "saved-upload", filename: "bad.zip",
        available: true, identity_mode: "filename", roster_count: 0, recognition_provider_id: "provider-default" };
      const { container } = renderPage();
      await screen.findByText("bad.zip");
      expect(screen.queryByText(locale === "zh-CN" ? "原文件与设置已恢复，可直接重试。" : "Your file and settings are restored. You can retry.")).not.toBeInTheDocument();
      const start = screen.getByRole("button", { name: locale === "zh-CN" ? "重新识别全部作答" : "Recognize All Submissions Again" });
      expect(start).toBeDisabled();
      fireEvent.click(start);
      expect(mutateAsync).not.toHaveBeenCalled();
      fireEvent.change(container.querySelector('input[type="file"]')!, { target: { files: [new File(["Question 1: answer"], "fixed.txt", { type: "text/plain" })] } });
      await waitFor(() => expect(screen.getByRole("button", { name: "submissionUploadStart" })).toBeEnabled());
      fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
      await waitFor(() => expect(mutateAsync).toHaveBeenCalledOnce());
      expect(mutateAsync.mock.calls[0][0].file.name).toBe("fixed.txt");
    } finally { copy.locale = "zh-CN"; }
  });

  it("blocks a stale restored input after the server requires reupload, then accepts a replacement", async () => {
    Object.assign(taskState.data, { status: "error", last_failed_job_id: "failed-job", pending_submission_file_name: "bad.zip" });
    inputState.input = { job_id: "failed-job", stored_file_id: "saved-upload", filename: "bad.zip",
      available: true, identity_mode: "filename", roster_count: 0, recognition_provider_id: "provider-default" };
    mutateAsync.mockRejectedValueOnce(new APIError(409, "submission_retry_requires_reupload", { error: { code: "submission_retry_requires_reupload" } }));
    const { container } = renderPage();
    await screen.findByText("bad.zip");
    const start = screen.getByRole("button", { name: "重新识别全部作答" });
    fireEvent.click(start);
    await waitFor(() => expect(start).toBeDisabled());
    expect(screen.queryByText("submissionUploadErrorGeneric")).not.toBeInTheDocument();
    expect(mutateAsync).toHaveBeenCalledOnce();
    fireEvent.change(container.querySelector('input[type="file"]')!, { target: { files: [new File(["fixed"], "fixed.txt", { type: "text/plain" })] } });
    await waitFor(() => expect(screen.getByRole("button", { name: "submissionUploadStart" })).toBeEnabled());
  });

  it("saves both answer and roster bytes before recovery and keeps the new model on browser back", async () => {
    const { container, router } = renderPage();
    fireEvent.change(container.querySelector('input[type="file"]')!, { target: { files: [new File(["answer bytes"], "S003_Li.png", { type: "image/png" })] } });
    fireEvent.click(screen.getByRole("radio", { name: "submissionUploadIdentityRoster" }));
    const inputs = container.querySelectorAll('input[type="file"]');
    fireEvent.change(inputs[1]!, { target: { files: [new File(["student_id,name\nS003,Li"], "roster.csv", { type: "text/csv" })] } });
    await waitFor(() => expect(screen.getByRole("combobox", { name: "配置名称" })).toHaveValue("provider-default"));
    mutateAsync.mockRejectedValueOnce(new APIError(422, "image_recognition_unconfirmed", { detail: { code: "image_recognition_unconfirmed" } }));
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
    fireEvent.click(await screen.findByRole("button", { name: "暂存并去验证" }));
    await screen.findByText("BYOK");
    expect(router.state.location.search).toContain("returnTo=%2Ftasks%2Ftask-1%2Fsubmissions%2Fupload");
    rememberImageReturn("submission-teacher", "/tasks/task-1/submissions/upload", "provider-new");
    await act(async () => { await router.navigate(-1); });
    await waitFor(() => expect(screen.getByRole("combobox", { name: "配置名称" })).toHaveValue("provider-new"));
    expect(screen.getByText("S003_Li.png")).toBeInTheDocument();
    expect(screen.getByText("roster.csv")).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "submissionUploadIdentityRoster" })).toHaveAttribute("aria-checked", "true");
    expect(mutateAsync).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
    await waitFor(() => expect(mutateAsync).toHaveBeenCalledTimes(2));
    const request = mutateAsync.mock.calls[1][0];
    expect(request.recognitionProviderId).toBe("provider-new");
    expect(await request.file.text()).toBe("answer bytes");
    expect(await request.rosterFile.text()).toBe("student_id,name\nS003,Li");
  });
  it("focuses the missing file control instead of leaving the teacher at an unexplained error", async () => {
    renderPage("missing-file-qa");
    await waitFor(() => expect(screen.getByRole("combobox", { name: "配置名称" })).toHaveValue("provider-default"));
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
    expect(screen.getByRole("button", { name: "submissionUploadChoose" })).toHaveFocus();
    expect(screen.getAllByRole("alert").some((item) => item.textContent?.includes("尚未选择作答文件"))).toBe(true);
    expect(window.alert).toHaveBeenCalledWith(expect.stringContaining("尚未选择作答文件"));
    expect(mutateAsync).not.toHaveBeenCalled();
  });
  it("links a missing model directly to BYOK while retaining the task return path", async () => {
    providers.enabled = false;
    renderPage("missing-model-qa");
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
    const link = screen.getByRole("link", { name: "submissionUploadConfigureModels" });
    expect(link).toHaveAttribute("href", "/settings/byok?returnTo=%2Ftasks%2Fmissing-model-qa%2Fsubmissions%2Fupload");
    await waitFor(() => expect(link).toHaveFocus());
    expect(mutateAsync).not.toHaveBeenCalled();
  });

  it.each([
    ["submissionUploadIdentityManual", "S1_Alex.pdf"],
    ["submissionUploadIdentityFilename", "answers.zip"],
  ])("clears only the stale roster requirement when switching to %s", async (mode, filename) => {
    const { container } = renderPage();
    const file = new File(["local selection fixture; no OCR"], filename);
    fireEvent.change(container.querySelector('input[type="file"]')!, { target: { files: [file] } });
    await waitFor(() => expect(screen.getByRole("combobox", { name: "配置名称" })).toHaveValue("provider-default"));
    const roster = screen.getByRole("radio", { name: "submissionUploadIdentityRoster" });
    const start = screen.getByRole("button", { name: "submissionUploadStart" });
    fireEvent.click(roster);
    fireEvent.click(start);
    expect(container.querySelector("#submission-roster-required")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "submissionUploadRosterChoose" })).toHaveAttribute("aria-describedby", "submission-roster-required");
    expect(mutateAsync).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("radio", { name: mode }));
    expect(screen.getByRole("radio", { name: mode })).toHaveAttribute("aria-checked", "true");
    expect(container.querySelector("#submission-roster-required")).not.toBeInTheDocument();
    expect(screen.queryByText(/尚未选择学生名单/)).not.toBeInTheDocument();
    expect(screen.getByText(filename)).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "配置名称" })).toHaveValue("provider-default");

    // Clearing the validation state must not merely hide it in other modes.
    fireEvent.click(roster);
    expect(container.querySelector("#submission-roster-required")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "submissionUploadRosterChoose" })).not.toHaveAttribute("aria-describedby");
    fireEvent.click(start);
    expect(container.querySelector("#submission-roster-required")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "submissionUploadRosterChoose" })).toHaveFocus();
    expect(mutateAsync).not.toHaveBeenCalled();
  });

  it("retains the missing submission error and its accessible association across identity modes", async () => {
    const { container } = renderPage();
    await waitFor(() => expect(screen.getByRole("combobox", { name: "配置名称" })).toHaveValue("provider-default"));
    fireEvent.click(screen.getByRole("radio", { name: "submissionUploadIdentityRoster" }));
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
    for (const mode of ["submissionUploadIdentityManual", "submissionUploadIdentityFilename"]) {
      fireEvent.click(screen.getByRole("radio", { name: mode }));
      expect(container.querySelector("#submission-file-required")).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "submissionUploadChoose" })).toHaveAttribute("aria-describedby", "submission-file-required");
      fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
      expect(mutateAsync).not.toHaveBeenCalled();
    }
  });

  it("clears stale roster errors when deleting the draft resets the identity mode", async () => {
    const { container } = renderPage();
    await waitFor(() => expect(screen.getByRole("combobox", { name: "配置名称" })).toHaveValue("provider-default"));
    fireEvent.change(container.querySelector('input[type="file"]')!, { target: { files: [new File(["answer"], "S1_Alex.pdf")] } });
    fireEvent.click(screen.getByRole("radio", { name: "submissionUploadIdentityRoster" }));
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
    expect(container.querySelector("#submission-roster-required")).toBeInTheDocument();
    const confirmation = vi.spyOn(window, "confirm").mockReturnValue(true);
    try {
      fireEvent.click(screen.getByRole("button", { name: "删除本页草稿" }));
      await waitFor(() => expect(screen.getByRole("radio", { name: "submissionUploadIdentityFilename" })).toHaveAttribute("aria-checked", "true"));
      expect(container.querySelector("#submission-roster-required")).not.toBeInTheDocument();
      expect(screen.queryByText(/尚未选择学生名单/)).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole("radio", { name: "submissionUploadIdentityRoster" }));
      expect(container.querySelector("#submission-roster-required")).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
      expect(container.querySelector("#submission-file-required")).toBeInTheDocument();
      expect(mutateAsync).not.toHaveBeenCalled();
    } finally { confirmation.mockRestore(); }
  });

  it.each(["filename", "manual_review", "roster"] as const)("reconciles roster validation when restoring a %s draft", async (identityMode) => {
    const owner = "submission-teacher", scope = "submissions:task-1";
    const saved = { ...initialSubmissionDraft(), identityMode, recognitionProviderId: "provider-default",
      selectedFile: new File(["saved answer"], "saved.pdf"),
      rosterFile: identityMode === "roster" ? new File(["student_id,name\nS1,Alex"], "saved-roster.csv") : null };
    const prior = await readPageDraft(owner, scope, submissionDraftCodec);
    await writePageDrafts([preparePageDraft(owner, scope, "older-input-version", saved, submissionDraftCodec, prior.epoch, null)]);
    const { container } = renderPage();
    await screen.findByRole("button", { name: "恢复保留的内容" });
    await waitFor(() => expect(screen.getByRole("combobox", { name: "配置名称" })).toHaveValue("provider-default"));
    fireEvent.change(container.querySelector('input[type="file"]')!, { target: { files: [new File(["current"], "current.pdf")] } });
    fireEvent.click(screen.getByRole("radio", { name: "submissionUploadIdentityRoster" }));
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
    expect(container.querySelector("#submission-roster-required")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "恢复保留的内容" }));
    await screen.findByText("saved.pdf");
    expect(container.querySelector("#submission-roster-required")).not.toBeInTheDocument();
    expect(screen.queryByText(/尚未选择学生名单/)).not.toBeInTheDocument();
    expect(container.querySelector('[aria-describedby="submission-roster-required"]')).not.toBeInTheDocument();
    expect(mutateAsync).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
    await waitFor(() => expect(mutateAsync).toHaveBeenCalledOnce());
    expect(mutateAsync).toHaveBeenCalledWith(expect.objectContaining({ identityMode, file: expect.objectContaining({ name: "saved.pdf" }),
      rosterFile: identityMode === "roster" ? expect.objectContaining({ name: "saved-roster.csv" }) : null }));
  });

  it("still requires an enabled model after identity mode changes", async () => {
    providers.enabled = false;
    const { container } = renderPage();
    fireEvent.change(container.querySelector('input[type="file"]')!, { target: { files: [new File(["answer"], "S1_Alex.pdf")] } });
    for (const mode of ["submissionUploadIdentityRoster", "submissionUploadIdentityManual", "submissionUploadIdentityFilename"]) {
      fireEvent.click(screen.getByRole("radio", { name: mode }));
      fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
      expect(screen.getByRole("link", { name: "submissionUploadConfigureModels" })).toBeInTheDocument();
      expect(mutateAsync).not.toHaveBeenCalled();
    }
  });

  it("retains image capability recovery after identity mode changes", async () => {
    const { container } = renderPage();
    fireEvent.change(container.querySelector('input[type="file"]')!, { target: { files: [new File(["scan"], "S1_Alex.pdf")] } });
    await waitFor(() => expect(screen.getByRole("combobox", { name: "配置名称" })).toHaveValue("provider-default"));
    mutateAsync.mockRejectedValue(new APIError(422, "image_recognition_unconfirmed", { detail: { code: "image_recognition_unconfirmed" } }));
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
    await screen.findByRole("button", { name: "暂存并去验证" });
    fireEvent.click(screen.getByRole("radio", { name: "submissionUploadIdentityRoster" }));
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
    expect(container.querySelector("#submission-roster-required")).toBeInTheDocument();
    for (const mode of ["submissionUploadIdentityManual", "submissionUploadIdentityFilename"]) {
      fireEvent.click(screen.getByRole("radio", { name: mode }));
      expect(screen.getByRole("button", { name: "暂存并去验证" })).toBeInTheDocument();
      expect(screen.getByText("S1_Alex.pdf")).toBeInTheDocument();
    }
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
    await waitFor(() => expect(mutateAsync).toHaveBeenCalledTimes(2));
    expect(screen.queryByText("progress page")).not.toBeInTheDocument();
    expect(await screen.findByRole("button", { name: "暂存并去验证" })).toBeInTheDocument();
  });

  it.each([
    ["submissionUploadIdentityRoster", "roster"],
    ["submissionUploadIdentityManual", "manual_review"],
    ["submissionUploadIdentityFilename", "filename"],
  ])("preserves selected files and submits once with only the roster appropriate to %s", async (label, identityMode) => {
    const { container } = renderPage();
    const file = new File(["answer selection fixture"], "answers.zip");
    const rosterFile = new File(["student_id,name\nS1,Alex"], "roster.csv");
    fireEvent.change(container.querySelector('input[type="file"]')!, { target: { files: [file] } });
    fireEvent.click(screen.getByRole("radio", { name: "submissionUploadIdentityRoster" }));
    fireEvent.change(container.querySelectorAll('input[type="file"]')[1]!, { target: { files: [rosterFile] } });
    fireEvent.click(screen.getByRole("radio", { name: "submissionUploadIdentityManual" }));
    fireEvent.click(screen.getByRole("radio", { name: "submissionUploadIdentityRoster" }));
    expect(screen.getByText("roster.csv")).toBeInTheDocument();
    expect(await screen.findByText("answers.zip")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("radio", { name: label }));
    await waitFor(() => expect(screen.getByRole("combobox", { name: "配置名称" })).toHaveValue("provider-default"));
    let finish!: (result: unknown) => void;
    mutateAsync.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
    const start = screen.getByRole("button", { name: "submissionUploadStart" });
    fireEvent.click(start);
    fireEvent.click(start);
    expect(mutateAsync).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      file, identityMode, rosterFile: identityMode === "roster" ? rosterFile : null,
      reuseRosterFromJobId: null, recognitionProviderId: "provider-default", expectedWorkflowRevision: 0,
    }));
    await act(async () => { finish({ status: "started" }); });
    expect(await screen.findByText("progress page")).toBeInTheDocument();
  });

  it("offers DOCX and programming source in the student submission file picker", () => {
    const { container } = renderPage();
    const input = container.querySelector('input[type="file"]') as HTMLInputElement;
    expect(input.accept.split(",")).toEqual(expect.arrayContaining([".docx", ".py", ".c", ".cc", ".cpp"]));
  });

  it.each([
    ["picker", "S001_Alice.docx"],
    ["picker", "S001_Alice.DOCX"],
    ["drop", "S001_Alice.docx"],
    ["drop", "S001_Alice.DOCX"],
    ["picker", "S001_Alice.py"],
    ["drop", "S001_Alice.CPP"],
  ])("keeps a supported submission selected through %s and submits its original file (%s)", async (method, filename) => {
    const { container } = renderPage();
    const file = new File(["opaque document bytes"], filename, {
      type: filename.toLowerCase().endsWith(".docx") ? "application/vnd.openxmlformats-officedocument.wordprocessingml.document" : "text/plain",
    });
    if (method === "picker") {
      fireEvent.change(container.querySelector('input[type="file"]')!, { target: { files: [file] } });
    } else {
      fireEvent.drop(screen.getByRole("button", { name: "submissionUploadChoose" }), {
        dataTransfer: { files: [file] },
      });
    }
    expect(screen.getByText(filename)).toBeInTheDocument();
    expect(screen.queryByText("submissionUploadUnsupported")).not.toBeInTheDocument();
    expect(mutateAsync).not.toHaveBeenCalled();
    await waitFor(() => expect(screen.getByRole("combobox", { name: "配置名称" })).toHaveValue("provider-default"));
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
    await waitFor(() => expect(mutateAsync).toHaveBeenCalledWith(expect.objectContaining({
      taskId: "task-1", file, identityMode: "filename", recognitionProviderId: "provider-default",
    })));
    expect(await screen.findByText("progress page")).toBeInTheDocument();
  });

  it("rejects an empty DOCX before recognition", async () => {
    const { container } = renderPage();
    fireEvent.change(container.querySelector('input[type="file"]')!, {
      target: { files: [new File([], "S001_Alice.docx")] },
    });
    expect(screen.getByText(/所选作答文件为空/)).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("combobox", { name: "配置名称" })).toHaveValue("provider-default"));
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
    expect(mutateAsync).not.toHaveBeenCalled();
  });

  it("does not accept a DOCX-looking executable filename", async () => {
    const { container } = renderPage();
    const filename = "S001_Alice.docx.exe";
    fireEvent.change(container.querySelector('input[type="file"]')!, {
      target: { files: [new File(["not a document"], filename)] },
    });
    expect(screen.getByText("submissionUploadUnsupported")).toBeInTheDocument();
    expect(screen.queryByText(filename)).not.toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("combobox", { name: "配置名称" })).toHaveValue("provider-default"));
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
    expect(mutateAsync).not.toHaveBeenCalled();
  });

  it("accepts a student image and sends it through the submission parsing mutation", async () => {
    const { container } = renderPage();
    const input = container.querySelector('input[type="file"]') as HTMLInputElement;

    expect(input.accept).toContain(".jpg");
    expect(input.accept).toContain(".jpeg");
    expect(input.accept).toContain(".png");
    expect(input.accept).toContain(".webp");

    const image = new File(["student answer"], "S003_Li_geography_notes.jpg", {
      type: "image/jpeg",
    });
    fireEvent.change(input, { target: { files: [image] } });
    await waitFor(() => expect(screen.getByRole("combobox", { name: "配置名称" })).toHaveValue("provider-default"));
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));

    await waitFor(() => {
      expect(mutateAsync).toHaveBeenCalledWith(expect.objectContaining({
        taskId: "task-1",
        file: image,
        identityMode: "filename",
        recognitionProviderId: "provider-default",
      }));
    });
    expect(await screen.findByText("progress page")).toBeInTheDocument();
  });

  it("keeps the one-file-per-student upload contract visible after file selection", () => {
    const { container } = renderPage();
    const input = container.querySelector('input[type="file"]') as HTMLInputElement;
    const submission = new File(["student answer"], "S003_Li.txt", {
      type: "text/plain",
    });

    fireEvent.change(input, { target: { files: [submission] } });

    expect(screen.getByText("submissionUploadFileContract")).toBeInTheDocument();
    expect(screen.getByText("S003_Li.txt")).toBeInTheDocument();
  });

  it("rejects empty submissions before starting recognition and accepts a replacement", async () => {
    const { container } = renderPage("empty-upload-test");
    const input = container.querySelector('input[type="file"]') as HTMLInputElement;
    fireEvent.change(input, { target: { files: [new File([], "empty.txt")] } });
    expect(screen.getByText(/所选作答文件为空/)).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("combobox", { name: "配置名称" })).toHaveValue("provider-default"));
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
    expect(mutateAsync).not.toHaveBeenCalled();
    const valid = new File(["1. answer"], "student.txt");
    fireEvent.change(input, { target: { files: [valid] } });
    expect(screen.queryByText(/所选作答文件为空/)).not.toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("combobox", { name: "配置名称" })).toHaveValue("provider-default"));
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
    await waitFor(() => expect(mutateAsync).toHaveBeenCalledWith(expect.objectContaining({ file: valid })));
  });

  it("starts a full round with current settings when recovering an original by job", async () => {
    taskState.data = {
      ...taskState.data,
      task_id: "task-retry",
      status: "error",
      workflow_revision: 7,
      pending_submission_file_name: "scan.pdf",
      last_failed_job_id: "job-failed",
    };
    const { container } = renderPage("task-retry");

    expect(screen.getByText("scan.pdf")).toBeInTheDocument();
    expect(screen.getByText(/原文件已保留/)).toBeInTheDocument();
    expect(screen.queryByText("submissionUploadExisting")).not.toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("combobox", { name: "配置名称" })).toHaveValue("provider-default"));
    fireEvent.click(screen.getByRole("radio", { name: "submissionUploadIdentityRoster" }));
    const roster = new File(["student_id,name\nS1,Alex"], "new-roster.csv", { type: "text/csv" });
    fireEvent.change(container.querySelectorAll('input[type="file"]')[1]!, { target: { files: [roster] } });
    fireEvent.click(screen.getByRole("button", { name: "重新识别全部作答" }));

    await waitFor(() => expect(mutateAsync).toHaveBeenCalledWith(expect.objectContaining({
      taskId: "task-retry",
      reuseInputFromJobId: "job-failed",
      file: null, identityMode: "roster", rosterFile: roster,
      recognitionProviderId: "provider-default",
      expectedWorkflowRevision: 7,
    })));
    expect(retryMutateAsync).not.toHaveBeenCalled();
    expect(await screen.findByText("progress page")).toBeInTheDocument();
  });

  it.each([
    [false, false], [true, false], [false, true], [true, true],
  ])("restarts a stopped run on the first click (restored input: %s, legacy: %s)", async (restored, legacy) => {
    taskState.data = { ...taskState.data, status: legacy ? "error" : "submissions_paused", error: legacy ? "operation_cancelled" : null,
      workflow_revision: 2, last_failed_job_id: "stopped-job", pending_submission_file_name: "scan.pdf" };
    if (restored) inputState.input = { job_id: "stopped-job", stored_file_id: "saved-file", filename: "scan.pdf",
      available: true, identity_mode: "filename", recognition_provider_id: "provider-default" };
    renderPage();
    await waitFor(() => expect(screen.getByRole("combobox", { name: "配置名称" })).toHaveValue("provider-default"));
    fireEvent.click(screen.getByRole("button", { name: "重新识别全部作答" }));
    await screen.findByText("progress page");
    expect(mutateAsync).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      expectedWorkflowRevision: 2, acknowledgePossibleDuplicateCall: true,
    }));
  });
});


it("keeps unsubmitted local files through task navigation but clears after a normal start", async () => {
  vi.stubGlobal("Blob", Blob); vi.stubGlobal("File", File);
  await clearPageDrafts(); mutateAsync.mockResolvedValue({ status: "started", task_id: "task-a" });
  taskState.data = { ...taskState.data, status: "problems_ready", pending_submission_file_name: null, submission_file_name: null, last_failed_job_id: null, student_count: 0 };
  const { container, router } = renderPage("task-a");
  fireEvent.change(container.querySelector('input[type="file"]')!, { target: { files: [new File(["answer"], "local-answer.txt")] } });
  await saveDraft();
  await act(async () => { await router.navigate("/tasks/task-b/submissions/upload?mode=teacher"); });
  expect(screen.queryByText("local-answer.txt")).not.toBeInTheDocument();
  await act(async () => { await router.navigate(-1); });
  await waitFor(() => expect(screen.getByText("local-answer.txt")).toBeInTheDocument());
  await act(async () => { await router.navigate("/settings/byok"); await router.navigate(-1); });
  await waitFor(() => expect(screen.getByText("local-answer.txt")).toBeInTheDocument());
  mutateAsync.mockClear();
  await waitFor(() => expect(screen.getByRole("combobox", { name: "配置名称" })).toHaveValue("provider-default"));
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
  expect(await screen.findByText("progress page")).toBeInTheDocument();
  expect(mutateAsync).toHaveBeenCalledTimes(1);
  await act(async () => { await router.navigate(-1); });
  expect(screen.queryByText("local-answer.txt")).not.toBeInTheDocument();

});

describe("submitted input recovery", () => {
  beforeEach(async () => { inputState.input = null; await clearPageDrafts(); mutateAsync.mockReset(); retryMutateAsync.mockReset(); mutateAsync.mockResolvedValue({ status: "started" }); taskState.data = { ...taskState.data, status: "problems_ready", pending_submission_file_name: null, submission_file_name: null, last_failed_job_id: null, student_count: 0 }; });
  it.each(["error", "submissions_paused"])("requires a roster before reparsing a stored file from %s", async (status) => {
    taskState.data = { ...taskState.data, status, pending_submission_file_name: "saved.pdf", last_failed_job_id: "prior" };
    inputState.input = { job_id: "prior", stored_file_id: "saved-pdf", filename: "saved.pdf", available: true, identity_mode: "filename", recognition_provider_id: "provider-default" };
    const { container } = renderPage();
    await screen.findByText("saved.pdf");
    await waitFor(() => expect(screen.getByRole("combobox", { name: "配置名称" })).toHaveValue("provider-default"));
    fireEvent.click(screen.getByRole("radio", { name: "submissionUploadIdentityRoster" }));
    fireEvent.click(screen.getByRole("button", { name: "重新识别全部作答" }));
    expect(mutateAsync).not.toHaveBeenCalled();
    expect(retryMutateAsync).not.toHaveBeenCalled();
    expect(window.alert).toHaveBeenCalledWith(expect.stringContaining("尚未选择学生名单"));
    expect(container.querySelector("#submission-roster-required")).toHaveTextContent("尚未选择学生名单");
    expect(screen.getByRole("button", { name: "submissionUploadRosterChoose" })).toHaveFocus();
    expect(screen.getByRole("button", { name: "submissionUploadRosterChoose" })).toHaveAttribute("aria-describedby", "submission-roster-required");
    expect(screen.getByText("saved.pdf")).toBeInTheDocument();

    const roster = new File(["student_id,name\nS1,Alex"], "roster.csv", { type: "text/csv" });
    fireEvent.change(container.querySelectorAll('input[type="file"]')[1]!, { target: { files: [roster] } });
    expect(screen.queryByText(/尚未选择学生名单/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "重新识别全部作答" }));
    await screen.findByText("progress page");
    expect(mutateAsync).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ file: null, storedFileId: "saved-pdf", identityMode: "roster", rosterFile: roster, reuseRosterFromJobId: null }));
    expect(retryMutateAsync).not.toHaveBeenCalled();
  });

  it.each(["error", "submissions_paused"])("reuses the saved roster when reparsing a stored file from %s", async (status) => {
    taskState.data = { ...taskState.data, status, pending_submission_file_name: "saved.pdf", last_failed_job_id: "prior" };
    inputState.input = { job_id: "prior", stored_file_id: "saved-pdf", filename: "saved.pdf", available: true, identity_mode: "roster", roster_name: "saved-roster.csv", roster_count: 2, recognition_provider_id: "provider-default" };
    renderPage();
    await screen.findByText("saved-roster.csv (2)");
    await waitFor(() => expect(screen.getByRole("combobox", { name: "配置名称" })).toHaveValue("provider-default"));
    fireEvent.click(screen.getByRole("button", { name: "重新识别全部作答" }));
    await screen.findByText("progress page");
    expect(mutateAsync).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ file: null, storedFileId: "saved-pdf", identityMode: "roster", rosterFile: null, reuseRosterFromJobId: "prior" }));
    expect(retryMutateAsync).not.toHaveBeenCalled();
  });

  it("requires reselection when the server says the failed job's original is unavailable", async () => {
    taskState.data = { ...taskState.data, status: "error", pending_submission_file_name: "saved.zip", last_failed_job_id: "prior" };
    inputState.input = { job_id: "prior", stored_file_id: null, filename: "saved.zip", available: false, identity_mode: "filename", roster_count: 0, recognition_provider_id: "provider-default" };
    const { container } = renderPage();
    await screen.findAllByText(/saved.zip.*请重新选择作答文件/);
    expect(screen.queryByText(/原文件已保留/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
    expect(window.alert).toHaveBeenCalledWith(expect.stringContaining("请重新选择作答文件"));
    expect(mutateAsync).not.toHaveBeenCalled();
    expect(retryMutateAsync).not.toHaveBeenCalled();
    fireEvent.change(container.querySelector('input[type="file"]')!, { target: { files: [new File(["answer"], "saved.zip")] } });
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
    await screen.findByText("progress page");
    expect(mutateAsync).toHaveBeenCalledTimes(1);
  });
  it("keeps filename-only roster guidance relevant to the current mode and file", async () => {
    inputState.input = { job_id: "prior", stored_file_id: "saved-pdf", filename: "saved.pdf", available: true, identity_mode: "roster", roster_name: "missing-roster.csv", roster_count: 0, recognition_provider_id: "provider-default" };
    const { container } = renderPage();
    await waitFor(() => expect(screen.getByRole("combobox", { name: "配置名称" })).toHaveValue("provider-default"));
    expect(container.querySelector("#submission-roster-required")).toHaveTextContent("missing-roster.csv");
    fireEvent.click(screen.getByRole("button", { name: "submissionUploadStart" }));
    expect(window.alert).toHaveBeenCalledWith(expect.stringContaining("请重新选择名单文件"));
    expect(mutateAsync).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("radio", { name: "submissionUploadIdentityManual" }));
    expect(screen.queryByText(/请重新选择名单文件/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("radio", { name: "submissionUploadIdentityRoster" }));
    expect(container.querySelector("#submission-roster-required")).toHaveTextContent("missing-roster.csv");
    fireEvent.change(container.querySelectorAll('input[type="file"]')[1]!, { target: { files: [new File(["student_id,name\nS1,Alex"], "roster.csv")] } });
    expect(screen.queryByText(/请重新选择名单文件/)).not.toBeInTheDocument();
    expect(screen.getByText("名单已就绪。")).toBeInTheDocument();
    expect(mutateAsync).not.toHaveBeenCalled();
  });
  it("labels restored failed-job inputs as a full restart and applies edited identity options", async () => {
    taskState.data = { ...taskState.data, status: "error", pending_submission_file_name: "saved.zip", last_failed_job_id: "prior" };
    inputState.input = { job_id: "prior", stored_file_id: "saved-zip", filename: "saved.zip", available: true, identity_mode: "roster", roster_name: "saved-roster.csv", roster_count: 2, recognition_provider_id: "provider-default" };
    const { router } = renderPage();
    await screen.findByText("saved.zip");
    expect(screen.getByText("saved-roster.csv (2)")).toBeInTheDocument();
    expect(screen.getByText(/原文件与设置已恢复，可直接重试/)).toBeInTheDocument();
    expect(screen.getByText("名单已就绪。")).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "submissionUploadIdentityRoster" })).toHaveAttribute("aria-checked", "true");
    expect(mutateAsync).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("radio", { name: "submissionUploadIdentityManual" }));
    fireEvent.click(screen.getByRole("button", { name: "重新识别全部作答" }));
    await screen.findByText("progress page");
    expect(mutateAsync).toHaveBeenCalledWith(expect.objectContaining({ file: null, storedFileId: "saved-zip", identityMode: "manual_review", reuseRosterFromJobId: null }));
    expect(retryMutateAsync).not.toHaveBeenCalled();
    await act(async () => { await router.navigate(-1); });
    await screen.findByText("saved.zip");
    expect(mutateAsync).toHaveBeenCalledTimes(1);
  });

});

async function saveDraft() { await waitFor(() => expect(screen.getByRole("button", { name: "暂存" })).toBeEnabled()); fireEvent.click(screen.getByRole("button", { name: "暂存" })); await waitFor(() => expect(screen.getByText(/已暂存 ·/)).toBeInTheDocument()); }
