import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createMemoryRouter, RouterProvider } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { SourceFileDescriptor } from "@/types/sourcePreview";
import type { SubmissionSourceOutcome } from "@/types";
import { EMPTY_FILTER_INTENT } from "@/lib/taskFilterIntent";
import { StudentAnswerReviewPage } from "./StudentAnswerReviewPage";

const sourcePreviewApi = vi.hoisted(() => ({
  getTaskSourceFiles: vi.fn(),
  loadSourcePreviewFile: vi.fn(),
}));
const taskRefetch = vi.hoisted(() => vi.fn());
const mutations = vi.hoisted(() => ({ answer: vi.fn(), identity: vi.fn() }));
const interpretFilterIntent = vi.hoisted(() => vi.fn());
vi.mock("@/api/analytics", () => ({ interpretFilterIntent }));
const studentSource: SourceFileDescriptor = {
  source_id: "source-student-1",
  file_id: "file-student-1",
  display_name: "S001-calculus.pdf",
  mime_type: "application/pdf",
  size_bytes: 43,
  status: "available",
  preview_kind: "pdf",
  unavailable_reason: null,
};
const taskData = vi.hoisted(() => ({
  task_id: "task-1",
  name: "Calculus Review",
  owner_id: "teacher-1",
  status: "submissions_ready",
  workflow_revision: 3,
  problem_count: 1,
  student_count: 1,
  submission_sources: [] as SubmissionSourceOutcome[],
  kb_docs: {},
  kb_doc_count: 0,
  created_at: 1,
  updated_at: 1,
  problem_data: {
    Q1: {
      q_id: "Q1",
      number: "1",
      type: "Calculation",
      stem: "Evaluate the integral.",
      criterion: "Use a valid antiderivative.",
      max_score: 10,
      review_status: "confirmed",
    },
  },
  student_data: {
    S001: {
      stu_id: "S001",
      stu_name: "Lin",
      source_filename: "S001-calculus.pdf",
      source_id: "source-student-1",
      source_choices: [] as Array<{ source_id: string; filename: string }>,
      identity_status: "matched",
      identity_match_method: "filename",
      stu_ans: [{
        answer_id: undefined as string | undefined,
        q_id: "Q1",
        number: "1",
        type: "Calculation",
        content: "Student answer one",
        flag: [] as string[],
        review_status: "pending",
      }],
    },
  },
}));

vi.mock("@/api/hooks/tasks", () => ({
  useTask: () => ({ isLoading: false, isError: false, isSuccess: true, data: taskData, refetch: taskRefetch }),
  useUpdateStudentAnswer: () => ({ isPending: false, mutateAsync: mutations.answer }),
  useUpdateStudentIdentity: () => ({ isPending: false, mutateAsync: mutations.identity }),
}));

vi.mock("@/components/new-task/NewTaskStepper", () => ({ NewTaskStepper: () => null }));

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
      locale: "zh-CN",
      t: (key: keyof typeof messages["zh-CN"]) => messages["zh-CN"][key],
    }),
  };
});

function renderPage(search = "?question=Q1") {
  const router = createMemoryRouter([
    { path: "/tasks/:taskId/students/:studentId", element: <StudentAnswerReviewPage /> },
    { path: "/tasks/:taskId/submissions", element: <div>Submission overview</div> },
    { path: "/tasks/:taskId/*", element: <div>Other task step</div> },
    { path: "/tasks/:taskId/grading-setup", element: <div>Grading setup</div> },
  ], { initialEntries: [`/tasks/task-1/students/S001${search}`] });
  render(<RouterProvider router={router} />);
  return router;
}

