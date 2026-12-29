import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";
import { getJSON, postJSON, putJSON } from "@/api/client";
import { I18nProvider } from "@/i18n/I18nProvider";
import { StudentWork } from "./StudentWork";

vi.mock("@/api/client", async actual => ({
  ...await actual<typeof import("@/api/client")>(), getJSON: vi.fn(), postJSON: vi.fn(), putJSON: vi.fn(),
}));

beforeEach(() => { vi.clearAllMocks(); });

it("keeps the selected class while verifying identity, then waits for explicit confirmation", async () => {
  const head = { name: "作业一", course_name: "算法", tags: [], code: "ABC123" };
  vi.mocked(getJSON).mockImplementation(async path => path === "/auth/student-identity"
    ? { real_name: null, student_number: null } : []);
  vi.mocked(postJSON).mockResolvedValue(head);
  vi.mocked(putJSON).mockImplementation(async (_, body) => body);
  render(<QueryClientProvider client={new QueryClient()}>
    <I18nProvider><MemoryRouter initialEntries={["/student"]}><StudentWork /></MemoryRouter></I18nProvider>
  </QueryClientProvider>);
  fireEvent.change(screen.getByLabelText("输入作业码"), { target: { value: head.code } });
  fireEvent.click(screen.getByText("识别作业码"));
  const confirm = await screen.findByText("确认课程");
  const dialog = document.querySelector("dialog")!;
  dialog.showModal = () => dialog.setAttribute("open", "");
  dialog.close = () => dialog.removeAttribute("open");
  await waitFor(() => expect(confirm).toBeEnabled());
  fireEvent.click(confirm);
  expect(await screen.findByRole("dialog", { name: "请先完成实名认证" })).toBeVisible();
  fireEvent.click(screen.getByText("去实名"));
  expect(screen.getByText("确认保存")).toBeDisabled();
  fireEvent.change(screen.getByLabelText("姓名"), { target: { value: "同学甲" } });
  fireEvent.change(screen.getByLabelText("学号"), { target: { value: "00123" } });
  fireEvent.click(screen.getByRole("checkbox"));
  fireEvent.click(screen.getByText("确认保存"));
  await waitFor(() => expect(dialog).not.toHaveAttribute("open"));
  expect(putJSON).toHaveBeenCalledWith("/auth/student-identity", { real_name: "同学甲", student_number: "00123" });
  expect(postJSON).toHaveBeenCalledTimes(1);
  expect(screen.getByText(head.name)).toBeVisible();
  fireEvent.click(confirm);
  await waitFor(() => expect(postJSON).toHaveBeenLastCalledWith("/tasks/student-work/join", { code: head.code }));
});

function openWork(step: string, extraQuestions: object[] = [], row: Record<string, unknown> = {}, evidence: Record<string, unknown> = {}, allowStudentGrading = false) {
  const id = "example";
  const root = "/tasks/student-work/" + id;
  vi.mocked(getJSON).mockImplementation(async path => {
    if (path === root + "/files") return [];
    if (path in evidence) return evidence[path];
    if (path !== root) throw Error("Unexpected teacher request");
    return {
      revision: 7, task: { id, name: "作业一", tags: [], allow_student_grading: allowStudentGrading },
      questions: [{ q_id: "q1", number: "1", stem: "试写一个排序函数", type: "programming", max_score: 10,
        material_presence: { answer: true, tests: true, rubric: true }, criterion: "" }, ...extraQuestions],
      rows: [{ id: "self", number: "001", name: "同学甲", uploaded: 1, revision: 2, locked: true,
        can_edit: false, grading: "completed", raw_total: 8, total: 8, cap: 10, recognition: "completed",
        answers: [{ q_id: "q1", content: "return sorted(a)", flag: [], review_status: "confirmed" }],
        results: [{ q_id: "q1", max_score: 10, score: 8, provisional_score: 6, teacher_score: 8, teacher_comment: "请补充复杂度", review_status: "confirmed", expert_results: [], review_criterion: "批改后可见的细则" }], ...row }],
    };
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}>
    <I18nProvider><MemoryRouter initialEntries={["/student?task=" + id + "&step=" + step]}>
      <StudentWork />
    </MemoryRouter></I18nProvider>
  </QueryClientProvider>);
  return client;
}

