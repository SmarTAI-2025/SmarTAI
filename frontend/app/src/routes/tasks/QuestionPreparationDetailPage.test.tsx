import "fake-indexeddb/auto";
import { APIError } from "@/api/client";
import { clearPageDrafts, listPageDrafts } from "@/lib/pageDraftStore";
import { PageDraftSession } from "@/hooks/useDraftProtection";
import { DraftActions, DraftLeaveProvider } from "@/hooks/useDraftLeave";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createMemoryRouter, RouterProvider } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { SourceFileDescriptor } from "@/types/sourcePreview";
import type { PreparationIssue } from "@/types";
import type { ProblemInfo } from "@/types/task";
import { QuestionPreparationDetailPage } from "./QuestionPreparationDetailPage";

// These integration cases hydrate 24 real IndexedDB-backed editors and perform
// multi-step saves. Allow a bounded budget on busy workers without extending
// waitFor assertion deadlines or changing any production timeout.
vi.setConfig({ testTimeout: 20_000 });

vi.mock("@/api/hooks/byok", () => ({
  useByokConnections: () => ({ data: [] }),
  useBindByokModel: () => ({ mutateAsync: vi.fn() }),
  useRefreshByokConnection: () => ({ mutate: vi.fn() }),
}));
vi.mock("@/api/hooks/experts", () => ({ useStageProviders: () => ({
  data: [{ provider_id: "retry-model", provider_type: "openai", model: "Retry model", enabled: true, max_concurrent: 1, rpm: 10 }],
  isPending: false, isError: false,
}) }));

const testState = vi.hoisted(() => ({ locale: "zh-CN" }));
const mutateAsync = vi.hoisted(() => vi.fn());
const submitStem = vi.hoisted(() => vi.fn());
const changeModel = vi.hoisted(() => vi.fn());
const taskRefetch = vi.hoisted(() => vi.fn());
const sourcePreviewApi = vi.hoisted(() => ({
  getTaskSourceFiles: vi.fn(),
  loadSourcePreviewFile: vi.fn(),
}));
const problemSource: SourceFileDescriptor = {
  source_id: "source-problem-1",
  file_id: "file-problem-1",
  display_name: "geometry-problems.pdf",
  mime_type: "application/pdf",
  size_bytes: 42,
  status: "available",
  preview_kind: "pdf",
  unavailable_reason: null,
};
const taskData = vi.hoisted(() => ({
  task_id: "task-1",
  name: "Geometry",
  status: "problems_ready",
  linked_questions_locked: false,
  workflow_revision: 7,
  problem_file_name: "geometry-problems.pdf",
  problem_data: {
    Q1: {
      q_id: "Q1",
      number: "1",
      type: "reasoning",
      stem: "Proof question one. (a) Establish the base case. (b) Complete the proof.",
      max_score: 10,
      max_score_source: "default_10",
      max_score_review_status: "confirmed",
      criterion: "Rubric one",
      question_structure: {
        contract_version: 1,
        scoring_unit: "major_question",
        major_number: "1",
        major_order: 0,
        shared_stem: "Proof question one.",
        subparts: [
          { subpart_id: "sp1", label: "(a)", order: 0, stem: "Establish the base case.", source_span_ids: [] },
          { subpart_id: "sp2", label: "(b)", order: 1, stem: "Complete the proof.", source_span_ids: [] },
        ],
        structure_source: "deterministic",
        review_status: "confirmed",
      },
      rubric_point_summary: {
        contract_version: 1,
        has_explicit_subpart_points: false,
        items: [],
        total_points: null,
        major_max_score: "10",
        is_valid: true,
        issue_code: null,
      },
      reference_answer: "Answer one",
      preparation_issues: [] as PreparationIssue[],
    },
    Q2: {
      q_id: "Q2",
      number: "2",
      type: "reasoning",
      stem: "Proof question two",
      max_score: 10,
      criterion: "Rubric two",
      reference_answer: "Answer two",
      preparation_issues: [] as PreparationIssue[],
    },
    Q3: {
      q_id: "Q3",
      number: "3",
      type: "编程题",
      stem: "请使用 Python 编写 Fibonacci 函数，并返回第 n 项。",
      max_score: 10,
      criterion: "正确处理边界条件并返回结果。",
      reference_answer: "使用迭代方式保存相邻两项。",
      solution_code: "def fibonacci(n):\n    if n <= 0: return 0\n    if n == 1: return 1\n    a, b = 0, 1\n    for _ in range(2, n + 1):\n        a, b = b, a + b\n    return b",
      test_cases: [{
        input: "0",
        expected_output: "0",
        description: "边界条件",
        visibility: "example",
        source: "teacher",
        sandbox_feasible: true,
      }],
      preparation_issues: [],
    },
    Q4: {
      q_id: "Q4",
      number: "4",
      type: "Programming",
      stem: "Implement binary search in Java and return the target index.",
      max_score: 10,
      criterion: "Use binary search and return -1 when the target is absent.",
      reference_answer: "Maintain inclusive low and high bounds.",
      solution_code: "public static int binarySearch(int[] values, int target) {\n    int low = 0, high = values.length - 1;\n    while (low <= high) {\n        int middle = low + (high - low) / 2;\n        if (values[middle] == target) return middle;\n        if (values[middle] < target) low = middle + 1;\n        else high = middle - 1;\n    }\n    return -1;\n}",
      test_cases: [{
        input: "[1, 3, 5], 3",
        expected_output: "1",
        description: "Target is present",
        visibility: "example",
        source: "teacher",
        sandbox_feasible: false,
      }],
      preparation_issues: [],
    },
  },
}));

vi.mock("@/api/hooks/tasks", () => ({
  useTask: () => ({
    isLoading: false,
    isError: false,
    data: taskData,
    refetch: taskRefetch,
  }),
  useUpdateProblem: () => ({ isPending: false, mutateAsync }),
  useUpdateQuestionProvider: () => ({ isPending: false, mutateAsync: changeModel }),
}));

vi.mock("@/hooks/useQuestionStemSaves", () => ({
  useQuestionStemSaves: () => ({ forField: () => undefined, busy: false, pending: [], submit: submitStem }),
}));

vi.mock("@/components/new-task/NewTaskStepper", () => ({
  NewTaskStepper: () => null,
}));

vi.mock("@/api/sourcePreview", () => ({
  getTaskSourceFiles: sourcePreviewApi.getTaskSourceFiles,
  isSourcePreviewCatalogMismatch: (error: unknown) => (
    typeof error === "object" && error !== null && "reason" in error
      && (error as { reason: unknown }).reason === "catalog_scope_mismatch"
  ),
  loadSourcePreviewFile: sourcePreviewApi.loadSourcePreviewFile,
  sourcePreviewErrorCode: () => "source_preview_load_failed",
}));

vi.mock("@/components/tasks/PdfDocumentPreview", () => ({
  PdfDocumentPreview: ({ url, title }: { url: string; title: string }) => (
    <object data={url} type="application/pdf" title={title} />
  ),
}));

vi.mock("@/i18n/I18nProvider", async () => {
  const { messages } = await vi.importActual<typeof import("@/i18n/messages")>("@/i18n/messages");
  return {
    useI18n: () => ({
      locale: testState.locale,
      t: (key: keyof typeof messages["zh-CN"]) => messages[testState.locale as "zh-CN" | "en-US"][key],
    }),
  };
});

async function renderPage(initialEntry = "/tasks/task-1/questions/Q1/content") {
  const router = createMemoryRouter([
    {
      path: "/tasks/:taskId/questions/:questionId/:section",
      element: <PageDraftSession ownerId="question-draft-teacher"><DraftLeaveProvider><QuestionPreparationDetailPage /><DraftActions /></DraftLeaveProvider></PageDraftSession>,
    },
    {
      path: "/tasks/:taskId/questions",
      element: <div>Question overview destination</div>,
    },
    {
      path: "/tasks/:taskId/submissions/upload",
      element: <div>Submission upload destination</div>,
    },
  ], { initialEntries: [initialEntry] });

  render(<RouterProvider router={router} />);
  // Every editor reads its real draft transaction on mount. Flush those reads
  // together before interactions, instead of rerendering between user events.
  await act(async () => { await listPageDrafts("question-draft-teacher"); });
  return router;
}