beforeEach(() => {
  taskData.submission_sources = [];
  taskData.student_data.S001.stu_ans.splice(1);
  taskData.student_data.S001.stu_ans[0].answer_id = undefined;
  interpretFilterIntent.mockReset();
  taskData.student_data.S001.identity_status = "matched";
  taskData.student_data.S001.stu_ans[0].review_status = "pending";
  taskData.student_data.S001.stu_ans[0].flag = [];
  taskData.student_data.S001.stu_ans[0].content = "Student answer one";
  mutations.answer.mockReset().mockResolvedValue({ workflow_revision: 4 });
  mutations.identity.mockReset().mockResolvedValue({ workflow_revision: 4, student: taskData.student_data.S001 });
  taskData.student_data.S001.source_choices = [];
  taskRefetch.mockReset().mockResolvedValue({ data: taskData });
  sourcePreviewApi.getTaskSourceFiles.mockReset().mockResolvedValue({
    task_id: "task-1",
    workflow_revision: 3,
    problem_source: null,
    submission_sources: {
      "source-student-1": studentSource,
      "source-other": { ...studentSource, source_id: "source-other", file_id: "file-other" },
    },
  });
  sourcePreviewApi.loadSourcePreviewFile.mockReset().mockResolvedValue(
    new Blob(["pdf"], { type: "application/pdf" }),
  );
  Object.defineProperty(URL, "createObjectURL", { configurable: true, value: vi.fn(() => "blob:student-source") });
  Object.defineProperty(URL, "revokeObjectURL", { configurable: true, value: vi.fn() });
  Object.defineProperty(window, "scrollTo", { configurable: true, value: vi.fn() });
  vi.spyOn(window, "requestAnimationFrame").mockImplementation((callback) => {
    callback(0);
    return 1;
  });
  vi.spyOn(window, "cancelAnimationFrame").mockImplementation(() => undefined);
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue({
    x: 0,
    y: 0,
    top: 0,
    left: 0,
    right: 100,
    bottom: 100,
    width: 100,
    height: 100,
    toJSON: () => ({}),
  });
});

