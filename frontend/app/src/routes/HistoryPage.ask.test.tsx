import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { createMemoryRouter, MemoryRouter, RouterProvider } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { I18nProvider } from "@/i18n/I18nProvider";
import type { HistoryInterpretation, TaskLite } from "@/types";
import { HistoryPage } from "./HistoryPage";

const mocks = vi.hoisted(() => ({ history: vi.fn(), interpret: vi.fn(), state: vi.fn(), lookup: vi.fn(), allTasks: vi.fn() }));
vi.mock("@/api/tasks", () => ({ getTaskState: mocks.state, listTaskHistory: mocks.lookup, listTasks: mocks.allTasks }));
vi.mock("@/components/history/HistoryTagPopover", () => ({ HistoryTagPopover: () => null }));
vi.mock("@/components/knowledge-base/KnowledgeActivityPanel", () => ({ KnowledgeActivityPanel: () => <div>教材进度测试面板</div> }));
vi.mock("@/api/hooks", () => ({
  useTaskHistory: mocks.history,
  useTags: () => ({ data: [] }),
  useDeleteTask: () => ({ isPending: false }),
  useInterpretTaskHistoryQuery: () => ({ mutateAsync: mocks.interpret, isPending: false, reset: vi.fn() }),
}));

const queryClients: QueryClient[] = [];
function mount(initial = "/history") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  queryClients.push(client);
  render(<QueryClientProvider client={client}><I18nProvider><MemoryRouter initialEntries={[initial]}><HistoryPage /></MemoryRouter></I18nProvider></QueryClientProvider>);
  return client;
}
afterEach(() => { queryClients.splice(0).forEach(client => client.clear()); vi.useRealTimers(); });
function ask(value = "还有什么没有批完") {
  fireEvent.change(screen.getByRole("textbox", { name: "SmarTAI 智能筛选任务" }), { target: { value } });
  fireEvent.click(screen.getByRole("button", { name: "Ask SmarTAI" }));
}
const interpretation: HistoryInterpretation = {
  filters: { unfinished: true }, sort: "updated_desc", conditions: [], ambiguities: [],
  explanation: "只显示尚未完成的任务。", source: "llm",
};