it("keeps exactly one review-confirm button per question", async () => {
  await renderPage();
  const cards = document.querySelectorAll("article[data-question-id]");
  expect(cards).toHaveLength(Object.keys(taskData.problem_data).length);
  for (const card of cards) {
    expect(within(card as HTMLElement).getAllByRole("button", { name: /待确认/ })).toHaveLength(1);
  }
});

it.each([false, true])("accepts a saved Chinese type and later clean snapshots (external update: %s)", async (externalUpdate) => {
  const user = userEvent.setup();
  const acknowledged = { ...taskData.problem_data.Q1, type: "编程题" };
  mutateAsync.mockResolvedValue({ workflow_revision: 8, problem: acknowledged });
  const router = await renderPage();
  const card = within(document.querySelector('[data-question-id="Q1"]') as HTMLElement);
  await user.click(card.getByRole("button", { name: "题型 · 修改" }));
  await user.selectOptions(card.getByRole("combobox", { name: "题型" }), "programming");
  await user.click(card.getByRole("button", { name: "保存" }));
  await waitFor(() => expect(card.queryByRole("combobox", { name: "题型" })).toBeNull());
  expect(submitStem).toHaveBeenCalledExactlyOnceWith({
    qId: "Q1", expectedRevision: 7, field: "type", value: "programming", retryOf: undefined,
  });

  // A query-cache render may follow successful draft cleanup. The backend
  // stores/returns the canonical Chinese type, even for an English enum patch.
  taskData.workflow_revision = 8;
  taskData.problem_data = { ...taskData.problem_data, Q1: acknowledged };
  await act(async () => { await router.navigate("/tasks/task-1/questions/Q1/content#saved-type"); });
  expect(screen.queryByText(/任务内容已更新，请核对当前输入/)).toBeNull();
  expect(screen.queryByRole("button", { name: "保留当前输入" })).toBeNull();
  expect(screen.queryByRole("button", { name: "恢复保留的内容" })).toBeNull();
  if (externalUpdate) {
    taskData.workflow_revision = 9;
    taskData.problem_data = { ...taskData.problem_data, Q1: { ...acknowledged, type: "概念题" } };
    await act(async () => { await router.navigate("/tasks/task-1/questions/Q1/content#clean-external-type"); });
    expect(screen.queryByText(/任务内容已更新，请核对当前输入/)).toBeNull();
    expect(card.queryByRole("combobox", { name: "题型" })).toBeNull();
  }
  const currentType = externalUpdate ? "concept" : "programming";
  await user.click(card.getByRole("button", { name: "题型 · 修改" }));
  expect(card.getByRole("combobox", { name: "题型" })).toHaveValue(currentType);
  expect(card.queryByRole("button", { name: "保存" })).not.toBeInTheDocument();
  await user.selectOptions(card.getByRole("combobox", { name: "题型" }), "calculation");
  await user.click(card.getByRole("button", { name: "题型 · 取消修改" }));
  await user.click(await screen.findByRole("button", { name: "不暂存并离开" }));
  await user.click(card.getByRole("button", { name: "题型 · 修改" }));
  expect(card.getByRole("combobox", { name: "题型" })).toHaveValue(currentType);
  expect(card.queryByRole("button", { name: "保存" })).not.toBeInTheDocument();
  expect(await listPageDrafts("question-draft-teacher")).toEqual([]);
});

it("preserves an unsaved type selection when a genuinely different server type arrives", async () => {
  const user = userEvent.setup();
  const router = await renderPage();
  const card = within(document.querySelector('[data-question-id="Q1"]') as HTMLElement);
  await user.click(card.getByRole("button", { name: "题型 · 修改" }));
  await user.selectOptions(card.getByRole("combobox", { name: "题型" }), "programming");
  taskData.workflow_revision = 8;
  taskData.problem_data = { ...taskData.problem_data, Q1: { ...taskData.problem_data.Q1, type: "计算题" } };
  await act(async () => { await router.navigate("/tasks/task-1/questions/Q1/content#external-type"); });
  await screen.findByText(/任务内容已更新，请核对当前输入/);
  expect(card.getByRole("combobox", { name: "题型" })).toHaveValue("programming");
  await user.click(screen.getByRole("button", { name: "保留当前输入" }));
  expect(card.getByRole("combobox", { name: "题型" })).toHaveValue("programming");
  expect(mutateAsync).not.toHaveBeenCalled();
});

afterEach(async () => {
  // Unmount before draining real draft transactions so detached editors cannot
  // rerender, and their queued hydration work cannot spill into the next test.
  cleanup();
  await act(async () => { await listPageDrafts("question-draft-teacher"); });
});

beforeEach(() => {
  testState.locale = "zh-CN";
  HTMLElement.prototype.scrollIntoView = vi.fn();
  taskData.problem_data.Q1.type = "reasoning";
  taskData.problem_data.Q1.criterion = "Rubric one";
  taskData.problem_data.Q1.preparation_issues = [];
  mutateAsync.mockReset();
  submitStem.mockReset();
  changeModel.mockReset().mockResolvedValue({ question_recognition_provider_id: "retry-model", workflow_revision: 8 });
  taskData.workflow_revision = 7;
  taskData.status = "problems_ready";
  taskData.linked_questions_locked = false;
  taskData.problem_data.Q2.reference_answer = "Answer two";
  taskData.problem_data.Q2.type = "reasoning";
  taskData.problem_data.Q2.criterion = "Rubric two";
  taskData.problem_data.Q2.preparation_issues = [];
  taskRefetch.mockReset().mockResolvedValue({ data: taskData });
  sourcePreviewApi.getTaskSourceFiles.mockReset().mockResolvedValue({
    task_id: "task-1",
    workflow_revision: 7,
    problem_source: problemSource,
    submission_sources: {},
  });
  sourcePreviewApi.loadSourcePreviewFile.mockReset().mockResolvedValue(
    new Blob(["pdf"], { type: "application/pdf" }),
  );
  Object.defineProperty(URL, "createObjectURL", { configurable: true, value: vi.fn(() => "blob:problem-source") });
  Object.defineProperty(URL, "revokeObjectURL", { configurable: true, value: vi.fn() });
  Object.defineProperty(window, "scrollTo", { configurable: true, value: vi.fn() });
  vi.spyOn(window, "requestAnimationFrame").mockImplementation((callback) => {
    callback(0);
    return 1;
  });
  vi.spyOn(window, "cancelAnimationFrame").mockImplementation(() => undefined);
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function getRect(this: HTMLElement) {
    const top = this.id === "question-Q2" ? 600 : 0;
    return {
      x: 0,
      y: top,
      top,
      right: 100,
      bottom: top + 100,
      left: 0,
      width: 100,
      height: 100,
      toJSON: () => ({}),
    };
  });
});

it.each(["zh-CN", "en-US"])("shows an advisory score conflict only on its own question (%s)", async locale => {
  testState.locale = locale;
  taskData.problem_data.Q2.preparation_issues = [{ issue_id: "score", field: "max_score", status: "open",
    code: "max_score_conflict", severity: "warning", details: { stem_max_score: 7.5, teacher_max_score: 10 } }];
  await renderPage();
  const message = locale === "zh-CN" ? "题干标注 7.5 分，已按您设置的 10 分计分。请核对。"
    : "The question shows 7.5 points. Your setting of 10 points applies. Please check.";
  const note = screen.getByText(message);
  expect(note.closest("li")).toHaveClass("text-amber-700");
  expect(note.closest("[data-question-id]")).toHaveAttribute("data-question-id", "Q2");
});