describe("StudentAnswerReviewPage review shortcuts", () => {
  it.each([
    ["", "parsed", true],
    ["A response was matched", "parsed", false],
    ["", "failed", false],
  ] as const)("advises about a completed file only when its responses are all blank (%s, %s)",
    (content, status, visible) => {
      const source: SubmissionSourceOutcome = {
        source_id: "source-student-1", file_id: "file-student-1", file_name: studentSource.display_name,
        content_type: "application/pdf", size_bytes: 43, status, internal_status: status === "parsed" ? "parsed" : "parse_failed",
        retryable: false, matched_answer_count: 1, unknown_question_ids: [], job_id: "recognize", attempt: 1, created_at: 1,
      };
      taskData.submission_sources = [source];
      taskData.student_data.S001.stu_ans[0].content = content;
      taskData.student_data.S001.stu_ans.push({ ...taskData.student_data.S001.stu_ans[0], q_id: "Q2", number: "2", content: "" });
      const original = taskData.problem_data;
      const problems = { ...original, Q2: { ...original.Q1, q_id: "Q2", number: "2" } };
      taskData.problem_data = problems;
      try {
        renderPage();
        const notes = screen.queryAllByText("未找到与本题对应的作答，请核对是否上传了正确的原文件。");
        expect(notes).toHaveLength(visible ? 2 : 0);
        for (const note of notes) {
          expect(note).toHaveClass("text-amber-800");
          expect(note.previousElementSibling).toHaveTextContent("计算题");
        }
      } finally {
        taskData.problem_data = original;
      }
    });

  it("saves a missing answer from beside its editor", async () => {
    const student = taskData.student_data.S001;
    const original = student.stu_ans;
    student.stu_ans = [];
    try {
      const user = userEvent.setup();
      renderPage();
      const card = within(document.querySelector<HTMLElement>('[data-question-id="Q1"]')!);
      await user.click(card.getByRole("button", { name: "修改" }));
      const text = card.getByRole("textbox");
      await user.type(text, "Recovered work");
      mutations.answer.mockResolvedValue({ workflow_revision: 4, answer: { content: "Recovered work" } });
      await user.click(within(text.closest("section")!).getByRole("button", { name: "保存" }));
      await waitFor(() => expect(card.queryByRole("textbox")).not.toBeInTheDocument());
      expect(mutations.answer).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
        qId: "Q1", content: "Recovered work",
      }));
    } finally {
      student.stu_ans = original;
    }
  });

  it("keeps both same-question answers independently editable after an Ask selection", async () => {
    const first = taskData.student_data.S001.stu_ans[0];
    first.answer_id = "answer-one";
    first.flag = ["answer_assignment_conflict"];
    taskData.student_data.S001.stu_ans.push({ ...first, answer_id: "answer-two", content: "Student answer two" });
    interpretFilterIntent.mockResolvedValue({ ...EMPTY_FILTER_INTENT, execution: {
      recognized: true, kind: "questions", explanation: "Selected question 1", data: { columns: ["q_id"], rows: [["Q1"]] },
      selection: { kind: "questions", ids: ["Q1"] }, chart: null,
    } });
    const user = userEvent.setup();
    const router = renderPage();
    const card = (id: string) => document.querySelector(`[data-question-id="${id}"]`) as HTMLElement;
    expect(card("answer-one")).toHaveTextContent("Student answer one");
    expect(card("answer-two")).toHaveTextContent("Student answer two");
    await user.type(screen.getByRole("textbox", { name: "Ask SmarTAI：当前学生的作答" }), "只看题号1{Enter}");
    await waitFor(() => expect(interpretFilterIntent).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(new URLSearchParams(router.state.location.search).get("ask_order")).toBe("1"));
    await waitFor(() => expect(screen.getByText("共 2 题 · 点击定位")).toBeInTheDocument());
    expect(card("answer-one")).toHaveTextContent("Student answer one");
    expect(card("answer-two")).toHaveTextContent("Student answer two");
    await user.click(within(card("answer-one")).getByRole("button", { name: "修改" }));
    await user.type(within(card("answer-one")).getByRole("textbox"), " first edit");
    await user.click(within(card("answer-two")).getByRole("button", { name: "修改" }));
    expect(within(card("answer-one")).getByRole("textbox")).toHaveValue("Student answer one first edit");
    expect(within(card("answer-two")).getByRole("textbox")).toHaveValue("Student answer two");
    await user.click(screen.getByRole("button", { name: "清空查询" }));
    expect(within(card("answer-one")).getByRole("textbox")).toHaveValue("Student answer one first edit");
    expect(within(card("answer-two")).getByRole("textbox")).toHaveValue("Student answer two");
    expect(mutations.answer).not.toHaveBeenCalled();
  });
  it("does not label an invalid confidence field as a low confidence score", () => {
    taskData.student_data.S001.stu_ans[0].flag = ["recognition_manual_pending", "recognition_invalid_fields:recognition_confidence"];
    renderPage();
    expect(screen.getByText("待核对：识别置信度")).toBeInTheDocument();
    expect(screen.queryByText("低置信", { exact: true })).not.toBeInTheDocument();
    expect(screen.queryByText(/recognition_invalid_fields/)).not.toBeInTheDocument();
  });
  it.each([false, true])("confirms metadata-only failures without changing verified content (editing=%s)", async editing => {
    const user = userEvent.setup();
    taskData.student_data.S001.stu_ans[0].flag = ["recognition_manual_pending", "recognition_failed", "recognition_invalid_fields:type", "recognition_metadata_review"];
    renderPage();
    expect(screen.queryByText("recognition_metadata_review")).not.toBeInTheDocument();
    expect(screen.queryByText("识别失败，请修正并确认")).not.toBeInTheDocument();
    expect(screen.getByText("待核对：题型")).toBeInTheDocument();
    if (editing) await user.click(screen.getByRole("button", { name: "修改" }));
    await user.click(screen.getByRole("button", { name: /第 1 题 · 待确认/ }));
    expect(mutations.answer).toHaveBeenCalledWith(expect.objectContaining({ qId: "Q1", reviewStatus: "confirmed" }));
    expect(mutations.answer.mock.calls[0][0].content).toBeUndefined();
    expect(mutations.answer.mock.calls[0][0].flag).toBeUndefined();
  });
  it.each([false, true])("uses individual confirmation for a pending blank (editing=%s), never bulk confirmation", async editing => {
    const user = userEvent.setup();
    taskData.student_data.S001.stu_ans[0].content = "";
    taskData.student_data.S001.stu_ans[0].flag = ["recognition_manual_pending", "recognition_paused"];
    renderPage();
    expect(screen.queryByRole("button", { name: "全部确认" })).not.toBeInTheDocument();
    expect(mutations.answer).not.toHaveBeenCalled();
    if (editing) {
      await user.click(screen.getByRole("button", { name: "修改" }));
      expect(screen.queryByRole("button", { name: "保存" })).not.toBeInTheDocument();
    }
    await user.click(screen.getByRole("button", { name: /第 1 题 · 待确认/ }));
    expect(mutations.answer).toHaveBeenCalledWith(expect.objectContaining({ content: "", reviewStatus: "confirmed",
      flag: ["recognition_manual_pending", "recognition_paused", "manual_blank_confirmed"] }));
  });
  it("keeps ordinary recognition advice beside confirmation without blocking continuation", async () => {
    Object.assign(taskData.student_data.S001.stu_ans[0], { flag: [], recognition_confidence: .4 });
    renderPage();
    const advice = await screen.findByText("作答识别置信度较低（0.4），建议对照原文件核对。");
    expect(within(advice.closest("header")!).getByRole("button", { name: /待确认/ })).toBeEnabled();
    expect(screen.queryByTitle(/置信度偏低，可选核对，可继续/)).not.toBeInTheDocument();
  });

  it("confirms a healthy question independently while another question still blocks the next stage", async () => {
    taskData.student_data.S001.stu_ans.push({ ...taskData.student_data.S001.stu_ans[0], q_id: "Q2", number: "2", content: "", flag: ["recognition_failed"] });
    const user = userEvent.setup();
    renderPage();
    await user.click(within(document.querySelector('[data-question-id="Q1"]') as HTMLElement).getByRole("button", { name: /待确认/ }));
    expect(mutations.answer).toHaveBeenCalledWith(expect.objectContaining({ qId: "Q1", reviewStatus: "confirmed" }));
    await user.click(screen.getByRole("button", { name: "进入批改设置" }));
    expect(await screen.findByRole("alertdialog")).toHaveTextContent("作答内容缺失");
  });
  it("only bulk-confirms eligible answers when another answer requires individual repair", async () => {
    const student = taskData.student_data.S001;
    student.stu_ans.push({ ...student.stu_ans[0], q_id: "Q2", number: "2", content: "", flag: ["recognition_failed"] });
    renderPage();
    await userEvent.click(screen.getByRole("button", { name: "全部确认" }));
    expect(await screen.findByRole("alertdialog")).toHaveTextContent("作答内容缺失");
    expect(mutations.answer).toHaveBeenCalledExactlyOnceWith({
      taskId: "task-1", studentId: "S001", qId: "Q1", expectedWorkflowRevision: 3, reviewStatus: "confirmed",
    });
    expect(mutations.identity).not.toHaveBeenCalled();
    expect(screen.queryByText("本学生身份与已有作答均已确认。")).toBeNull();
  });
  it("opens the editable identity form from the queue and confirms unchanged values", async () => {
    taskData.student_data.S001.identity_status = "needs_review";
    const user = userEvent.setup();
    renderPage("?identity=edit");
    expect(await screen.findByRole("textbox", { name: "学号" })).toHaveValue("S001");
    expect(screen.getByRole("textbox", { name: "姓名" })).toHaveValue("Lin");
    await user.click(screen.getByRole("button", { name: "确认身份 · 待确认" }));
    expect(mutations.identity).toHaveBeenCalledWith({ taskId: "task-1", currentStudentId: "S001", studentId: "S001", studentName: "Lin", expectedWorkflowRevision: 3 });
  });

  it("confirms an identity from the student page without opening its editor", async () => {
    taskData.student_data.S001.identity_status = "needs_review";
    const user = userEvent.setup();
    renderPage();
    expect(screen.queryByRole("textbox", { name: "学号" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "确认身份 · 待确认" }));
    expect(mutations.identity).toHaveBeenCalledTimes(1);
  });

  it("uses the same concrete blocking notes for individual and next-step answer dialogs", async () => {
    taskData.student_data.S001.stu_ans[0].flag = ["answer_assignment_conflict", "parse_failed", "authorship_uncertain"];
    const user = userEvent.setup();
    renderPage();
    expect(screen.queryByRole("button", { name: "全部确认" })).not.toBeInTheDocument();
    for (const name of [/1.*待确认/, /^进入批改设置$/]) {
      await user.click(screen.getByRole("button", { name }));
      const dialog = screen.getByRole("alertdialog");
      const rows = within(dialog).getAllByRole("listitem");
      expect(rows).toHaveLength(2);
      expect(rows[0]).toHaveTextContent("有多份作答");
      expect(rows[1]).toHaveTextContent("作答解析未完成");
      expect(dialog).not.toHaveTextContent(/笔迹|建议|请先修正本题识别结果|学生实际留白/);
      await user.click(within(dialog).getByRole("button", { name: "返回" }));
    }
    expect(mutations.answer).not.toHaveBeenCalled();
  });

  it("allows confirming recognized unflagged answers without editing their text", async () => {
    const user = userEvent.setup();
    renderPage();
    expect(screen.getAllByRole("button", { name: /1.*待确认/ })).toHaveLength(1);
    await user.click(screen.getByRole("button", { name: /1.*待确认/ }));
    expect(mutations.answer).toHaveBeenCalledWith({ taskId: "task-1", studentId: "S001", qId: "Q1", expectedWorkflowRevision: 3, reviewStatus: "confirmed" });
  });

  it("keeps an unsaved answer draft and directs bulk review back to the edit", async () => {
    const user = userEvent.setup();
    renderPage();
    await user.click(screen.getByRole("button", { name: "修改" }));
    const draft = document.querySelector("textarea")!;
    await user.type(draft, " corrected");
    await user.click(screen.getByRole("button", { name: "全部确认" }));
    expect(mutations.answer).not.toHaveBeenCalled();
    expect(draft).toHaveValue("Student answer one corrected");
    expect(screen.getByRole("status")).toHaveTextContent("请先保存正在修改的作答");
    let finish!: () => void;
    mutations.answer.mockImplementationOnce(() => new Promise(resolve => { finish = () => resolve({ workflow_revision: 4 }); }));
    const saveConfirmation = screen.getByRole("button", { name: "保存" });
    expect(screen.queryByRole("button", { name: /answerReviewSaveNext/ })).not.toBeInTheDocument();
    expect(document.querySelector('[data-question-id="Q1"]')?.querySelectorAll('button[aria-label*="确认"]')).toHaveLength(1);
    await user.click(saveConfirmation);
    await user.click(screen.getByRole("button", { name: "进入批改设置" }));
    const dialog = screen.getByRole("alertdialog", { name: "暂时无法进入下一步" });
    const link = within(dialog).getByRole("link", { name: "Lin · 第 1 题 · 正在保存作答" });
    expect(link).toHaveAttribute("href", "/tasks/task-1/students/S001?question=Q1#answer-save-Q1");
    expect(document.getElementById("answer-save-Q1")).toContainElement(draft);
    await act(async () => finish());
    expect(dialog).not.toBeInTheDocument();

    expect(mutations.answer.mock.calls[0][0]).not.toHaveProperty("reviewStatus");
    expect(mutations.answer).toHaveBeenCalledWith(expect.objectContaining({ content: "Student answer one corrected" }));
  });
});

