import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { APIError } from "@/api/client";
import { ProblemRecognitionProgressPage } from "./ProblemRecognitionProgressPage";
vi.mock("@/api/hooks/byok", () => ({
  useByokConnections: () => ({ data: [] }),
  useBindByokModel: () => ({ mutateAsync: vi.fn() }),
  useRefreshByokConnection: () => ({ mutate: vi.fn() }),
}));

vi.mock("@/api/hooks/experts", () => ({ useProviderCatalog: () => ({ data: [] }) }));

const retryMutateAsync = vi.fn();
const manualMutateAsync = vi.fn();
let failedQuestions: string[] = [];
const refetchTask = vi.fn();
const refetchProgress = vi.fn();
const failedTask = {
  task_id: "question-task",
  status: "error",
  workflow_revision: 8,
  last_failed_job_id: "failed-question-job",
  question_recognition_provider_id: "provider-old",
  error: "provider_vision_not_supported",
};
let task = { ...failedTask };
let snapshot = { ...failedTask };
let isPolling = false;

vi.mock("@/api/hooks", () => ({
  useManuallyCompleteQuestionPreparation: () => ({ isPending: false, mutateAsync: manualMutateAsync }),
  useStageProviders: () => ({
    data: [
      {
        provider_id: "provider-old",
        provider_type: "openai",
        model: "text-only",
        enabled: true,
        is_default: false,
      },
      {
        provider_id: "provider-new",
        provider_type: "gemini",
        model: "vision-model",
        enabled: true,
        is_default: true,
      },
    ],
    isError: false,
    isLoading: false,
  }),
  useRetryQuestionPreparation: () => ({
    isPending: false,
    mutateAsync: retryMutateAsync,
  }),
  useTask: () => ({
    data: task,
    error: null,
    isFetching: false,
    refetch: refetchTask,
  }),
}));

vi.mock("@/hooks/useTaskProgress", () => ({
  useTaskProgress: () => ({
    data: snapshot,
    error: null,
    isFetching: isPolling,
    progress: {
      failed_question_ids: failedQuestions,
      error_detail: new APIError(422, "vision rejected", {
        detail: { code: snapshot.error },
      }),
      messages: [],
    },
    refetch: refetchProgress,
  }),
}));

vi.mock("@/components/new-task/NewTaskStepper", () => ({
  NewTaskStepper: () => null,
}));

vi.mock("@/i18n/I18nProvider", () => ({
  useI18n: () => ({ locale: "zh-CN", t: (key: string) => key }),
}));