it.each(["zh-CN", "en-US"])("shows both printed formulas on the affected question (%s)", async locale => {
  testState.locale = locale;
  const readings = [String.raw`\frac{x}{\log_t 2}`, String.raw`\frac{x}{\log_2 t}`];
  taskData.problem_data.Q2.preparation_issues = [{ issue_id: "formula", field: "stem", status: "open",
    code: "recognition_needs_review", severity: "warning", details: {
      reason: "conflicting_printed_formula", formula_items: [{ position: 6, readings }],
    } }];
  await renderPage();
  const card = document.querySelector('[data-question-id="Q2"]')!;
  const notes = card.querySelector("[data-review-issue-notes]")!;
  expect(notes).toHaveTextContent(locale === "zh-CN" ? "第 6 项" : "Item 6");
  expect([...notes.querySelectorAll("math annotation")].map(node => node.textContent)).toEqual(readings);
  expect(within(card as HTMLElement).getByRole("button", { name: locale === "zh-CN" ? "第 2 题 · 待确认" : "Question 2 · Confirm review" })).toBeEnabled();
});

it.each(["zh-CN", "en-US"])("explains an ambiguous source match and keeps confirmation available (%s)", async (locale) => {
  testState.locale = locale;
  taskData.problem_data.Q2.preparation_issues = [{ issue_id: "ambiguous", q_id: "Q2", field: "rubric",
    code: "ambiguous_question_match", severity: "warning", status: "open" }];
  await renderPage();
  const card = within(document.querySelector('[data-question-id="Q2"]') as HTMLElement);
  expect(card.getByText(locale === "zh-CN"
    ? "资料无法唯一匹配到本题，请对照原件核对内容。"
    : "The source cannot be uniquely matched to this question. Check the content against the original.")).toBeVisible();
  expect(card.queryByText("ambiguous_question_match")).not.toBeInTheDocument();
  expect(card.getByRole("button", { name: locale === "zh-CN" ? "第 2 题 · 待确认" : "Question 2 · Confirm review" })).toBeEnabled();
});

it("edits type beside number through the existing versioned field save, including Other", async () => {
  taskData.problem_data.Q1.type = "concept";
  mutateAsync.mockResolvedValue({ workflow_revision: 8 });
  const router = await renderPage();
  const card = within(document.querySelector('[data-question-id="Q1"]') as HTMLElement);
  expect(card.queryByText("short")).not.toBeInTheDocument();
  expect(card.getAllByText("概念题")).toHaveLength(2);
  await userEvent.click(card.getByRole("button", { name: "题型 · 修改" }));
  expect(card.getByRole("combobox", { name: "题型" })).toHaveValue("concept");
  await userEvent.selectOptions(card.getByRole("combobox", { name: "题型" }), "other");
  await userEvent.click(card.getByRole("button", { name: "保存" }));
  await waitFor(() => expect(submitStem).toHaveBeenCalledWith({ qId: "Q1", field: "type", value: "other", expectedRevision: 7, retryOf: undefined }));
  await waitFor(() => expect(card.queryByRole("combobox", { name: "题型" })).not.toBeInTheDocument());
  taskData.workflow_revision = 8;
  taskData.problem_data = { ...taskData.problem_data, Q1: { ...taskData.problem_data.Q1, type: "其他" } };
  await act(async () => { await router.navigate("/tasks/task-1/questions/Q1/content#saved-type"); });
  await userEvent.click(card.getByRole("button", { name: "题号 · 修改" }));
  await userEvent.clear(card.getByRole("textbox", { name: "题号" }));
  await userEvent.type(card.getByRole("textbox", { name: "题号" }), "1.1.5");
  await userEvent.click(card.getByRole("button", { name: "保存" }));
  await waitFor(() => expect(mutateAsync).toHaveBeenLastCalledWith({ taskId: "task-1", qId: "Q1", number: "1.1.5", expectedWorkflowRevision: 8 }));
  // The API call precedes asynchronous draft cleanup; wait for the completed UI.
  await waitFor(() => expect(card.queryByRole("textbox", { name: "题号" })).not.toBeInTheDocument());
});

