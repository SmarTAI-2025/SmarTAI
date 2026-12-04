import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactElement } from "react";
import { fireEvent, render as rtlRender, screen, waitFor, within } from "@testing-library/react";
import { createMemoryRouter, RouterProvider } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { GradingSetupPage } from "./GradingSetupPage";
import { DraftActions, DraftLeaveProvider } from "@/hooks/useDraftLeave";
import { PageDraftSession } from "@/hooks/useDraftProtection";
import { clearPageDrafts } from "@/lib/pageDraftStore";

vi.mock("@/api/hooks/byok", async original => ({
  ...await original<typeof import("@/api/hooks/byok")>(),
  useByokConnections: () => ({ data: [] }),
}));
vi.mock("@/api/hooks/tasks", () => ({ useTask: () => ({ data: undefined }) }));

vi.mock("@/api/hooks", () => ({
  useCourseMaterials: vi.fn(),
  useDeleteKBDoc: vi.fn(),
  useGradingSetup: vi.fn(),
  useKBDocs: vi.fn(),
  useSaveGradingSetup: vi.fn(),
  useUploadKBDoc: vi.fn(),
}));

vi.mock("@/components/new-task/NewTaskStepper", () => ({
  NewTaskStepper: () => <div>Workflow steps</div>,
}));

vi.mock("@/i18n/I18nProvider", () => ({
  useI18n: () => ({
    locale: "en-US",
    t: (key: string) => key,
  }),
}));

const {
  useCourseMaterials,
  useDeleteKBDoc,
  useGradingSetup,
  useKBDocs,
  useSaveGradingSetup,
  useUploadKBDoc,
} = await import("@/api/hooks");

const saveSetupMutate = vi.fn();

