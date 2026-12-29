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
        { ...row, name: "丙", id: "c", grading: "running" },
        { ...row, name: "丁", id: "d", answers: [{ q_id: "q1", content: "", flag: ["recognition_failed"] }] },
        { ...row, name: "戊", id: "e", grading: "completed", results: [{ q_id: "q1", score: 8, max_score: 10 }] },
      ],
    };
  },
}));

afterEach(() => vi.restoreAllMocks());

it("lets the teacher grade ready work before closing, excluding missing, blocked and started work", async () => {
  const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValueOnce(true);
  send.mockResolvedValue({ queued: ["a"], blocked: ["d"] });
  render(<QueryClientProvider client={new QueryClient()}>
    <MemoryRouter initialEntries={["/tasks/sample/review"]}>
      <Routes><Route path="/tasks/:taskId/review" element={<CollectionRoute step={6}>旧流程</CollectionRoute>} /></Routes>
    </MemoryRouter>
  </QueryClientProvider>);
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