describe("QuestionPreparationDetailPage navigation", () => {
  it.each([
    ["zh-CN", "teacher_rule_interpretation", "替代方法规则由 AI 补充，请按需修改原标准。"],
    ["en-US", "teacher_rule_interpretation", "AI added scoring rules for alternative correct methods. Review them and make any needed changes."],
    ["zh-CN", "supplemented_primary", "AI 细分了本题配分，请核对并确认。"],
    ["en-US", "supplemented_primary", "Review and confirm the points split by AI."],
  ])("shows the AI scoring advice once on the question detail page (%s, %s)", async (locale, reason, message) => {
    testState.locale = locale;
    taskData.problem_data.Q2.preparation_issues = [{
      issue_id: "alternative-scoring", q_id: "Q2", code: "math_rubric_advisory",
      field: "rubric", severity: "warning", status: "open",
      details: { reason, message },
    }];

    await renderPage("/tasks/task-1/questions/Q2/content");

    const card = within(document.querySelector<HTMLElement>('[data-question-id="Q2"]')!);
    expect(card.getByText(message)).toBeVisible();
    expect(card.queryByText(/请核对教师评分规则的解读|Check how the teacher’s scoring rule was interpreted/)).not.toBeInTheDocument();
    expect(mutateAsync).not.toHaveBeenCalled();
  });

  it("shows exact missing fields once and keeps an unknown type unselected", async () => {
    taskData.problem_data.Q2.type = "";
    taskData.problem_data.Q2.criterion = "";
    taskData.problem_data.Q2.reference_answer = "";
    taskData.problem_data.Q2.preparation_issues = [
      { issue_id: "rubric", code: "generation_failed", field: "rubric", severity: "blocking", status: "open" },
      { issue_id: "answer", code: "generation_failed", field: "answer", severity: "warning", status: "open" },
    ];
    await renderPage("/tasks/task-1/questions/Q2/content");
    const element = document.querySelector('[data-question-id="Q2"]') as HTMLElement;
    const card = within(element);
    expect(card.queryByText("生成失败")).not.toBeInTheDocument();
    expect(card.getAllByText("评分标准未生成或不完整，请重试或补齐。")).toHaveLength(1);
    expect(card.getByText("请补齐缺失的题型。")).toBeVisible();
    expect(element.querySelector('[data-review-issue-notes] .text-amber-700')).toHaveTextContent('标答未生成，可重试或人工补充（可选）。');
    await userEvent.click(card.getByRole("button", { name: "题型 · 修改" }));
    const select = card.getByRole("combobox", { name: "题型" });
    expect(select).toHaveValue("");
    expect(card.getByRole("option", { name: "请选择" })).toBeDisabled();
    expect(card.queryByRole("option", { name: "简答题" })).not.toBeInTheDocument();
    expect(card.getByRole("option", { name: "推理题" })).toBeInTheDocument();
    expect(card.queryByRole("button", { name: "保存" })).not.toBeInTheDocument();
    fireEvent.click(card.getByRole("button", { name: /待确认/ }));
    expect(mutateAsync).not.toHaveBeenCalled();
    await userEvent.selectOptions(select, "reasoning");
    mutateAsync.mockResolvedValue({ workflow_revision: 8 });
    await userEvent.click(card.getByRole("button", { name: "保存" }));
    await waitFor(() => expect(mutateAsync).toHaveBeenCalledWith({ taskId: "task-1", qId: "Q2", type: "reasoning", expectedWorkflowRevision: 7 }));
    await waitFor(() => expect(card.queryByRole("combobox", { name: "题型" })).not.toBeInTheDocument());
  });
  it("opens only the failed question fields for manual completion and blocks early confirmation", async () => {
    taskData.problem_data.Q2.reference_answer = "";
    taskData.problem_data.Q2.criterion = "";
    taskData.problem_data.Q2.preparation_issues = [{ issue_id: "manual-q2", code: "manual_completion_required",
      field: "source", severity: "warning", status: "open", details: { required_fields: ["reference_answer", "criterion"] } }];
    await renderPage("/tasks/task-1/questions/Q2/content?manual=1#question-Q2");
    const q2 = document.querySelector('[data-question-id="Q2"]') as HTMLElement;
    await waitFor(() => expect(q2.querySelectorAll("textarea")).toHaveLength(2));
    expect(document.querySelector('[data-question-id="Q1"] textarea')).toBeNull();
    expect([...q2.querySelectorAll("textarea")].every(element => element.value === "")).toBe(true);
    fireEvent.click(within(q2).getByRole("button", { name: /待确认/ }));
    expect(mutateAsync).not.toHaveBeenCalled();
  });
  it("opens the 50/50 workspace with the formal problem_source descriptor", async () => {
    const user = userEvent.setup();
    await renderPage();

    await user.click(await screen.findByRole("button", { name: "查看题目原文件" }));
    expect(await screen.findByTestId("source-preview-panel")).toBeInTheDocument();
    expect(screen.getByRole("separator", { name: "拖动调整原文件与识别内容宽度" })).toHaveAttribute("aria-valuenow", "50");
    await waitFor(() => expect(sourcePreviewApi.getTaskSourceFiles).toHaveBeenCalledWith("task-1", 7));
    await waitFor(() => expect(sourcePreviewApi.loadSourcePreviewFile).toHaveBeenCalledWith("task-1", problemSource));
    expect(await screen.findByTitle("原文件 · geometry-problems.pdf")).toHaveAttribute("data", "blob:problem-source");
  });

  it("switches among uploaded question, rubric, answer and test files without losing the scoring editor", async () => {
    const originals = [
      { ...problemSource, role: "problem" },
      ...[["reference_answer", "solutions.md"], ["rubric", "rubric.md"], ["programming_tests", "examples.csv"]].map(
        ([role, display_name]) => ({ ...problemSource, role, display_name, source_id: role, file_id: role,
          preview_kind: "text", mime_type: "text/plain" })),
    ];
    sourcePreviewApi.getTaskSourceFiles.mockResolvedValue({ task_id: "task-1", workflow_revision: 7,
      problem_source: problemSource, material_sources: originals, submission_sources: {} });
    sourcePreviewApi.loadSourcePreviewFile.mockImplementation(async (_task, file) => file.preview_kind === "text"
      ? { text: async () => "Contents of " + file.display_name } : new Blob(["pdf"]));
    const user = userEvent.setup();
    await renderPage();
    await user.click(screen.getByRole("button", { name: "修改第 1 题满分与评分标准" }));
    const editor = screen.getByRole("textbox", { name: "第 1 题评分标准" });
    await user.type(editor, "（复核中）");
    await user.click(await screen.findByRole("button", { name: "查看原文件" }));
    const panel = within(await screen.findByTestId("source-preview-panel"));
    const selector = panel.getByRole("combobox", { name: "选择原文件" });
    for (const original of originals.slice(1)) {
      await user.selectOptions(selector, original.role + ":" + original.source_id);
      expect(await panel.findByLabelText(original.display_name)).toHaveTextContent("Contents of " + original.display_name);
    }
    expect((editor as HTMLTextAreaElement).value).toContain("复核中");
  });

  it("refreshes the task and adopts only the catalog for the new workflow revision", async () => {
    const refreshedSource: SourceFileDescriptor = {
      ...problemSource,
      source_id: "source-problem-2",
      file_id: "file-problem-2",
      display_name: "geometry-problems-v2.pdf",
    };
    sourcePreviewApi.getTaskSourceFiles.mockImplementation(async (_taskId, expectedWorkflowRevision) => {
      if (expectedWorkflowRevision === 7) {
        throw { code: "source_preview_load_failed", reason: "catalog_scope_mismatch" };
      }
      return {
        task_id: "task-1",
        workflow_revision: 8,
        problem_source: refreshedSource,
        submission_sources: {},
      };
    });
    taskRefetch.mockImplementation(async () => {
      taskData.workflow_revision = 8;
      return { data: taskData };
    });
    const user = userEvent.setup();
    await renderPage();

    await waitFor(() => expect(taskRefetch).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(sourcePreviewApi.getTaskSourceFiles).toHaveBeenCalledWith("task-1", 8));
    await user.click(screen.getByRole("button", { name: "查看题目原文件" }));

    await waitFor(() => expect(sourcePreviewApi.loadSourcePreviewFile).toHaveBeenCalledWith("task-1", refreshedSource));
    expect(sourcePreviewApi.loadSourcePreviewFile).not.toHaveBeenCalledWith("task-1", problemSource);
  });

  it("uses a bounded responsive question rail and preserves the full label on hover", async () => {
    await renderPage();

    const navigation = await screen.findByRole("complementary", { name: "题目导航" });
    expect(navigation.parentElement).toHaveClass("lg:grid-cols-[clamp(180px,16vw,240px)_minmax(0,1fr)]");
    expect(screen.getByRole("button", { name: "第 1 题" }).querySelector(".truncate")).toHaveAttribute("title", "第 1 题");
  });

  it("shows and edits the authoritative maximum score", async () => {
    mutateAsync.mockResolvedValue({ workflow_revision: 8 });
    const user = userEvent.setup();
    await renderPage();

    expect((await screen.findAllByText("本题满分与评分标准")).length).toBeGreaterThan(0);
    expect(screen.getByText(/系统默认 10 分/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "修改第 1 题满分与评分标准" }));
    expect(screen.queryByRole("button", { name: "保存" })).not.toBeInTheDocument();
    const input = screen.getByRole("spinbutton", { name: "第 1 题满分" });
    await user.clear(input);
    await user.type(input, "5");
    await user.click(screen.getByRole("button", { name: "保存" }));

    await waitFor(() => expect(mutateAsync).toHaveBeenCalledWith({
      taskId: "task-1",
      qId: "Q1",
      expectedWorkflowRevision: 7,
      max_score: 5,
      criterion: "Rubric one",
    }));
    await waitFor(() => expect(screen.queryByRole("spinbutton", { name: "第 1 题满分" })).not.toBeInTheDocument());
  });

  it.each(["", "0", "-1", "10001", "0.001"])("explains invalid maximum %s and recovers after correction", async (value) => {
    const user = userEvent.setup();
    await renderPage();
    await user.click(await screen.findByRole("button", { name: "修改第 1 题满分与评分标准" }));
    const input = screen.getByRole("spinbutton", { name: "第 1 题满分" });
    fireEvent.change(input, { target: { value } });
    expect(input).toHaveAttribute("aria-invalid", "true");
    expect(input).toHaveAccessibleDescription("满分必须是 0.01–10000 之间、最多两位小数的数值。");
    expect(screen.getByRole("button", { name: "保存" })).toBeDisabled();
    expect(mutateAsync).not.toHaveBeenCalled();
    fireEvent.change(input, { target: { value: "5" } });
    expect(input).toHaveAttribute("aria-invalid", "false");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "保存" })).toBeEnabled();
  });

  it("keeps two subparts inside one major-question card", async () => {
    await renderPage();

    await screen.findByText("含 2 个小问 · (a) (b)");
    expect(document.querySelectorAll('[data-question-id="Q1"]')).toHaveLength(1);
    expect(document.querySelector('[data-question-id="Q1(a)"]')).not.toBeInTheDocument();
    expect(document.querySelector('[data-question-id="Q1(b)"]')).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "第 1 题" })).toBeInTheDocument();
  });

  it.each([10, 11])("saves 11 subpart points with a maximum of %i", async total => {
    mutateAsync.mockResolvedValue({ workflow_revision: 8 });
    const user = userEvent.setup();
    await renderPage();

    await user.click(await screen.findByRole("button", { name: "修改第 1 题满分与评分标准" }));
    const rubric = screen.getByRole("textbox", { name: "第 1 题评分标准" });
    await user.clear(rubric);
    await user.type(rubric, "(a) 5 分\n(b) 6 分");

    expect(screen.getByRole("alert")).toHaveTextContent("分项合计 11/10");
    expect(screen.getByRole("alert")).toHaveTextContent("可先保存");
    if (total === 11) {
      const maximum = screen.getByRole("spinbutton", { name: "第 1 题满分" });
      await user.clear(maximum);
      await user.type(maximum, "11");
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      expect(screen.getByText("分项合计 11/11")).toBeInTheDocument();
    }
    await user.click(screen.getByRole("button", { name: "保存" }));

    await waitFor(() => expect(mutateAsync).toHaveBeenCalledTimes(1));
    expect(mutateAsync).toHaveBeenCalledWith({
      taskId: "task-1",
      qId: "Q1",
      expectedWorkflowRevision: 7,
      max_score: total,
      criterion: "(a) 5 分\n(b) 6 分",
    });
    await waitFor(() => expect(screen.queryByRole("spinbutton", { name: "第 1 题满分" })).not.toBeInTheDocument());
  });

  it.each([false, true])("sends structured rubric edits to server validation without a guessed text total (pending=%s)", async pending => {
    const original = taskData.problem_data.Q1;
    const question = { ...original, rubric_version: pending ? undefined : 2,
      preparation_issues: pending ? [{ issue_id: "pending-rule", field: "rubric", code: "generation_failed",
        severity: "blocking", status: "open", details: { reason: "invalid_structured_rubric" } }] as PreparationIssue[] : [],
      criterion: "第一问按1、2、1分分步；第二问2分；第三问4分。" };
    taskData.problem_data.Q1 = question;
    mutateAsync.mockResolvedValue({ workflow_revision: 8, problem: question });
    try {
      const user = userEvent.setup();
      await renderPage();
      await user.click(await screen.findByRole("button", { name: "修改第 1 题满分与评分标准" }));
      const rubric = screen.getByRole("textbox", { name: "第 1 题评分标准" });
      fireEvent.change(rubric, { target: { value: question.criterion + "。" } });
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: "保存" })).toBeEnabled();
      await user.click(screen.getByRole("button", { name: "保存" }));
      await waitFor(() => expect(mutateAsync).toHaveBeenCalledWith(expect.objectContaining({
        criterion: question.criterion + "。", max_score: 10, expectedWorkflowRevision: 7,
      })));
    } finally {
      taskData.problem_data.Q1 = original;
    }
  });

  it("opens the concise frozen rule for editing", async () => {
    const question = taskData.problem_data.Q2 as ProblemInfo;
    question.effective_criterion = "列式 4 分，结果 6 分。";
    try {
      await renderPage();
      expect(await screen.findByText(question.effective_criterion)).toBeVisible();
      await userEvent.click(screen.getByRole("button", { name: "修改第 2 题满分与评分标准" }));
      expect(screen.getByRole("textbox", { name: "第 2 题评分标准" })).toHaveValue(question.effective_criterion);
    } finally {
      delete question.effective_criterion;
    }
  });

  it("carries the latest workflow revision across different maximum-score edits and final confirmation", async () => {
    let workflowRevision = taskData.workflow_revision;
    mutateAsync.mockImplementation(async () => ({
      workflow_revision: ++workflowRevision,
    }));
    const user = userEvent.setup();
    const router = await renderPage();

    await user.click(await screen.findByRole("button", { name: "修改第 1 题满分与评分标准" }));
    const firstScore = screen.getByRole("spinbutton", { name: "第 1 题满分" });
    await user.clear(firstScore);
    await user.type(firstScore, "5");
    await user.click(screen.getByRole("button", { name: "保存" }));

    await waitFor(() => expect(screen.queryByRole("spinbutton", { name: "第 1 题满分" })).toBeNull());
    await user.click(screen.getByRole("button", { name: "修改第 2 题满分与评分标准" }));
    const secondScore = screen.getByRole("spinbutton", { name: "第 2 题满分" });
    await user.clear(secondScore);
    await user.type(secondScore, "15");
    await user.click(screen.getByRole("button", { name: "保存" }));

    await waitFor(() => expect(screen.queryByRole("spinbutton", { name: "第 2 题满分" })).toBeNull());
    await user.click(screen.getByRole("button", { name: "全部确认" }));

    expect(router.state.location.pathname).toBe("/tasks/task-1/questions/Q1/content");
    await user.click(screen.getByRole("button", { name: "进入上传作答" }));
    expect(await screen.findByText("Submission upload destination")).toBeInTheDocument();
    expect(router.state.location.pathname).toBe("/tasks/task-1/submissions/upload");
    expect(mutateAsync.mock.calls.map(([input]) => input.expectedWorkflowRevision)).toEqual([
      7, 8, 9, 10, 11, 12,
    ]);
  });

  it("confirms unchanged content in one click without rewriting material or navigating", async () => {
    mutateAsync.mockResolvedValue({ workflow_revision: 8 });
    const router = await renderPage();
    await userEvent.click(screen.getAllByRole("button", { name: "第 1 题 · 待确认" })[0]);
    expect(mutateAsync).toHaveBeenCalledExactlyOnceWith({
      taskId: "task-1", qId: "Q1", expectedWorkflowRevision: 7, review_status: "confirmed",
    });
    expect(router.state.location.pathname).toBe("/tasks/task-1/questions/Q1/content");
  });

  it("locks individual and bulk confirmations while keeping linked originals available", async () => {
    const router = await renderPage();
    await userEvent.click(screen.getByRole("button", { name: "修改第 1 题满分与评分标准" }));
    expect(screen.getByRole("textbox", { name: "第 1 题评分标准" })).toBeInTheDocument();
    taskData.linked_questions_locked = true;
    await act(async () => { await router.navigate("/tasks/task-1/questions/Q1/content#linked-lock"); });
    expect(screen.queryByRole("textbox", { name: "第 1 题评分标准" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "第 1 题 · 待确认" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "全部确认" })).toBeDisabled();
    expect(screen.queryByRole("button", { name: "修改第 1 题满分与评分标准" })).not.toBeInTheDocument();
    expect(screen.getByText(/关联任务已开始识别作答/)).toBeInTheDocument();
    await userEvent.click(await screen.findByRole("button", { name: "查看题目原文件" }));
    expect(await screen.findByTitle("原文件 · geometry-problems.pdf")).toHaveAttribute("data", "blob:problem-source");
    expect(mutateAsync).not.toHaveBeenCalled();
  });

  it("allows review in a later stage without rewinding to submission upload", async () => {
    taskData.status = "graded";
    mutateAsync.mockResolvedValue({ workflow_revision: 8 });
    const router = await renderPage();
    expect(screen.queryByRole("button", { name: "修改第 1 题满分与评分标准" })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "全部确认" }));
    expect(mutateAsync).toHaveBeenCalledTimes(4);
    expect(router.state.location.pathname).toBe("/tasks/task-1/questions/Q1/content");
  });

  it("confirms eligible questions around a blocked question and still points to its missing field", async () => {
    taskData.problem_data.Q2.criterion = "";
    mutateAsync.mockImplementation(async ({ expectedWorkflowRevision }) => ({ workflow_revision: expectedWorkflowRevision + 1 }));
    await renderPage();
    await userEvent.click(screen.getByRole("button", { name: "全部确认" }));
    const dialog = await screen.findByRole("alertdialog");
    expect(within(dialog).getByRole("listitem")).toHaveTextContent("第 2 题 · 评分标准缺失或不完整");
    expect(mutateAsync.mock.calls.map(([request]) => [request.qId, request.expectedWorkflowRevision]))
      .toEqual([["Q1", 7], ["Q3", 8], ["Q4", 9]]);
  });

  it("stops bulk review at a stale or busy failure and preserves the page", async () => {
    mutateAsync.mockResolvedValueOnce({ workflow_revision: 8 }).mockRejectedValueOnce(new Error("stale_workflow_revision"));
    const router = await renderPage();
    await userEvent.click(screen.getByRole("button", { name: "全部确认" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("已确认 1 道题；请核对第 2 题");
    expect(mutateAsync).toHaveBeenCalledTimes(2);
    expect(mutateAsync.mock.calls[1][0]).toEqual({ taskId: "task-1", qId: "Q2", expectedWorkflowRevision: 8, review_status: "confirmed" });
    expect(router.state.location.pathname).toBe("/tasks/task-1/questions/Q1/content");
    await userEvent.click(screen.getByRole("button", { name: "重新加载" }));
    expect(taskRefetch).toHaveBeenCalled();
  });

  it("keeps review buttons busy until confirmation finishes", async () => {
    let finish!: (value: { workflow_revision: number }) => void;
    mutateAsync.mockImplementation(() => new Promise((resolve) => { finish = resolve; }));
    await renderPage();
    const button = screen.getAllByRole("button", { name: "第 1 题 · 待确认" })[0];
    const batchButton = screen.getByRole("button", { name: "全部确认" });
    await userEvent.click(button);
    expect(button).toBeDisabled();
    expect(batchButton).toBeDisabled();
    await userEvent.click(screen.getByRole("button", { name: "进入上传作答" }));
    const dialog = screen.getByRole("alertdialog", { name: "暂时无法进入下一步" });
    expect(within(dialog).getByRole("link", { name: /第 1 题 · 复核确认/ })).toHaveAttribute("href", expect.stringMatching(/#question-save-Q1-confirm$/));
    await userEvent.click(within(dialog).getByRole("button", { name: "返回" }));
    await userEvent.click(button);
    expect(mutateAsync).toHaveBeenCalledTimes(1);
    finish({ workflow_revision: 8 });
    await waitFor(() => expect(button).toBeEnabled());
  });

  it("opens the existing model recovery dialog when first confirmation needs a model", async () => {
    mutateAsync.mockRejectedValueOnce(new APIError(422, "quota", { error: { code: "provider_quota_exceeded" } }));
    await renderPage();
    await userEvent.click(screen.getAllByRole("button", { name: "第 1 题 · 待确认" })[0]);
    const dialog = await screen.findByRole("alertdialog");
    expect(dialog).toHaveTextContent("请更换可用模型");
    await userEvent.click(within(dialog).getByRole("button", { name: "更换模型" }));
    await waitFor(() => expect(screen.getByRole("combobox", { name: "配置名称" })).toHaveFocus());
  });

  it("keeps saved scoring text when confirmation fails without a second readonly scoring panel", async () => {
    mutateAsync.mockRejectedValueOnce(new APIError(422, "invalid rubric", { error: {
      code: "invalid_structured_rubric", details: { rubric_review_draft: {
        fields: [{ path: "part_rubric.parts[0].steps[0].total_pts", value: 3 }],
        invalid_fields: ["part_rubric.parts[0].steps[1].total_pts"],
      } },
    } }));
    await renderPage();
    await userEvent.click(screen.getAllByRole("button", { name: "第 1 题 · 待确认" })[0]);
    await waitFor(() => expect(mutateAsync).toHaveBeenCalledTimes(1));
    expect(screen.queryByLabelText("待核对的评分项")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "修改第 1 题满分与评分标准" }));
    expect(screen.getByRole("textbox", { name: "第 1 题评分标准" })).toHaveValue("Rubric one");
    expect(mutateAsync).toHaveBeenCalledTimes(1);
  });

  it("shows recovered scoring content in the existing field and saves through the original editor", async () => {
    mutateAsync.mockResolvedValue({ workflow_revision: 8 });
    taskData.problem_data.Q1.criterion = "";
    taskData.problem_data.Q1.preparation_issues = [{ issue_id: "pending", field: "rubric", code: "generation_failed",
      severity: "blocking", status: "open", details: { reason: "invalid_structured_rubric", rubric_review_draft: {
        fields: [{ path: "part_rubric.parts[0].steps[0].criterion", value: "建立等式" },
          { path: "part_rubric.parts[0].steps[0].total_pts", value: 3 }],
        invalid_fields: ["part_rubric.parts[0].steps[1].total_pts"],
      } } }];
    await renderPage();
    expect(screen.queryByLabelText("待核对的评分项")).toBeNull();
    expect(screen.queryByText("尚未提供评分标准。")).toBeNull();
    expect(screen.getByText(/建立等式（3 分）/)).toBeVisible();
    expect(screen.getByText(/请核对小问 1 · 评分项 2 · 分值/)).toBeVisible();
    expect(mutateAsync).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "修改第 1 题满分与评分标准" }));
    const input = screen.getByRole("textbox", { name: "第 1 题评分标准" });
    expect((input as HTMLTextAreaElement).value).toBe("- 建立等式（3 分）");
    const corrected = "(a) 建立等式4分；(b) 计算结果6分。";
    await userEvent.clear(input);
    await userEvent.type(input, corrected);
    await userEvent.click(within(input.closest("section")!).getByRole("button", { name: "保存" }));
    await waitFor(() => expect(mutateAsync).toHaveBeenCalledWith(expect.objectContaining({ qId: "Q1", criterion: corrected, max_score: 10 })));
    await waitFor(() => expect(screen.queryByRole("textbox", { name: "第 1 题评分标准" })).toBeNull());
  });

  it("shows the original on demand and opens the concise partial rule for editing", async () => {
    const question = taskData.problem_data.Q1;
    question.criterion = "按单位和有效数字的要求扣分。";
    question.preparation_issues = [{ issue_id: "partial", field: "rubric", code: "generation_failed",
      severity: "blocking", status: "open", details: { reason: "invalid_structured_rubric", rubric_review_draft: {
        fields: [{ path: "part_rubric.parts[0].deductions[0].criterion", value: "遗漏单位" },
          { path: "part_rubric.parts[0].deductions[0].deduct_pts", value: 0.5 },
          { path: "part_rubric.parts[0].max_primary_loss", value: { pts: 2 } }],
      } } }];
    await renderPage();
    expect(screen.getByText("解析草稿（待核对）")).toBeVisible();
    expect(screen.getByText(/遗漏单位.*0.5 分/)).toBeVisible();
    expect(screen.getByText(/本小问累计扣分上限 2 分/)).toBeVisible();
    await userEvent.click(screen.getByText("查看评分标准原文"));
    expect(screen.getByText(question.criterion)).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "修改第 1 题满分与评分标准" }));
    expect((screen.getByRole("textbox", { name: "第 1 题评分标准" }) as HTMLTextAreaElement).value).toContain("遗漏单位");
  });

  it("opens a failed question outside the current filter directly", async () => {
    mutateAsync.mockResolvedValueOnce({ workflow_revision: 8 }).mockRejectedValueOnce(new Error("workflow_busy"));
    const router = await renderPage("/tasks/task-1/questions/Q1/content?q=Q1");
    await userEvent.click(screen.getByRole("button", { name: "全部确认" }));
    await userEvent.click(await screen.findByRole("button", { name: "前往该题" }));
    expect(router.state.location.pathname).toBe("/tasks/task-1/questions/Q2/content");
    expect(router.state.location.search).toBe("");
    expect(router.state.location.hash).toBe("#question-Q2");
  });

  it("points to unsaved edits instead of silently disabling confirmation", async () => {
    const user = userEvent.setup();
    await renderPage();
    await user.click(screen.getByRole("button", { name: "修改第 1 题满分与评分标准" }));
    await user.clear(screen.getByRole("spinbutton", { name: "第 1 题满分" }));
    await user.type(screen.getByRole("spinbutton", { name: "第 1 题满分" }), "8");
    await user.click(screen.getAllByRole("button", { name: "第 1 题 · 待确认" })[0]);
    expect(screen.getByRole("alertdialog", { name: "请先保存正在修改的内容" })).toBeInTheDocument();
    expect(mutateAsync).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "前往未保存的修改" }));
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
    expect(screen.getByRole("spinbutton", { name: "第 1 题满分" })).toHaveValue(8);
  });

  it("does not block navigation only because the default maximum score needs review", async () => {
    const user = userEvent.setup();
    const router = await renderPage();

    await user.click(await screen.findByRole("link", { name: "返回题目资料总览" }));

    expect(await screen.findByText("Question overview destination")).toBeInTheDocument();
    expect(router.state.location.pathname).toBe("/tasks/task-1/questions");
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
  });

  it("blocks navigation only after the teacher makes an unsaved maximum-score edit", async () => {
    const user = userEvent.setup();
    await renderPage();

    await user.click(await screen.findByRole("button", { name: "修改第 1 题满分与评分标准" }));
    const input = screen.getByRole("spinbutton", { name: "第 1 题满分" });
    await user.clear(input);
    await user.type(input, "8");
    await user.click(screen.getByRole("link", { name: "返回题目资料总览" }));

    expect(await screen.findByRole("alertdialog", { name: "有未暂存修改" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "继续编辑" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "不暂存并离开" })).toBeInTheDocument();
  });

  it("uses reviewed English copy and returns to the question material overview", async () => {
    testState.locale = "en-US";
    const user = userEvent.setup();
    const router = await renderPage("/tasks/task-1/questions/Q1/content?q=reasoning");

    const backLink = await screen.findByRole("link", { name: "Back to Question Material Overview" });
    expect(backLink).toHaveAttribute("href", "/tasks/task-1/questions?q=reasoning");
    expect(screen.getAllByText("LaTeX and code are rendered while browsing; click Edit to edit the source.")).toHaveLength(2);

    await user.click(backLink);

    expect(await screen.findByText("Question overview destination")).toBeInTheDocument();
    expect(router.state.location.pathname).toBe("/tasks/task-1/questions");
    expect(router.state.location.search).toBe("?q=reasoning");
  });

  it("switches questions with ArrowDown and ArrowUp but not while an input is focused", async () => {
    await renderPage();
    const firstQuestion = await screen.findByRole("button", { name: "第 1 题" });
    const secondQuestion = screen.getByRole("button", { name: "第 2 题" });

    expect(screen.getAllByText("浏览态会渲染 LaTeX 或代码；点击修改可编辑源码。")).toHaveLength(4);
    expect(screen.getByLabelText("代码语言：Python")).toBeInTheDocument();
    expect(screen.getByLabelText("代码语言：Java")).toBeInTheDocument();

    await waitFor(() => expect(firstQuestion).toHaveAttribute("aria-current", "true"));

    vi.mocked(window.scrollTo).mockClear();
    fireEvent.keyDown(window, { key: "ArrowDown" });
    expect(window.scrollTo).toHaveBeenCalled();
    await waitFor(() => expect(secondQuestion).toHaveAttribute("aria-current", "true"));

    fireEvent.keyDown(window, { key: "ArrowUp" });
    await waitFor(() => expect(firstQuestion).toHaveAttribute("aria-current", "true"));

    const search = screen.getByRole("textbox", { name: "Ask SmarTAI：题目资料" });
    search.focus();
    fireEvent.keyDown(search, { key: "ArrowDown" });

    expect(firstQuestion).toHaveAttribute("aria-current", "true");
    expect(secondQuestion).not.toHaveAttribute("aria-current");
  });

  it("keeps the prepared Python and Java questions as language-specific highlighting fixtures", async () => {
    testState.locale = "en-US";
    await renderPage();

    const pythonBadge = await screen.findByLabelText("Code language: Python");
    const javaBadge = screen.getByLabelText("Code language: Java");

    expect(pythonBadge.closest("[data-code-language]")).toHaveAttribute("data-code-language", "python");
    expect(javaBadge.closest("[data-code-language]")).toHaveAttribute("data-code-language", "java");
    expect(document.querySelectorAll("[data-code-token='keyword']").length).toBeGreaterThan(0);
  });
});