describe("GradingSetupPage regrade mode", () => {
  it.each([0.3, 0.8])("normalizes historical threshold %s to the fixed policy without a confidence slider", async threshold => {
    await clearPageDrafts();
    const current = (useGradingSetup as unknown as () => any)();
    current.data.grading_setup.low_confidence_threshold = threshold;
    const router = createMemoryRouter([
      { path: "/tasks/:taskId/grading-setup", element: <GradingSetupPage /> },
      { path: "/tasks/:taskId/grading/preflight", element: <div>New summary</div> },
    ], { initialEntries: ["/tasks/task-1/grading-setup"] });
    render(<RouterProvider router={router} />);
    fireEvent.click(await screen.findByRole("button", { name: "Show advanced settings" }));
    expect(screen.queryByRole("slider")).toBeNull();
    expect(screen.getByText(/Any valid expert confidence below 0.60/)).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: /Save & Review/ }));
    await waitFor(() => expect(saveSetupMutate).toHaveBeenCalledWith(expect.objectContaining({
      gradingSetup: expect.objectContaining({ low_confidence_threshold: 0.6 }),
    })));
  });

  it.each(["error", "graded", "finalized"])("saves %s settings into a new summary even with a historical return address", async (status) => {
    await clearPageDrafts();
    const current = (useGradingSetup as unknown as () => any)();
    current.data.task_status = status;
    current.data.readiness = { ready: true, blocking_issues: [], warnings: [] };
    const router = createMemoryRouter([
      { path: "/tasks/:taskId/grading-setup", element: <GradingSetupPage /> },
      { path: "/tasks/:taskId/grading/preflight", element: <div>New summary</div> },
      { path: "/tasks/:taskId/grading/progress", element: <div>Old stopped run</div> },
    ], { initialEntries: ["/tasks/task-1/grading-setup?returnTo=%2Ftasks%2Ftask-1%2Fgrading%2Fprogress"] });
    render(<RouterProvider router={router} />);
    fireEvent.click(await screen.findByRole("button", { name: /Save & Review/ }));
    expect(await screen.findByText("New summary")).toBeVisible();
    expect(saveSetupMutate).toHaveBeenCalledTimes(1);
    expect(router.state.errors).toBeNull();
  });
  beforeEach(() => {
    vi.clearAllMocks();
    (useGradingSetup as unknown as ReturnType<typeof vi.fn>).mockReturnValue({
      data: {
        task_id: "task-1",
        task_status: "graded",
        workflow_revision: 7,
        configured: true,
        grading_setup: {
          schema_version: 1,
          selected_provider_ids: ["provider-1"],
          primary_provider_id: "provider-1",
          aggregation_method: "single",
          multi_sample_n: 1,
          knowledge_scope: "none",
          feedback_tone: "neutral",
          feedback_length: "medium",
          feedback_language: "en",
          suggest_corrections: true,
          low_confidence_threshold: 0.6,

        },
        suggested_setup: null,
        grading_setup_fingerprint: "setup-1",
        grading_setup_updated_at: 1,
        available_experts: [{
          provider_id: "provider-1",
          provider_type: "gemini",
          model: "gemini-3.1-flash-lite-preview",
          display_name: "Calculus grader",
          enabled: true,
          scope: "owner",
          is_shared: false,
          editable: true,
          max_concurrent: 1,
          rpm: 10,
        }],
        knowledge: {
          scope_options: ["none", "all_task_docs"],
          task_doc_count: 0,
          task_docs: [],
        },
        readiness: {
          ready: false,
          blocking_issues: ["invalid_state"],
          warnings: [],
        },
      },
      isLoading: false,
      isError: false,
      refetch: vi.fn(),
    });
    (useSaveGradingSetup as unknown as ReturnType<typeof vi.fn>).mockReturnValue({
      isPending: false,
      mutateAsync: saveSetupMutate,
    });
    saveSetupMutate.mockImplementation(async ({ gradingSetup }) => ({
      ...(useGradingSetup as unknown as () => any)().data,
      grading_setup: gradingSetup,
    }));
    (useKBDocs as unknown as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { docs: [] },
      isLoading: false,
      isSuccess: true,
    });
    (useCourseMaterials as unknown as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { items: [] },
      isLoading: false,
    });
    (useUploadKBDoc as unknown as ReturnType<typeof vi.fn>).mockReturnValue({
      isPending: false,
      mutateAsync: vi.fn(),
    });
    (useDeleteKBDoc as unknown as ReturnType<typeof vi.fn>).mockReturnValue({
      isPending: false,
      mutateAsync: vi.fn(),
    });
  });

  it("lets knowledge-only revisions be drafted while protecting actual grading-setting changes", async () => {
    await clearPageDrafts();
    const current = (useGradingSetup as unknown as () => any)();
    const router = createMemoryRouter([{ path: "/tasks/:taskId/grading-setup", element:
      <PageDraftSession ownerId="revision-test"><DraftLeaveProvider><GradingSetupPage /><DraftActions /></DraftLeaveProvider></PageDraftSession>,
    }], { initialEntries: ["/tasks/task-1/grading-setup"] });
    render(<RouterProvider router={router} />);
    fireEvent.click(await screen.findByRole("button", { name: /展开高级设置|Show advanced settings/ }));
    const notes = await screen.findByRole("combobox", { name: /评语语气|Feedback tone/ });
    await waitFor(() => expect(screen.getByRole("button", { name: "暂存" })).toBeEnabled());
    fireEvent.change(notes, { target: { value: "encouraging" } });
    current.data = { ...current.data, workflow_revision: 8, knowledge: { ...current.data.knowledge, task_doc_count: 1 } };
    fireEvent.change(notes, { target: { value: "strict" } });
    expect(screen.queryByText(/任务内容已更新/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "暂存" }));
    await screen.findByText(/已暂存 ·/);
    expect(notes).toHaveValue("strict"); expect(saveSetupMutate).not.toHaveBeenCalled();
    current.data = { ...current.data, workflow_revision: 9, grading_setup_fingerprint: "setup-2", grading_setup: { ...current.data.grading_setup, feedback_tone: "strict" } };
    fireEvent.change(notes, { target: { value: "encouraging" } });
    await screen.findByText(/任务内容已更新/);
    expect(notes).toHaveValue("encouraging");
  });

  it("defaults to confidence weights and saves custom ratios for the selected models", async () => {
    await clearPageDrafts();
    const current = (useGradingSetup as unknown as () => any)();
    current.data.task_status = "submissions_ready";
    current.data.grading_setup = { ...current.data.grading_setup, selected_provider_ids: ["provider-1", "provider-2"], aggregation_method: "weighted_average" };
    current.data.available_experts.push({ ...current.data.available_experts[0], provider_id: "provider-2", display_name: "Second grader" });
    const router = createMemoryRouter([
      { path: "/tasks/:taskId/grading-setup", element: <GradingSetupPage /> },
      { path: "/tasks/:taskId/grading/preflight", element: <div>Saved weight summary</div> },
    ], { initialEntries: ["/tasks/task-1/grading-setup"] });
    render(<RouterProvider router={router} />);
    expect(await screen.findByText("Default: confidence weights")).toBeVisible();
    expect(screen.getByRole("checkbox", { name: "Custom model weights" })).not.toBeChecked();
    fireEvent.click(screen.getByRole("checkbox", { name: "Custom model weights" }));
    fireEvent.change(screen.getByRole("spinbutton", { name: "Calculus grader Weight" }), { target: { value: "1" } });
    fireEvent.change(screen.getByRole("spinbutton", { name: "Second grader Weight" }), { target: { value: "3" } });
    fireEvent.click(screen.getByRole("button", { name: "Save & Review Grading" }));
    await waitFor(() => expect(saveSetupMutate).toHaveBeenCalledWith(expect.objectContaining({ gradingSetup: expect.objectContaining({ expert_weights: { "provider-1": 1, "provider-2": 3 } }) })));
    expect(await screen.findByText("Saved weight summary")).toBeVisible();
  });

  it("keeps completed-task settings editable and offers the regrade summary action", async () => {
    const router = createMemoryRouter([
      {
        path: "/tasks/:taskId/grading-setup",
        element: <GradingSetupPage />,
      },
    ], {
      initialEntries: ["/tasks/task-1/grading-setup"],
    });

    render(<RouterProvider router={router} />);

    expect(await screen.findByText(/You are preparing a regrade/)).toBeInTheDocument();
    expect(screen.queryByRole("slider")).toBeNull();
    expect(screen.getByRole("button", { name: "Save & Review Regrade" })).toBeEnabled();
    expect(screen.queryByText(/not ready for grading setup/i)).not.toBeInTheDocument();
  });

  it("opens a legacy primary first and transfers only its weight when replacing it", async () => {
    const data = vi.mocked(useGradingSetup)().data!;
    const original = data.available_experts[0];
    data.available_experts.push(...["second", "replacement"].map(id => ({ ...original, provider_id: id, display_name: `Grader ${id}` })));
    Object.assign(data.grading_setup!, {
      selected_provider_ids: ["provider-1", "second"], primary_provider_id: "second",
      aggregation_method: "judge_agent", expert_weights: { "provider-1": 1, second: 3 },
    });
    renderModelEditor();
    const primary = within(await screen.findByRole("group", { name: "Primary model" }));
    const extra = within(screen.getByRole("group", { name: "Expert model 1" }));
    expect(primary.getByLabelText("Preset name")).toHaveValue("second");
    expect(extra.getByLabelText("Preset name")).toHaveValue("provider-1");
    expect(primary.queryByRole("option", { name: "Calculus grader" })).toBeNull();
    fireEvent.change(primary.getByLabelText("Preset name"), { target: { value: "replacement" } });
    await waitFor(() => expect(screen.getByLabelText("Grader replacement Weight")).toHaveValue(3));
    fireEvent.click(screen.getByRole("button", { name: "Save & Review Regrade" }));
    await waitFor(() => expect(saveSetupMutate).toHaveBeenCalledWith(expect.objectContaining({
      gradingSetup: expect.objectContaining({
        primary_provider_id: "replacement", selected_provider_ids: ["replacement", "provider-1"],
        aggregation_method: "judge_agent", expert_weights: { "provider-1": 1, replacement: 3 },
      }),
    })));
  });

  it("accepts an explicit first choice without a default and keeps a shared selection single", async () => {
    const data = vi.mocked(useGradingSetup)().data!;
    data.grading_setup = data.suggested_setup = null;
    data.configured = false;
    data.default_feedback_language = "zh";
    data.available_experts.push({ ...data.available_experts[0], provider_id: "shared", is_shared: true, display_name: "Shared grader" });
    renderModelEditor();
    const primary = within(await screen.findByRole("group", { name: "Primary model" }));
    expect(primary.getByLabelText("Preset name")).toHaveValue("");
    expect(screen.getByRole("button", { name: "Add expert model" })).toBeDisabled();
    fireEvent.change(primary.getByLabelText("Preset name"), { target: { value: "shared" } });
    await screen.findByText("A shared-pool model must be used alone with one sample.");
    expect(screen.queryByRole("button", { name: "Add expert model" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Save & Review Regrade" }));
    await waitFor(() => expect(saveSetupMutate).toHaveBeenCalledWith(expect.objectContaining({
      gradingSetup: expect.objectContaining({ selected_provider_ids: ["shared"], primary_provider_id: "shared", aggregation_method: "single", multi_sample_n: 1, feedback_language: "zh" }),
    })));
  });

  it("respects the eight-provider limit and keeps the remaining rows when a missing expert is removed", async () => {
    const data = vi.mocked(useGradingSetup)().data!;
    const ids = ["provider-1", "missing", ...Array.from({ length: 6 }, (_, i) => `saved-${i}`)];
    data.available_experts.push(...[...ids.slice(2), "spare"].map(id => ({
      ...data.available_experts[0], provider_id: id, display_name: id,
    })));
    Object.assign(data.grading_setup!, { selected_provider_ids: ids, aggregation_method: "weighted_average" });
    renderModelEditor();
    const extra = within(await screen.findByRole("group", { name: "Expert model 1" }));
    expect(extra.getByText("Saved model unavailable")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Add expert model" })).toBeNull();
    fireEvent.click(extra.getByRole("button", { name: "Remove expert model" }));
    expect(extra.getByLabelText("Preset name")).toHaveValue("saved-0");
    fireEvent.click(screen.getByRole("button", { name: "Add expert model" }));
    const last = within(screen.getByRole("group", { name: "Expert model 7" }));
    fireEvent.change(last.getByLabelText("Preset name"), { target: { value: "spare" } });
    await waitFor(() => expect(screen.getByRole("button", { name: "Save & Review Regrade" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Save & Review Regrade" }));
    await waitFor(() => expect(saveSetupMutate).toHaveBeenCalledWith(expect.objectContaining({
      gradingSetup: expect.objectContaining({ selected_provider_ids: [ids[0], ...ids.slice(2), "spare"], primary_provider_id: ids[0] }),
    })));
  });

  it("keeps a selected OCR record visible while warning the teacher to change it", async () => {
    const current = (useGradingSetup as unknown as () => any)();
    (useGradingSetup as unknown as ReturnType<typeof vi.fn>).mockReturnValue({
      ...current,
      data: {
        ...current.data,
        grading_setup: {
          ...current.data.grading_setup,
          selected_provider_ids: ["ocr:baidu_unlimited_ocr:record-1"],
          primary_provider_id: "ocr:baidu_unlimited_ocr:record-1",
        },
        available_experts: [{
          provider_id: "ocr:baidu_unlimited_ocr:record-1",
          provider_type: "baidu_unlimited_ocr",
          provider_kind: "ocr",
          credential_id: "record-1",
          model: "unlimited-ocr-parser",
          display_name: "Baidu Document Parsing (Unlimited-OCR)",
          enabled: true,
          scope: "owner",
          is_shared: false,
          editable: false,
          max_concurrent: 1,
          rpm: 0,
        }],
      },
    });
    const router = createMemoryRouter([
      {
        path: "/tasks/:taskId/grading-setup",
        element: <GradingSetupPage />,
      },
    ], {
      initialEntries: ["/tasks/task-1/grading-setup"],
    });

    render(<RouterProvider router={router} />);

    expect((await screen.findAllByText(
      "This OCR service does not support grading. Choose a grading model.",
    ))[0]).toBeInTheDocument();
    expect(screen.getByText("Baidu Document Parsing (Unlimited-OCR)")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save & Review Regrade" })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Save & Review Regrade" }));
    expect(saveSetupMutate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Fix settings" }));
    await waitFor(() => expect(document.getElementById("grading-model-selection")).toHaveFocus());
    expect(screen.getByRole("link", { name: "Open Models & BYOK" })).toHaveAttribute("href", "/settings/byok?returnTo=%2Ftasks%2Ftask-1%2Fgrading-setup");
  });

  it("saves settings independently while a source blocker still prevents grading start", async () => {
    const current = (useGradingSetup as unknown as () => any)();
    (useGradingSetup as unknown as ReturnType<typeof vi.fn>).mockReturnValue({
      ...current,
      data: {
        ...current.data,
        task_status: "error",
        readiness: {
          ready: false,
          blocking_issues: ["submission_sources_failed"],
          warnings: [],
        },
      },
    });
    const router = createMemoryRouter([
      {
        path: "/tasks/:taskId/grading-setup",
        element: <GradingSetupPage />,
      },
      {
        path: "/tasks/:taskId/grading/preflight",
        element: <div>Grading preflight</div>,
      },
    ], {
      initialEntries: ["/tasks/task-1/grading-setup"],
    });

    render(<RouterProvider router={router} />);

    const saveButton = await screen.findByRole("button", { name: "Save & Review Grading" });
    expect(saveButton).toBeEnabled();
    expect(screen.getByText(/Finish preparing the questions and submissions/)).toBeInTheDocument();

    fireEvent.click(saveButton);

    await waitFor(() => expect(saveSetupMutate).toHaveBeenCalledWith({
      taskId: "task-1",
      expectedWorkflowRevision: 7,
      gradingSetup: current.data.grading_setup,
    }));
    expect(await screen.findByText("Grading preflight")).toBeInTheDocument();
  });

  it.each([
    ["workflow_busy", "The task is busy with another operation. Save after it finishes."],
    ["grading_setup_locked", "Grading has started, so this setup is locked."],
  ])("does not save or advance setup while blocked by %s", async (blockingIssue, message) => {
    const current = (useGradingSetup as unknown as () => any)();
    (useGradingSetup as unknown as ReturnType<typeof vi.fn>).mockReturnValue({
      ...current,
      data: {
        ...current.data,
        task_status: "error",
        readiness: {
          ready: false,
          blocking_issues: [blockingIssue],
          warnings: [],
        },
      },
    });
    const router = createMemoryRouter([
      {
        path: "/tasks/:taskId/grading-setup",
        element: <GradingSetupPage />,
      },
    ], {
      initialEntries: ["/tasks/task-1/grading-setup"],
    });

    render(<RouterProvider router={router} />);

    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(screen.queryByRole("slider")).toBeNull();
    const saveButton = screen.getByRole("button", { name: "Save & Review Grading" });
    expect(saveButton).toBeEnabled();
    fireEvent.click(saveButton);
    expect(saveSetupMutate).not.toHaveBeenCalled();
    expect(screen.getByRole("alertdialog")).toHaveTextContent(message);
    expect(screen.getByRole("button", { name: "View current progress" })).toBeInTheDocument();
  });

  it("guides an empty model selection back to the editable model choices", async () => {
    const current = (useGradingSetup as unknown as () => any)();
    current.data.grading_setup.selected_provider_ids = [];
    current.data.grading_setup.primary_provider_id = "";
    const router = createMemoryRouter([{ path: "/tasks/:taskId/grading-setup", element: <GradingSetupPage /> }], {
      initialEntries: ["/tasks/task-1/grading-setup"],
    });
    render(<RouterProvider router={router} />);
    const saveButton = await screen.findByRole("button", { name: "Save & Review Regrade" });
    expect(saveButton).toBeEnabled();
    fireEvent.click(saveButton);
    expect(screen.getByRole("alertdialog")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Fix settings" }));
    await waitFor(() => expect(document.getElementById("grading-model-selection")).toHaveFocus());
    expect(saveSetupMutate).not.toHaveBeenCalled();
  });
});
import "fake-indexeddb/auto";

function renderModelEditor() {
  const router = createMemoryRouter([
    { path: "/tasks/:taskId/grading-setup", element: <GradingSetupPage /> },
    { path: "/tasks/:taskId/grading/preflight", element: <div>Grading summary</div> },
  ], { initialEntries: ["/tasks/task-1/grading-setup"] });
  render(<RouterProvider router={router} />);
}

function render(ui: ReactElement) { return rtlRender(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>{ui}</QueryClientProvider>); }
