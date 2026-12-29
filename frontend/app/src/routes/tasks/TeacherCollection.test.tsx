import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { CollectionRoute } from "./TeacherCollection";

const send = vi.hoisted(() => vi.fn());
vi.mock("@/api/hooks/tasks", async actual => ({ ...await actual<typeof import("@/api/hooks/tasks")>(), useTask: () => ({ data: { collection: {} } }) }));
vi.mock("@/api/hooks/gradingSetup", () => ({ useGradingSetup: () => ({}) }));
vi.mock("@/components/new-task/NewTaskStepper", () => ({ NewTaskStepper: () => null }));
vi.mock("@/i18n/I18nProvider", () => ({ useI18n: () => ({ locale: "zh-CN", t: (key: string) => key }) }));
vi.mock("@/api/client", async importOriginal => ({
  ...await importOriginal<typeof import("@/api/client")>(),
  postJSON: send,
  getJSON: async () => {
    const answer = { q_id: "q1", content: "Answer", flag: [], review_status: "confirmed" };
    const row = { uploaded: 1, revision: 3, answers: [answer], results: [], number: "001" };
    return {
      task: { id: "sample", name: "作业一", code: "SAMPLE", hard_due: 4102444800 },
      questions: [{ q_id: "q1", number: "1" }],
      rows: [
        { ...row, name: "甲", id: "a", guest: true, confirmed: true },
        { ...row, name: "己", id: "f", needs_confirmation: true },
        { ...row, name: "乙", id: "b", uploaded: null, answers: [] },
        { ...row, name: "庚", id: "g", recognition: "running", answers: [] },
        { ...row, name: "丙", id: "c", grading: "running" },
        { ...row, name: "辛", id: "h", revision: 4, grading: "failed" },
        { ...row, name: "壬", id: "i", revision: 5, grading: "partial_failed", results: [{ q_id: "q1", score: null, max_score: 10 }] },
        { ...row, name: "癸", id: "j", grading: "partial_failed", results: [{ q_id: "q1", score: null, teacher_score: 0, max_score: 10 }] },
        { ...row, name: "丁", id: "d", answers: [{ q_id: "q1", content: "", flag: ["recognition_failed"] }] },
        { ...row, name: "戊", id: "e", grading: "completed", results: [{ q_id: "q1", score: 8, max_score: 10 }] },
      ],
    };
  },
}));

afterEach(() => vi.restoreAllMocks());

function openMatrix(step: 4 | 6) {
  render(<QueryClientProvider client={new QueryClient()}>
    <MemoryRouter initialEntries={["/tasks/sample/review"]}>
      <Routes><Route path="/tasks/:taskId/review" element={<CollectionRoute step={step}>旧流程</CollectionRoute>} /></Routes>
    </MemoryRouter>
  </QueryClientProvider>);
}

it.each([4, 6] as const)("reserves inert question cells while a student is not ready at step %i", async step => {
  openMatrix(step);
  const table = await screen.findByRole("table");
  expect(table).toHaveTextContent(step === 4 ? "提交状态" : "批改状态");
  expect(table).not.toHaveTextContent("总分");
  for (const name of step === 4 ? ["乙", "庚"] : ["乙", "庚", "己", "丙", "甲(旁听)"]) {
    const row = screen.getByText(name).closest("tr")!;
    expect(row.querySelector('[role="img"]')).toHaveTextContent("−");
    expect(row.querySelector("a,button")).toBeNull();
  }
});

it("lets the teacher grade ready work before closing, excluding missing, blocked and started work", async () => {
  const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValueOnce(true);
  send.mockResolvedValue({ queued: ["a"], blocked: ["d"] });
  openMatrix(6);
  const start = await screen.findByRole("button", { name: "批改剩余作答" });
  expect(screen.getByText("甲(旁听)")).toBeVisible();
  expect(screen.getByText("待确认提交")).toBeVisible();
  expect(screen.getByText("乙").closest("tr")?.querySelector("a")).toBeNull();
  expect(screen.getByText("戊").closest("tr")?.querySelector("a[href*=\"row=e\"][href*=\"focus=q1\"]")).toBeVisible();
  fireEvent.click(start);
  expect(confirm).toHaveBeenCalledWith(expect.stringContaining("锁定并批改 1 份"));
  expect(send).not.toHaveBeenCalled();
  fireEvent.click(start);
  await waitFor(() => expect(send).toHaveBeenCalledWith("/tasks/sample/collection/grade", { a: 3 }));
  expect(send).toHaveBeenCalledTimes(1);
});

it("retries only failed grades, bound to the displayed revisions and explicit cost confirmation", async () => {
  const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValueOnce(true);
  send.mockClear().mockResolvedValue({ queued: ["h", "i"], blocked: [] });
  openMatrix(6);
  const retry = await screen.findByRole("button", { name: "重试失败项" });
  fireEvent.click(retry);
  expect(confirm).toHaveBeenCalledWith(expect.stringMatching(/费用|计费/));
  expect(send).not.toHaveBeenCalled();
  fireEvent.click(retry);
  await waitFor(() => expect(send).toHaveBeenCalledWith("/tasks/sample/collection/retry",
    { revisions: { h: 4, i: 5 }, acknowledge_cost: true }));
  expect(send).toHaveBeenCalledTimes(1);
});