it("focuses the field's conflict choices and preserves genuine input until the teacher resolves it", async () => {
  const user = userEvent.setup();
  await renderPage();
  const field = within(document.getElementById("question-save-Q2-reference_answer")!);
  await user.click(field.getByRole("button", { name: "标答 / 解题步骤 · 修改" }));
  const editor = field.getByRole("textbox");
  taskData.problem_data = { ...taskData.problem_data,
    Q2: { ...taskData.problem_data.Q2, reference_answer: "server revision" } };
  taskData.workflow_revision = 8;
  fireEvent.change(editor, { target: { value: "teacher revision" } });
  const keep = await screen.findByRole("button", { name: "保留当前输入" });
  await user.click(field.getByRole("button", { name: "保存" }));
  expect(keep).toHaveFocus();
  expect(editor).toHaveValue("teacher revision");
  expect(submitStem).not.toHaveBeenCalled();
  await user.click(keep);
  await user.click(field.getByRole("button", { name: "保存" }));
  expect(submitStem).toHaveBeenCalledExactlyOnceWith({
    expectedRevision: 8, qId: "Q2", field: "reference_answer", value: "teacher revision", retryOf: undefined,
  });
});

it("protects a pending answer edit before submitting the stem and preserves the stem on failure", async () => {
  await clearPageDrafts();
  const user = userEvent.setup();
  mutateAsync.mockResolvedValue({ workflow_revision: 8 });
  await renderPage();
  const card = document.getElementById("question-Q1")!;
  const question = within(card);
  await user.click(question.getByRole("button", { name: "题目 · 修改" }));
  await user.click(question.getByRole("button", { name: "标答 / 解题步骤 · 修改" }));
  const fields = card.querySelectorAll("textarea");
  fireEvent.change(fields[0], { target: { value: "explicit stem" } });
  fireEvent.change(fields[1], { target: { value: "explicit reference answer" } });
  const saveDraft = screen.getByRole("button", { name: "暂存" });
  await waitFor(() => expect(saveDraft).toBeEnabled());
  await user.click(saveDraft);
  await screen.findByText(/已暂存 ·/);
  expect((await listPageDrafts("question-draft-teacher")).map(item => item.scope).sort()).toEqual(["question:task-1:Q1:reference_answer", "question:task-1:Q1:stem"]);
  const [stemSave, answerSave] = question.getAllByRole("button", { name: "保存" });
  await user.click(stemSave);
  expect(await question.findByText("请先处理本题其他未保存的修改，再保存。")).toBeInTheDocument();
  expect(submitStem).not.toHaveBeenCalled();
  await user.click(answerSave);
  expect(submitStem).toHaveBeenCalledWith({ expectedRevision: 7, qId: "Q1", field: "reference_answer", value: "explicit reference answer", retryOf: undefined });
  await waitFor(async () => expect((await listPageDrafts("question-draft-teacher")).map(item => item.scope)).toEqual(["question:task-1:Q1:stem"]));
  await waitFor(() => expect(card.querySelectorAll("textarea")).toHaveLength(1));
  submitStem.mockRejectedValueOnce(new Error("QA failed save"));
  await user.click(question.getByRole("button", { name: "保存" }));
  await waitFor(() => expect(question.getByText(/请稍后重试保存/)).toBeInTheDocument());
  expect(submitStem).toHaveBeenCalledWith({ expectedRevision: 7, qId: "Q1", field: "stem", value: "explicit stem", retryOf: undefined });
  expect((await listPageDrafts("question-draft-teacher")).map(item => item.scope)).toEqual(["question:task-1:Q1:stem"]);
});