describe("Current task Ask SmarTAI", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.lookup.mockResolvedValue({ items: [], total: 0 });
    mocks.state.mockReset().mockImplementation(async (taskId: string) => ({ task_id: taskId, status: "grading" }));
    window.localStorage.removeItem("smartai_locale");
    mocks.history.mockReturnValue({ data: { items: [], total: 0 }, isLoading: false, isFetching: false, error: null });
  });

  it("opens textbook history from its URL without loading grading tasks, and preserves grading filters", () => {
    mount("/history?view=knowledge&sort=name_asc");
    expect(screen.getByText("教材进度测试面板")).toBeInTheDocument();
    expect(mocks.history).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("tab", { name: "作业批改" }));
    expect(mocks.history).toHaveBeenLastCalledWith(expect.objectContaining({ sort: "name_asc" }), true);
    fireEvent.click(screen.getByRole("tab", { name: "教材识别" }));
    expect(screen.getByText("教材进度测试面板")).toBeInTheDocument();
  });

  it("loads saved progress for paused tasks returned by an intelligent search", async () => {
    const task = { task_id: "paused", name: "Paused batch", status: "grading_paused", workflow_revision: 3,
      owner_id: "teacher", problem_count: 7, student_count: 31, kb_docs: {}, kb_doc_count: 0,
      created_at: 1, updated_at: 1, progress_percent: null, eta_seconds: null } as TaskLite;
    mocks.state.mockResolvedValue({ ...task, progress_percent: 44 });
    mocks.interpret.mockResolvedValue({ ...interpretation, execution: {
      recognized: true, kind: "tasks", explanation: "", data: { columns: [], rows: [] },
      selection: { kind: "tasks", ids: [task.task_id] }, tasks: [task], chart: null,
    } });
    mount(); ask();
    expect(await screen.findByText("44%")).toBeVisible();
    expect(mocks.state).toHaveBeenCalledWith(task.task_id);
    expect(screen.getByText("批改暂停")).toBeVisible();
  });

  it("routes a refreshed failure using the job IDs from the same workflow snapshot", async () => {
    const task: TaskLite = { task_id: "active", name: "Active batch", status: "extracting_problems", workflow_revision: 3,
      owner_id: "teacher", problem_count: 0, student_count: 0, kb_docs: {}, kb_doc_count: 0,
      created_at: 1, updated_at: 1, extract_job_id: "questions" };
    mocks.interpret.mockResolvedValue({ ...interpretation, execution: {
      recognized: true, kind: "tasks", explanation: "", data: { columns: [], rows: [] },
      selection: { kind: "tasks", ids: [task.task_id] }, tasks: [task], chart: null,
    } });
    mocks.state.mockResolvedValue({ ...task, status: "error", workflow_revision: 4,
      parse_job_id: "responses", last_failed_job_id: "responses", progress_percent: 55 });
    mount(); ask();
    expect(await screen.findByText("55%")).toBeVisible();
    expect(screen.getByRole("link", { name: task.name })).toHaveAttribute("href", "/tasks/active/submissions/progress");
  });

  it("opens saved drafts directly and navigates all three tabs by keyboard without losing grading filters", () => {
    mount("/history?view=drafts&sort=name_asc");
    const drafts = screen.getByRole("tab", { name: "暂存草稿" });
    expect(drafts).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("region", { name: "暂存草稿" })).toBeInTheDocument();
    expect(mocks.history).not.toHaveBeenCalled();
    fireEvent.keyDown(drafts, { key: "ArrowLeft" });
    expect(screen.getByRole("tab", { name: "教材识别" })).toHaveFocus();
    expect(screen.getByText("教材进度测试面板")).toBeInTheDocument();
    fireEvent.keyDown(screen.getByRole("tab", { name: "教材识别" }), { key: "Home" });
    expect(screen.getByRole("tab", { name: "作业批改" })).toHaveFocus();
    expect(mocks.history).toHaveBeenLastCalledWith(expect.objectContaining({ sort: "name_asc" }), true);
    fireEvent.keyDown(screen.getByRole("tab", { name: "作业批改" }), { key: "End" });
    expect(screen.getByRole("tab", { name: "暂存草稿" })).toHaveFocus();
    expect(screen.getByRole("tabpanel")).toHaveAttribute("aria-labelledby", "drafts-history-tab");
  });

  it("applies the semantic interpretation without showing internal explanation", async () => {
    mocks.interpret.mockResolvedValue(interpretation);
    mount();
    ask();
    await waitFor(() => expect(mocks.history).toHaveBeenLastCalledWith(expect.objectContaining({ unfinished: true }), true));
    expect(screen.queryByText(interpretation.explanation)).not.toBeInTheDocument();
    expect(mocks.interpret).toHaveBeenCalledExactlyOnceWith("还有什么没有批完");
    await waitFor(() => expect(mocks.history).toHaveBeenLastCalledWith(expect.objectContaining({ unfinished: true }), true));
  });

  it("finds a name outside the first page without a model and retains linked filters", async () => {
    mocks.lookup.mockResolvedValue({ items: [{ name: "第一页" }], total: 35 });
    mocks.allTasks.mockResolvedValue({ last: { name: "第三十五份作业" } });
    mount("/history?attention=true");
    ask("三十五");
    await waitFor(() => expect(mocks.history).toHaveBeenLastCalledWith(expect.objectContaining({ q: "三十五", needs_attention: true }), true));
    expect(mocks.interpret).not.toHaveBeenCalled();
  });

  it("lets a teacher distinguish a task, course and tag with the same name", async () => {
    mocks.lookup.mockResolvedValue({ items: [{ name: "期中作业" }], total: 1, available_facets: {
      courses: [{ id: "C1", name: "期中讲评" }], tags: [{ id: "T1", name: "期中" }],
    } });
    mount();
    ask("期中");
    expect(await screen.findByRole("button", { name: "任务 · 期中" })).toBeVisible();
    expect(screen.getByRole("button", { name: "课程 · 期中讲评" })).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "标签 · 期中" }));
    await waitFor(() => expect(mocks.history).toHaveBeenLastCalledWith(expect.objectContaining({ tag_ids: ["T1"] }), true));
    expect(mocks.interpret).not.toHaveBeenCalled();
  });

  it("does not send a model request after an in-flight keyword lookup was cleared", async () => {
    let finish!: (value: unknown) => void;
    mocks.lookup.mockReturnValue(new Promise(resolve => { finish = resolve; }));
    mount();
    ask();
    fireEvent.click(screen.getByRole("button", { name: "清空查询" }));
    await act(async () => finish({ items: [], total: 0 }));
    expect(mocks.interpret).not.toHaveBeenCalled();
    expect(screen.getByRole("textbox")).toHaveValue("");
  });

  it("offers a deliberate literal lookup when the model is unavailable", async () => {
    mocks.interpret.mockRejectedValue(new Error("provider unavailable"));
    mount();
    ask("试卷 Z");
    fireEvent.click(await screen.findByRole("button", { name: "按任务名称查找这段文字" }));
    expect(mocks.history).toHaveBeenLastCalledWith(expect.objectContaining({ q: "试卷 Z" }), true);
    expect(screen.queryByText(/暂时无法分析这个问题/)).not.toBeInTheDocument();
  });

  it("clears filters opened from a link using only the cross inside the empty search field", () => {
    mount("/history?attention=true");
    expect(screen.getByRole("textbox")).toHaveValue("");
    expect(screen.queryByRole("button", { name: "清空筛选" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "清空查询" }));
    expect(mocks.history).toHaveBeenLastCalledWith(expect.not.objectContaining({ needs_attention: true }), true);
    expect(screen.queryByRole("button", { name: "清空查询" })).not.toBeInTheDocument();
  });

  it.each([["course=C1", "线性代数"], ["tags=T1", "期中"]])("restores the keyword from %s and replaces it on the next name search", async (params, label) => {
    const data = { items: [{ name: "矩阵练习" }], total: 1, available_facets: {
      courses: [{ id: "C1", name: "线性代数" }], tags: [{ id: "T1", name: "期中" }],
    } };
    mocks.history.mockReturnValue({ data });
    mocks.lookup.mockResolvedValue(data);
    mount(`/history?${params}&attention=true`);
    expect(screen.getByRole("textbox")).toHaveValue(label);
    ask("矩阵");
    await waitFor(() => expect(mocks.history).toHaveBeenLastCalledWith(
      { page: 1, page_size: 25, sort: "updated_desc", q: "矩阵", needs_attention: true }, true));
  });

  it("shows all linked course and tag names alongside an independent search term, even with no matches", () => {
    mocks.history.mockReturnValue({ data: { items: [], total: 0, available_facets: {
      courses: [{ id: "C1", name: "线性代数" }], tags: [{ id: "T1", name: "期中" }, { id: "T2", name: "补交" }],
    } } });
    mount("/history?q=矩阵&course=C1&tags=T1,T2");
    expect(screen.getByRole("textbox")).toHaveValue("矩阵");
    for (const label of ["线性代数", "期中", "补交"]) expect(screen.getByText(label, { exact: false })).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "清空查询" }));
    expect(screen.queryByText(/线性代数/)).not.toBeInTheDocument();
    expect(mocks.history).toHaveBeenLastCalledWith({ page: 1, page_size: 25, sort: "updated_desc" }, true);
  });

  it("applies only the new course while the cleared tag URL is still in flight", async () => {
    mocks.lookup.mockResolvedValue({ items: [], total: 0, available_facets: {
      courses: [{ id: "algebra", name: "线性代数" }], tags: [{ id: "midterm", name: "期中" }],
    } });
    let holdClear = false;
    let release!: () => void;
    const clearing = new Promise<void>(resolve => { release = resolve; });
    const router = createMemoryRouter([{ path: "/history", element: <HistoryPage />, hydrateFallbackElement: null, loader: async ({ request }) => {
      const params = new URL(request.url).searchParams;
      if (holdClear && !params.has("tags") && !params.has("course")) await clearing;
      return null;
    } }], { initialEntries: ["/history"] });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    queryClients.push(client);
    try {
      render(<QueryClientProvider client={client}><I18nProvider><RouterProvider router={router} /></I18nProvider></QueryClientProvider>);
      const input = await screen.findByRole("textbox");
      ask("期中");
      await waitFor(() => expect(router.state.location.search).toContain("tags=midterm"));
      fireEvent.submit(input.closest("form")!);
      fireEvent.submit(input.closest("form")!);
      holdClear = true;
      fireEvent.click(screen.getByRole("button", { name: "清空查询" }));
      expect(router.state.location.search).toContain("tags=midterm");
      ask("线性代数");
      await waitFor(() => expect(router.state.location.search).toContain("course=algebra"));
      expect(new URLSearchParams(router.state.location.search).has("tags")).toBe(false);
      // Router state is published before React commits the corresponding query.
      await waitFor(() => expect(mocks.history).toHaveBeenLastCalledWith({ page: 1, page_size: 25, sort: "updated_desc", course_id: "algebra" }, true));
    } finally {
      release();
      router.dispose();
    }
  });

  it("keeps a newer search when the clear navigation finishes during its model request", async () => {
    let releaseClear!: () => void;
    const clearing = new Promise<void>(resolve => { releaseClear = resolve; });
    let finishAsk!: (result: HistoryInterpretation) => void;
    mocks.interpret.mockReturnValue(new Promise(resolve => { finishAsk = resolve; }));
    const router = createMemoryRouter([{ path: "/history", element: <HistoryPage />, hydrateFallbackElement: null,
      loader: ({ request }) => new URL(request.url).searchParams.has("tags") ? null : clearing,
    }], { initialEntries: ["/history?tags=midterm"] });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    queryClients.push(client);
    try {
      render(<QueryClientProvider client={client}><I18nProvider><RouterProvider router={router} /></I18nProvider></QueryClientProvider>);
      fireEvent.click(await screen.findByRole("button", { name: "清空查询" }));
      ask();
      await waitFor(() => expect(mocks.interpret).toHaveBeenCalledTimes(1));
      await act(async () => releaseClear());
      expect(new URLSearchParams(router.state.location.search).has("tags")).toBe(false);
      await act(async () => finishAsk(interpretation));
      await waitFor(() => expect(mocks.history).toHaveBeenLastCalledWith(
        expect.objectContaining({ unfinished: true }), true));
    } finally {
      releaseClear();
      router.dispose();
    }
  });

  it("sorts task history on the server and reverses a second header click", async () => {
    mount();
    fireEvent.click(screen.getByRole("button", { name: "任务，当前未排序；点击升序" }));
    await waitFor(() => expect(mocks.history).toHaveBeenLastCalledWith(expect.objectContaining({ sort: "name_asc" }), true));
    fireEvent.click(screen.getByRole("button", { name: "任务，当前升序；点击降序" }));
    await waitFor(() => expect(mocks.history).toHaveBeenLastCalledWith(expect.objectContaining({ sort: "name_desc" }), true));
    expect(screen.queryByRole("combobox", { name: "排序" })).not.toBeInTheDocument();
  });

  it("does not replace a user's cleared filter when an older model response arrives", async () => {
    let finish!: (value: HistoryInterpretation) => void;
    mocks.interpret.mockReturnValue(new Promise<HistoryInterpretation>((resolve) => { finish = resolve; }));
    mount();
    ask();
    await waitFor(() => expect(mocks.interpret).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByRole("button", { name: "清空查询" }));
    await act(async () => finish(interpretation));
    expect(screen.queryByText(interpretation.explanation)).not.toBeInTheDocument();
    expect(mocks.history).toHaveBeenLastCalledWith(expect.not.objectContaining({ unfinished: true }), true);
  });

  it("clearing Ask restores default sorting instead of earlier manual filters", async () => {
    mocks.interpret.mockResolvedValue(interpretation);
    mount("/history?sort=name_desc&page=2&status=grading");
    ask();
    await waitFor(() => expect(mocks.history).toHaveBeenLastCalledWith(expect.objectContaining({ unfinished: true }), true));
    fireEvent.change(screen.getByRole("textbox", { name: "SmarTAI 智能筛选任务" }), { target: { value: "" } });
    await waitFor(() => expect(mocks.history).toHaveBeenLastCalledWith(expect.objectContaining({ sort: "updated_desc", page: 1 }), true));
    expect(mocks.history).toHaveBeenLastCalledWith(expect.not.objectContaining({ unfinished: true }), true);
    expect(mocks.history).toHaveBeenLastCalledWith(expect.not.objectContaining({ status: "grading" }), true);
  });

  it.each([["进度", "progress"], ["预计剩余", "eta"]])("sorts %s on the server, reverses and resets pagination", async (label, key) => {
    mocks.history.mockReturnValue({ data: { items: [], total: 70 }, isLoading: false, error: null });
    mount("/history?page=2");
    fireEvent.click(screen.getByRole("button", { name: new RegExp(`^${label}，`) }));
    await waitFor(() => expect(mocks.history).toHaveBeenLastCalledWith(expect.objectContaining({ sort: `${key}_asc`, page: 1 }), true));
    expect(screen.getByRole("columnheader", { name: label })).toHaveAttribute("aria-sort", "ascending");
    fireEvent.click(screen.getByRole("button", { name: new RegExp(`^${label}，`) }));
    await waitFor(() => expect(mocks.history).toHaveBeenLastCalledWith(expect.objectContaining({ sort: `${key}_desc`, page: 1 }), true));
    expect(screen.getByRole("columnheader", { name: label })).toHaveAttribute("aria-sort", "descending");
  });

  it("sorts all Ask-selected tasks by numeric progress and ETA before pagination, with unknown values last", async () => {
    const tasks: TaskLite[] = Array.from({ length: 30 }, (_, i) => ({
      task_id: `task-${i + 1}`, name: `Task ${i + 1}`, owner_id: "owner", status: "grading",
      workflow_revision: 1, problem_count: 4, student_count: 1, kb_docs: {}, kb_doc_count: 0,
      created_at: 1, updated_at: 1, progress_percent: i + 1, eta_seconds: (30 - i) * 60,
    }));
    tasks.push({ ...tasks[0], task_id: "unknown", name: "Unknown", progress_percent: null, eta_seconds: null });
    mocks.interpret.mockResolvedValue({ ...interpretation, execution: {
      recognized: true, kind: "tasks", explanation: "任务查询完成", data: { columns: [], rows: [] },
      selection: { kind: "tasks", ids: tasks.map(task => task.task_id) }, tasks, chart: null,
    } });
    mount(); ask();
    await screen.findByRole("link", { name: "Task 1" });
    const names = () => within(screen.getByRole("table")).getAllByRole("row").slice(1)
      .map(row => within(row).getAllByRole("link")[0].textContent);
    fireEvent.click(screen.getByRole("button", { name: /^进度，/ }));
    expect(names()).toEqual(tasks.slice(0, 25).map(task => task.name));
    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    expect(names()).toEqual(["Task 26", "Task 27", "Task 28", "Task 29", "Task 30", "Unknown"]);
    fireEvent.click(screen.getByRole("button", { name: /^进度，/ }));
    expect(names()[0]).toBe("Task 30");
    expect(names()).toHaveLength(25);
    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    expect(names()).toEqual(["Task 5", "Task 4", "Task 3", "Task 2", "Task 1", "Unknown"]);
    fireEvent.click(screen.getByRole("button", { name: /^预计剩余，/ }));
    expect(names()[0]).toBe("Task 30");
    expect(screen.getByText("约 1 分钟")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /^预计剩余，/ }));
    expect(names()[0]).toBe("Task 1");
    expect(screen.getByText("约 30 分钟")).toBeInTheDocument();
    expect(tasks[0].task_id).toBe("task-1");
  });

  it("refreshes all selected active tasks before sorting, stops completed polling, and retains failed snapshots", async () => {
    vi.useFakeTimers();
    const tasks: TaskLite[] = Array.from({ length: 30 }, (_, i) => ({
      task_id: `task-${i + 1}`, name: `Task ${i + 1}`, owner_id: "owner", status: "grading",
      workflow_revision: 1, problem_count: 4, student_count: 1, kb_docs: {}, kb_doc_count: 0,
      created_at: 1, updated_at: 1,
      progress_percent: i + 1, eta_seconds: (30 - i) * 60,
    }));
    tasks.push({ ...tasks[0], task_id: "completed", name: "Completed", status: "finalized", progress_percent: 100, eta_seconds: 0 });
    const states = new Map(tasks.map(task => [task.task_id, { ...task }]));
    mocks.state.mockImplementation(async (taskId: string) => {
      if (taskId === "task-2") throw new Error("Temporary state failure");
      return states.get(taskId);
    });
    mocks.interpret.mockResolvedValue({ ...interpretation, execution: {
      recognized: true, kind: "tasks", explanation: "任务查询完成", data: { columns: [], rows: [] },
      selection: { kind: "tasks", ids: tasks.map(task => task.task_id) }, tasks, chart: null,
    } });
    const client = mount(); ask();
    await act(async () => { await vi.advanceTimersByTimeAsync(5); });
    fireEvent.click(screen.getByRole("button", { name: /^进度，/ }));
    const rows = () => within(screen.getByRole("table")).getAllByRole("row").slice(1);
    const names = () => rows().map(row => within(row).getAllByRole("link")[0].textContent);
    expect(names()[0]).toBe("Task 1");
    expect(names()).not.toContain("Task 30");
    expect(mocks.state).toHaveBeenCalledWith("task-30");
    expect(mocks.state).not.toHaveBeenCalledWith("completed");
    expect(within(rows()[1]).getByText("2%")).toBeInTheDocument();

    states.set("task-30", { ...tasks[29], progress_percent: 0, eta_seconds: 5 });
    states.set("task-1", { ...tasks[0], status: "graded", progress_percent: 100, eta_seconds: 0 });
    await act(async () => { await vi.advanceTimersByTimeAsync(3_010); });
    expect(names()[0]).toBe("Task 30");
    expect(within(rows()[0]).getByText("0%")).toBeInTheDocument();
    expect(within(rows()[0]).getByText("约 5 秒")).toBeInTheDocument();
    expect(client.getQueryData(["tasks", "state", "task-1"])).toMatchObject({ status: "graded" });
    const completedCalls = mocks.state.mock.calls.filter(([id]) => id === "task-1").length;
    await act(async () => { await vi.advanceTimersByTimeAsync(3_010); });
    expect(mocks.state.mock.calls.filter(([id]) => id === "task-1")).toHaveLength(completedCalls);

    const callsBeforeClear = mocks.state.mock.calls.length;
    fireEvent.click(screen.getByRole("button", { name: "清空查询" }));
    await act(async () => { await vi.advanceTimersByTimeAsync(3_010); });
    expect(mocks.state).toHaveBeenCalledTimes(callsBeforeClear);
    expect(tasks[0].status).toBe("grading");
    expect(tasks[29].progress_percent).toBe(30);
  });
});