describe("StudentAnswerReviewPage source preview", () => {
  it("switches between the PDF and both source files inside the open preview", async () => {
    const originals = [studentSource, ...["Q4.py", "Q5.py"].map(name => ({
      ...studentSource, source_id: name, file_id: name, display_name: name, mime_type: "text/plain", preview_kind: "text",
    }))];
    taskData.student_data.S001.source_choices = originals.map(s => ({ source_id: s.source_id!, filename: s.display_name }));
    sourcePreviewApi.getTaskSourceFiles.mockResolvedValue({ task_id: "task-1", workflow_revision: 3,
      submission_sources: Object.fromEntries(originals.map(s => [s.source_id, s])) });
    sourcePreviewApi.loadSourcePreviewFile.mockImplementation(async (_task, s) =>
      s.preview_kind === "text" ? { text: async () => `# ${s.display_name}\nprint('<example>')` } : new Blob(["pdf"]));
    const user = userEvent.setup();
    renderPage();
    await user.click(screen.getByRole("button", { name: "查看原文件" }));
    const panel = within(await screen.findByTestId("source-preview-panel"));
    const selector = panel.getByRole("combobox", { name: "选择原文件" });
    expect(await panel.findByTitle("原文件 · S001-calculus.pdf")).toBeVisible();
    for (const name of ["Q4.py", "Q5.py"]) {
      await user.selectOptions(selector, name);
      const pre = await panel.findByLabelText(name);
      await waitFor(() => expect(pre.querySelector('code[data-language="python"] span')).toBeVisible());
      expect(pre.textContent).toBe(`# ${name}\nprint('<example>')`);
    }
    await user.selectOptions(selector, studentSource.source_id!);
    expect(await panel.findByTitle("原文件 · S001-calculus.pdf")).toBeVisible();
  });

  it("maps the student by source_id and keeps an unsaved answer draft", async () => {
    const user = userEvent.setup();
    renderPage();

    expect(await screen.findByText("Student answer one")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "修改" }));
    const draft = document.querySelector("textarea");
    expect(draft).not.toBeNull();
    await user.clear(draft!);
    await user.type(draft!, "Unsaved corrected answer");

    const openButton = screen.getByRole("button", { name: "查看原文件" });
    await user.click(openButton);

    const panel = await screen.findByTestId("source-preview-panel");
    expect(screen.getByRole("separator", { name: "拖动调整原文件与识别内容宽度" })).toHaveAttribute("aria-valuenow", "50");
    await waitFor(() => expect(sourcePreviewApi.getTaskSourceFiles).toHaveBeenCalledWith("task-1", 3));
    await waitFor(() => expect(sourcePreviewApi.loadSourcePreviewFile).toHaveBeenCalledWith("task-1", studentSource));
    expect(await within(panel).findByTitle("原文件 · S001-calculus.pdf")).toHaveAttribute("data", "blob:student-source");
    expect(draft).toHaveValue("Unsaved corrected answer");

    await user.click(within(panel).getByRole("button", { name: "关闭对照" }));
    expect(screen.queryByTestId("source-preview-panel")).not.toBeInTheDocument();
    expect(draft).toHaveValue("Unsaved corrected answer");
    expect(openButton).toHaveFocus();
    await waitFor(() => expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:student-source"));
  });
});