it.each([
  ["zh-CN", "测试样例", "修改", "保存", "样例 1 未保存。同一输入有不同的预期结果，请核对。"],
  ["en-US", "Test Cases", "Edit", "Save", "Test case 1 was not saved. The same input has different expected results. Check the expected values."],
])("keeps a rejected programming case editable and explains the conflicting expectation (%s)", async (locale, title, edit, save, message) => {
  testState.locale = locale;
  await renderPage("/tasks/task-1/questions/Q3/answer");
  const question = within(document.querySelector<HTMLElement>('article[data-question-id="Q3"]')!);
  const section = within(question.getByText(title, { selector: "h4" }).closest("section")!);
  await userEvent.click(section.getByRole("button", { name: edit }));
  const input = section.getAllByRole("textbox").find(node => (node as HTMLTextAreaElement).value === "0")!;
  fireEvent.change(input, { target: { value: "1" } });
  mutateAsync.mockRejectedValueOnce(new APIError(422, "internal diagnostic", {
    error: { code: "invalid_programming_test_cases", details: { case_number: 1, issue: "conflicting_expectations" } },
  }));
  await userEvent.click(section.getByRole("button", { name: save }));
  expect(await section.findByText(message)).toBeVisible();
  expect(input).toHaveValue("1");
  expect(section.queryByText(/invalid_programming_test_cases|internal diagnostic/)).toBeNull();
});


