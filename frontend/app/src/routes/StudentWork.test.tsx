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

function openWork(step: string, extraQuestions: object[] = [], row: Record<string, unknown> = {}) {
  const id = "example";
  const root = "/tasks/student-work/" + id;
  vi.mocked(getJSON).mockImplementation(async path => {
    if (path === root + "/files") return [];
    if (path !== root) throw Error("Unexpected teacher request");
    return {
      revision: 7, task: { id, name: "作业一", tags: [] },
      questions: [{ q_id: "q1", number: "1", stem: "试写一个排序函数", type: "programming", max_score: 10,
        material_presence: { answer: true, tests: true, rubric: true }, criterion: "" }, ...extraQuestions],
      rows: [{ id: "self", number: "001", name: "同学甲", uploaded: 1, revision: 2, locked: true,
        can_edit: false, grading: "completed", raw_total: 8, total: 8, cap: 10, recognition: "completed",
        answers: [{ q_id: "q1", content: "return sorted(a)", flag: [], review_status: "confirmed" }],
        results: [{ q_id: "q1", max_score: 10, score: 8, provisional_score: 6, teacher_score: 8, teacher_comment: "请补充复杂度", review_status: "confirmed", expert_results: [] }], ...row }],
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
    const assessment = within(screen.getByRole("region", { name: "教师终评" }));
    expect(assessment.getByText("请补充复杂度")).toBeVisible();
    expect(assessment.getByText("8 / 10")).toBeVisible();
    expect(assessment.queryByRole("textbox")).toBeNull();
    expect(screen.getByText("6 / 10")).toBeVisible();
  }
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