it("uses the question matrix and sidebar with availability only, no hidden material or teacher requests", async () => {
  openWork("questions");
  const matrix = await screen.findByRole("table");
  for (const column of ["题号", "题型", "满分", "题目", "标答", "评分标准", "测试样例", "审核提示"]) {
    expect(within(matrix).getByText(column)).toBeVisible();
  }
  expect(document.querySelector('nav [aria-current="step"]')).toHaveAccessibleName("查看题目");
  expect(within(matrix).getByText("状态正常")).toBeVisible();
  expect(screen.getByPlaceholderText("输入题号或题目关键词")).toBeVisible();
  fireEvent.click(within(matrix).getByRole("link"));
  expect(await screen.findByRole("complementary", { name: "题目导航" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: /查看题目原文件/ })).toBeInTheDocument();
  expect(screen.queryByText(/标答|参考代码|本题满分与评分标准/)).toBeNull();
  expect(screen.queryByText("批改后可见的细则")).toBeNull();
  expect(screen.getByPlaceholderText("输入题号或题目关键词")).toBeVisible();
  expect(screen.queryByRole("button", { name: /确认|修改/ })).toBeNull();
  expect(vi.mocked(getJSON).mock.calls.every(([path]) => path.startsWith("/tasks/student-work/"))).toBe(true);
});

it("matches visible question text locally without querying teacher analytics", async () => {
  openWork("questions&q=排序函数", [{ q_id: "q2", number: "2", stem: "求极限", type: "math", max_score: 20 }]);
  const matrix = await screen.findByRole("table");
  expect(matrix).toHaveTextContent("编程题");
  expect(within(matrix).getAllByRole("link")).toHaveLength(1);
  expect(screen.queryByText(/查询尚未应用|未能理解查询条件/)).toBeNull();
  expect(vi.mocked(getJSON).mock.calls.every(([path]) => path.startsWith("/tasks/student-work/"))).toBe(true);
});

it.each(["answers", "results"])("uses the full %s detail with read-only personal controls after grading", async step => {
  openWork(step + "&row=self");
  expect(await screen.findByRole("complementary", { name: "题目导航" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /修改|全部确认|保存并确认/ })).toBeNull();
  expect(screen.queryByText("查看结果分析")).toBeNull();
  expect(screen.queryByText(/左右切学生/)).toBeNull();
  if (step === "results") {
    expect(screen.getByText("批改后可见的细则")).toBeVisible();
    const assessment = within(screen.getByRole("region", { name: "教师终评" }));
    expect(assessment.getByText("请补充复杂度")).toBeVisible();
    expect(assessment.getByText("8 / 10")).toBeVisible();
    expect(assessment.queryByRole("textbox")).toBeNull();
    expect(screen.getByText("6 / 10")).toBeVisible();
  }
});

it("opens expert feedback, hidden cases and references only through the student's own result", async () => {
  const path = "/tasks/student-work/example/result/own";
  const citation = { citation_id: "kb:c1", chunk_id: "c1", content_version: "v1", source_sha256: "abc", original_name: "讲义.xyz" };
  const expert = { score: 6, max_score: 10, confidence: 0.97, steps: [{ step_no: 1, desc: "评分步骤一", score: 6, is_correct: true }] };
  openWork("results&row=self", [], { results: [{
    q_id: "q1", result_id: "own", programming_judge_available: true, max_score: 10, score: 6,
    review_criterion: "排序正确得分", primary_provider_id: "two", expert_results: [
      { ...expert, provider: "专家甲", provider_id: "one", comment: "甲的评语", knowledge_citations: [citation] },
      { ...expert, provider: "专家乙", provider_id: "two", comment: "乙的评语" },
    ],
  }] }, {
    [path + "/programming-cases"]: { programming_judge: { total_count: 1, cases: [{
      case_number: 1, visibility: "hidden", input: "3 1 2", expected: "1 2 3", actual: "1 3 2", verdict: "WA",
    }] } },
    [path + "/citations/c1"]: { ...citation, content: "引用原文" },
  });
  expect(await screen.findByText("隐藏测试")).toBeVisible();
  expect(screen.getByText("1 2 3")).toBeVisible();
  expect(screen.getByText("乙的评语")).toBeVisible();
  expect(screen.getByText("排序正确得分")).toBeVisible();
  fireEvent.click(screen.getByText("查看各专家批改结果"));
  expect(screen.getByText("甲的评语")).toBeVisible();
  fireEvent.click(screen.getByText("讲义.xyz"));
  expect(await screen.findByText("引用原文")).toBeVisible();
  expect(vi.mocked(getJSON).mock.calls.every(([url]) => url.startsWith("/tasks/student-work/example"))).toBe(true);
  expect(screen.getByRole("region", { name: "教师终评" }).querySelector("input, textarea, [contenteditable=true]")).toBeNull();
});