it("restores added test rows and sends their original positions with the reviewed revision", async () => {
  const path = "/tasks/task-1/questions/Q3/answer";
  const user = userEvent.setup();
  const panel = () => within(within(document.querySelector<HTMLElement>('[data-question-id="Q3"]')!)
    .getByText("测试样例", { selector: "h4" }).closest("section")!);
  await renderPage(path);
  await user.click(panel().getByRole("button", { name: "修改" }));
  await user.click(panel().getByRole("button", { name: "添加测试样例" }));
  const fields = panel().getAllByRole("textbox").filter(el => el.tagName === "TEXTAREA");
  fireEvent.change(fields[3], { target: { value: "7" } });
  fireEvent.change(fields[4], { target: { value: "13" } });
  await user.click(screen.getByRole("button", { name: "暂存" }));
  await screen.findByText(/已暂存 ·/);
  cleanup();
  await renderPage(path);
  expect(await panel().findByDisplayValue("13")).toBeVisible();
  await user.click(panel().getByRole("button", { name: "保存" }));
  expect(mutateAsync).toHaveBeenCalledWith(expect.objectContaining({
    test_case_origins: [0, null], expectedWorkflowRevision: 7,
    test_cases: [expect.anything(), expect.objectContaining({ input: "7", expected_output: "13" })],
  }));
});