describe("ProblemRecognitionProgressPage recovery", () => {
  beforeEach(() => {
    task = { ...failedTask };
    snapshot = { ...failedTask };
    isPolling = false;
    failedQuestions = [];
    manualMutateAsync.mockReset().mockResolvedValue({ status: "ready_for_review", first_question_id: "q2", workflow_revision: 9 });
    retryMutateAsync.mockReset();
    refetchTask.mockReset();
    refetchProgress.mockReset();
    retryMutateAsync.mockResolvedValue({ status: "started", job_id: "retry-job" });
  });

  it("routes a later submission failure to its own recovery actions", async () => {
    Object.assign(snapshot, { extract_job_id: "prepared", parse_job_id: "parse", last_failed_job_id: "parse" });
    render(<MemoryRouter initialEntries={["/tasks/question-task/problems/progress"]}><Routes>
      <Route path="/tasks/:taskId/problems/progress" element={<ProblemRecognitionProgressPage />} />
      <Route path="/tasks/:taskId/submissions/progress" element={<div>Submission recovery</div>} />
    </Routes></MemoryRouter>);
    expect(await screen.findByText("Submission recovery")).toBeVisible();
    expect(manualMutateAsync).not.toHaveBeenCalled();
    expect(retryMutateAsync).not.toHaveBeenCalled();
  });

  it("opens finalized results from an old question-progress URL without restarting recognition", async () => {
    snapshot = { ...failedTask, status: "finalized", error: "" };
    render(<MemoryRouter initialEntries={["/tasks/question-task/problems/progress"]}><Routes>
      <Route path="/tasks/:taskId/problems/progress" element={<ProblemRecognitionProgressPage />} />
      <Route path="/tasks/:taskId/results" element={<div>Saved final results</div>} />
    </Routes></MemoryRouter>);
    expect(await screen.findByText("Saved final results")).toBeVisible();
    expect(screen.queryByText("problemProgressReading")).not.toBeInTheDocument();
    expect(manualMutateAsync).not.toHaveBeenCalled();
    expect(retryMutateAsync).not.toHaveBeenCalled();
  });

  it.each([null, "q2"])("offers manual continuation for paused recognition (first question %s)", async firstQuestion => {
    snapshot = { ...failedTask, status: "problems_paused", error: "operation_cancelled" };
    manualMutateAsync.mockResolvedValue({ status: "ready_for_review", first_question_id: firstQuestion, workflow_revision: 9 });
    render(<MemoryRouter initialEntries={["/tasks/question-task/problems/progress"]}><Routes>
      <Route path="/tasks/:taskId/problems/progress" element={<ProblemRecognitionProgressPage />} />
      <Route path="/tasks/:taskId/questions" element={<div>Source review queue</div>} />
      <Route path="/tasks/:taskId/questions/q2/content" element={<div>Question review</div>} />
    </Routes></MemoryRouter>);
    fireEvent.click(screen.getByRole("button", { name: "人工继续处理" }));
    expect(await screen.findByText("Source review queue")).toBeInTheDocument();
    expect(retryMutateAsync).not.toHaveBeenCalled();
  });

  it.each(["error", "problems_paused"])("shows an immediate handoff view during a slow %s request, then permits retry after failure", async status => {
    snapshot = { ...failedTask, status };
    let reject!: (error: unknown) => void;
    manualMutateAsync.mockImplementationOnce(() => new Promise((_resolve, fail) => { reject = fail; }));
    render(<MemoryRouter initialEntries={["/tasks/question-task/problems/progress"]}><Routes>
      <Route path="/tasks/:taskId/problems/progress" element={<ProblemRecognitionProgressPage />} />
      <Route path="/tasks/:taskId/questions" element={<div>Persisted question matrix</div>} />
    </Routes></MemoryRouter>);
    fireEvent.click(screen.getByRole("button", { name: "人工继续处理" }));
    expect(screen.queryByText("正在打开人工复核")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "正在打开…" })).toBeDisabled();
    if (status === "problems_paused") expect(screen.getByRole("button", { name: "正在打开…" })).toHaveAttribute("aria-busy", "true");
    expect(screen.queryByText("Persisted question matrix")).not.toBeInTheDocument();
    expect(manualMutateAsync).toHaveBeenCalledTimes(1);
    reject(new APIError(422, "question_preparation_artifact_invalid", { detail: { code: "question_preparation_artifact_invalid" } }));
    expect(await screen.findByRole("heading", { name: "题目结果保存或恢复未完成" })).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "人工继续处理" }));
    expect(await screen.findByText("Persisted question matrix")).toBeVisible();
    expect(manualMutateAsync).toHaveBeenCalledTimes(2);
    expect(retryMutateAsync).not.toHaveBeenCalled();
  });

  it("keeps retry idle during background status polls and only retries on click", async () => {
    expect(manualMutateAsync).not.toHaveBeenCalled();
    const page = <MemoryRouter initialEntries={["/tasks/question-task/problems/progress"]}><Routes>
      <Route path="/tasks/:taskId/problems/progress" element={<ProblemRecognitionProgressPage />} />
    </Routes></MemoryRouter>;
    const { rerender } = render(page);
    isPolling = true;
    rerender(<MemoryRouter initialEntries={["/tasks/question-task/problems/progress"]}><Routes>
      <Route path="/tasks/:taskId/problems/progress" element={<ProblemRecognitionProgressPage />} />
    </Routes></MemoryRouter>);
    const retry = screen.getByRole("button", { name: "重试失败项" });
    expect(retry).toBeEnabled();
    expect(retry.querySelector(".animate-spin")).toBeNull();
    expect(screen.getByRole("button", { name: "problemProgressRefresh" }).querySelector(".animate-spin")).toBeNull();
    expect(retryMutateAsync).not.toHaveBeenCalled();
    fireEvent.click(retry);
    await waitFor(() => expect(retryMutateAsync).toHaveBeenCalledTimes(1));
  });

  it.each(["started", "already_running"])("rejects a retired %s handoff instead of entering an implicit AI loop", async responseStatus => {
    manualMutateAsync.mockResolvedValue({ status: responseStatus });
    const view = () => <MemoryRouter initialEntries={["/tasks/question-task/problems/progress"]}><Routes>
      <Route path="/tasks/:taskId/problems/progress" element={<ProblemRecognitionProgressPage />} />
      <Route path="/tasks/:taskId/questions" element={<div>Persisted question matrix</div>} />
    </Routes></MemoryRouter>;
    render(view());
    fireEvent.click(screen.getByRole("button", { name: "人工继续处理" }));
    expect(await screen.findByRole("heading", { name: "此旧整理任务已停用" })).toBeVisible();
    expect(screen.queryByText("Persisted question matrix")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "重试失败项" })).not.toBeInTheDocument();
    expect(retryMutateAsync).not.toHaveBeenCalled();
  });

  it("keeps direct visits to retired jobs out of both retry and retired manual recovery", async () => {
    snapshot.error = "saved_text_recovery_retired";
    render(<MemoryRouter initialEntries={["/tasks/question-task/problems/progress"]}><Routes>
      <Route path="/tasks/:taskId/problems/progress" element={<ProblemRecognitionProgressPage />} />
      <Route path="/tasks/:taskId/questions" element={<div>Persisted question matrix</div>} />
    </Routes></MemoryRouter>);
    expect(screen.getByRole("heading", { name: "此旧整理任务已停用" })).toBeVisible();
    expect(screen.getByRole("combobox", { name: "配置名称" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: "重试失败项" })).not.toBeInTheDocument();
    expect(manualMutateAsync).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "人工继续处理" })).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "新建任务" })).toHaveAttribute("href", "/tasks/new");
    expect(retryMutateAsync).not.toHaveBeenCalled();
  });

  it("offers explicit manual completion beside retry and opens the question review queue", async () => {
    failedQuestions = ["q2"];
    render(<MemoryRouter initialEntries={["/tasks/question-task/problems/progress"]}><Routes>
      <Route path="/tasks/:taskId/problems/progress" element={<ProblemRecognitionProgressPage />} />
      <Route path="/tasks/:taskId/questions" element={<div>Question review queue</div>} />
    </Routes></MemoryRouter>);
    expect(screen.getByRole("button", { name: "重试失败项" })).toBeEnabled();
    expect(manualMutateAsync).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "人工继续处理" }));
    expect(await screen.findByText("Question review queue")).toBeInTheDocument();
    expect(manualMutateAsync).toHaveBeenCalledWith({ taskId: "question-task", jobId: "failed-question-job", expectedWorkflowRevision: 8 });
    expect(retryMutateAsync).not.toHaveBeenCalled();
  });

  it.each([false, true])("retries preserved sources with a frozen provider (stale detail: %s)", async (staleDetail) => {
    if (staleDetail) {
      task = { ...task, status: "extracting_problems", workflow_revision: 7, last_failed_job_id: "" };
    }
    render(
      <MemoryRouter initialEntries={["/tasks/question-task/problems/progress"]}>
        <Routes>
          <Route
            path="/tasks/:taskId/problems/progress"
            element={<ProblemRecognitionProgressPage />}
          />
        </Routes>
      </MemoryRouter>,
    );

    const select = screen.getByRole("combobox", { name: "配置名称" });
    expect(select).toHaveValue("provider-old");
    expect(select).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "重试失败项" }));

    await waitFor(() => expect(retryMutateAsync).toHaveBeenCalledWith({
      taskId: "question-task",
      jobId: "failed-question-job",
      recognitionProviderId: "provider-old",
      expectedWorkflowRevision: 8,
    }));
  });

  it("restarts uncertain work once on the teacher retry action", async () => {
    snapshot.error = "provider_submit_uncertain";
    render(<MemoryRouter initialEntries={["/tasks/question-task/problems/progress"]}><Routes>
      <Route path="/tasks/:taskId/problems/progress" element={<ProblemRecognitionProgressPage />} />
    </Routes></MemoryRouter>);
    const restart = screen.getByRole("button", { name: "重试失败项" });
    expect(restart).toBeEnabled();
    expect(retryMutateAsync).not.toHaveBeenCalled();
    expect(screen.queryByRole("checkbox")).toBeNull();
    fireEvent.click(restart);
    await waitFor(() => expect(retryMutateAsync).toHaveBeenCalledWith(expect.objectContaining({
      jobId: "failed-question-job", acknowledgePossibleDuplicateCall: true,
    })));
  });
  it.each(["provider_auth_failed", "provider_request_rejected", "provider_rate_limited", "provider_timeout", "provider_upstream_unavailable", "source_empty", "unknown_failure"])("always exposes retry and edit settings for %s", async (code) => {
    snapshot.error = code;
    retryMutateAsync.mockImplementation(() => new Promise(() => {}));
    render(<MemoryRouter initialEntries={["/tasks/question-task/problems/progress"]}><Routes><Route path="/tasks/:taskId/problems/progress" element={<ProblemRecognitionProgressPage />} /></Routes></MemoryRouter>);
    expect(screen.getByRole("link", { name: "返回修改配置" })).toHaveAttribute("href", "/tasks/question-task/upload/problems");
    const retry = screen.getByRole("button", { name: "重试失败项" });
    fireEvent.change(screen.getByRole("combobox", { name: "配置名称" }), { target: { value: "provider-new" } });
    await waitFor(() => expect(retry).toBeEnabled());
    expect(retryMutateAsync).not.toHaveBeenCalled();
    fireEvent.click(retry); fireEvent.click(retry);
    await waitFor(() => expect(retryMutateAsync).toHaveBeenCalledTimes(1));
    expect(retryMutateAsync.mock.calls[0][0].recognitionProviderId).toBe("provider-new");
  });

});