it.each([
  ["upload", { recognition: "pending", grading: null, answers: [], results: [] }, "answers"],
  ["answers", { recognition: "running", grading: null, answers: [], results: [] }, "answers"],
  ["answers", { grading: "queued", results: [] }, "results"],
  ["results", { grading: "running", results: [] }, "results"],
] as const)("waits on %s for %j before showing %s", async (step, progress, destination) => {
  const row: Record<string, unknown> = { ...progress };
  const client = openWork(step, [], row);
  expect((await screen.findAllByRole("progressbar")).length).toBeGreaterThan(0);
  expect(screen.queryByRole("table")).toBeNull();
  for (const key of Object.keys(progress)) delete row[key];
  if (destination === "answers") row.grading = null;
  await client.invalidateQueries({ queryKey: ["student-work", "example"] });
  const table = await screen.findByRole("table");
  expect(table).not.toHaveTextContent(/提交状态|批改状态|总分/);
  expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent(destination === "answers" ? "作答校对总览" : "批改结果");
  expect(screen.queryByRole("progressbar")).toBeNull();
  expect(vi.mocked(getJSON).mock.calls.every(([path]) => path.startsWith("/tasks/student-work/"))).toBe(true);
});

it.each([false, true])("uses only the teacher-authorized grading action (self grading %s)", async allow => {
  const row = { locked: false, can_edit: true, grading: null as string | null, confirmed: false, results: [] };
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
  vi.mocked(postJSON).mockImplementation(async () => {
    if (allow) row.grading = "queued";
    else row.confirmed = true;
    return {};
  });
  openWork("answers", [], row, {}, allow);
  fireEvent.click(await screen.findByRole("button", { name: allow ? "确认并开始批改" : "确认提交" }));
  confirm.mockRestore();
  await waitFor(() => expect(postJSON).toHaveBeenCalledWith("/tasks/student-work/example/" + (allow ? "grade" : "confirm"), { revision: 2 }));
  expect(postJSON).toHaveBeenCalledTimes(1);
  if (allow) {
    expect(await screen.findByRole("heading", { name: "排队中" })).toBeVisible();
  } else {
    expect(await screen.findByRole("heading", { name: "等待教师统一批改" })).toBeVisible();
    expect(screen.queryByText("确认并开始批改")).toBeNull();
    fireEvent.click(screen.getByRole("link", { name: "返回修改" }));
    expect(await screen.findByRole("link", { name: "查看提交状态" })).toBeVisible();
  }
});

it("keeps a locked submission read-only while waiting for the teacher", async () => {
  openWork("results", [], { confirmed: true, grading: null, results: [] });
  expect(await screen.findByRole("link", { name: "查看已提交作答" })).toBeVisible();
  expect(screen.queryByText("返回修改")).toBeNull();
});

it("shows a late cap only in the detail without reducing individual scores", async () => {
  openWork("results&row=self", [], { late: true, total: 7, cap: 7 });
  expect(await screen.findByText("迟交")).toBeVisible();
  expect(screen.getByText("总分")).toHaveTextContent("8 / 10");
  expect(screen.getByText("实际得分")).toHaveTextContent("7 / 10");
  expect(screen.getByText("8 / 10", { selector: "span" })).toBeVisible();
});

it("edits the Markdown and LaTeX source of a formatted answer", async () => {
  const content = String.raw`**Bound** $n \ge n_0$, $\frac{a}{b} \le C$`;
  openWork("answers&row=self", [], { locked: false, can_edit: true, grading: null, results: [],
    answers: [{ q_id: "q1", content, flag: [], review_status: "pending" }] });
  expect(await screen.findByText("Bound", { selector: "strong" })).toBeVisible();
  expect(document.querySelector(".katex .mfrac")).not.toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "修改" }));
  expect(screen.getByDisplayValue(content)).toBeVisible();
});