it("saves test points, code criteria and the input domain separately", async () => {
  await renderPage();
  await userEvent.click(await screen.findByRole("button", { name: "修改第 3 题满分与评分标准" }));
  const rubric = screen.getByRole("textbox", { name: "第 3 题评分标准" });
  const section = within(rubric.closest("section")!);
  fireEvent.change(rubric, { target: { value: "代码注释得 4 分。" } });
  await userEvent.click(section.getByRole("button", { name: "保存" }));
  expect(section.getByRole("alert")).toHaveTextContent("请填写测试配分");
  expect(mutateAsync).not.toHaveBeenCalled();

  fireEvent.change(section.getByRole("spinbutton", { name: /测试配分/ }), { target: { value: "6" } });
  fireEvent.change(section.getByRole("textbox", { name: /额外输入限制/ }), { target: { value: "n >= 0." } });
  await userEvent.click(section.getByRole("button", { name: "保存" }));
  await waitFor(() => expect(mutateAsync).toHaveBeenCalledWith(expect.objectContaining({
    qId: "Q3", criterion: "代码注释得 4 分。", max_score: 10,
    programming_scoring: { test_points: 6, input_rules: "n >= 0." },
  })));
});

it.each([
  ["no_provider_configured", "请先在「模型与 BYOK」启用一个模型"],
  ["invalid_alternative_rule", "请核对其他解法的上下限与扣分规则"],
  ["invalid_structured_rubric", "模型未能整理出可用的评分规则"],
  ["invalid_programming_test_award", "请在「测试配分」填写测试分"],
  ["provider_auth_failed", "请在「模型与 BYOK」检查模型密钥和调用权限"],
  ["provider_permission_denied", "请在「模型与 BYOK」检查模型密钥和调用权限"],
  ["provider_credentials_unavailable", "请在「模型与 BYOK」检查模型密钥和调用权限"],
  ["provider_quota_exceeded", "请更换可用模型，或等模型额度恢复"],
  ["provider_zero_quota", "请更换可用模型，或等模型额度恢复"],
  ["provider_daily_quota_exceeded", "请更换可用模型，或等模型额度恢复"],
])("retains the rubric draft and explains a failed save (%s)", async (code, message) => {
  await renderPage();
  await userEvent.click(await screen.findByRole("button", { name: "修改第 1 题满分与评分标准" }));
  const rubric = screen.getByRole("textbox", { name: "第 1 题评分标准" });
  fireEvent.change(rubric, { target: { value: "(a) 4 分\n(b) 6 分。请说明理由。" } });
  mutateAsync.mockRejectedValueOnce(new APIError(422, "internal diagnostic", { error: { code } }));
  await userEvent.click(within(rubric.closest("section")!).getByRole("button", { name: "保存" }));
  expect(await screen.findByRole(code.startsWith("invalid_") ? "alert" : "alertdialog")).toHaveTextContent(message);
  expect(rubric).toHaveValue("(a) 4 分\n(b) 6 分。请说明理由。");
  expect(screen.queryByText(/internal diagnostic/)).toBeNull();
});

it.each([
  ["provider_auth_failed", "Check the model's API key and permissions in Models & BYOK, then try saving again."],
  ["provider_quota_exceeded", "Choose another available model, or save again once the model's quota is restored."],
])("explains model save failures in English (%s)", async (code, message) => {
  testState.locale = "en-US";
  await renderPage();
  await userEvent.click(await screen.findByRole("button", { name: "Edit score and rubric for question 1" }));
  const rubric = screen.getByRole("textbox", { name: "Rubric for question 1" });
  fireEvent.change(rubric, { target: { value: "(a) 4 points\n(b) 6 points. Explain the result." } });
  mutateAsync.mockRejectedValueOnce(new APIError(422, "internal diagnostic", { error: { code } }));
  await userEvent.click(within(rubric.closest("section")!).getByRole("button", { name: "Save" }));
  expect(await screen.findByRole(code.startsWith("invalid_") ? "alert" : "alertdialog")).toHaveTextContent(message);
  expect(rubric).toHaveValue("(a) 4 points\n(b) 6 points. Explain the result.");
});

it("retries the preserved rubric with an explicitly selected model", async () => {
  await renderPage();
  await userEvent.click(await screen.findByRole("button", { name: "修改第 1 题满分与评分标准" }));
  const rubric = screen.getByRole("textbox", { name: "第 1 题评分标准" });
  const text = "(a) 4 分\n(b) 6 分。请说明理由。";
  fireEvent.change(rubric, { target: { value: text } });
  mutateAsync.mockRejectedValueOnce(new APIError(422, "quota", { error: { code: "provider_quota_exceeded" } }));
  const save = within(rubric.closest("section")!).getByRole("button", { name: "保存" });
  await userEvent.click(save);
  await userEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "更换模型" }));
  const model = screen.getByRole("combobox", { name: "配置名称" });
  expect(model).toHaveValue("");
  expect(rubric).toHaveValue(text);
  await userEvent.selectOptions(model, "retry-model");
  expect(changeModel).not.toHaveBeenCalled();
  await userEvent.click(within(document.getElementById("question-model-control")!).getByRole("button", { name: "保存" }));
  await waitFor(() => expect(save).toBeEnabled());
  await userEvent.click(save);
  expect(changeModel).toHaveBeenCalledWith({ taskId: "task-1", providerId: "retry-model", expectedWorkflowRevision: 7 });
  expect(mutateAsync).toHaveBeenLastCalledWith(expect.objectContaining({ criterion: text, expectedWorkflowRevision: 8 }));
  expect(mutateAsync.mock.lastCall?.[0]).not.toHaveProperty("rubric_provider_id");
});
