import "fake-indexeddb/auto";
import { DraftActions, DraftLeaveProvider } from "@/hooks/useDraftLeave";
import { PageDraftSession } from "@/hooks/useDraftProtection";
import { clearPageDrafts, readPageDraft, objectDraftCodec } from "@/lib/pageDraftStore";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createMemoryRouter, Outlet, RouterProvider } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ReviewOverviewPage } from "./ReviewOverviewPage";
import { ReviewDetailPage } from "./ReviewDetailPage";

const state = vi.hoisted(() => ({
  locale: "en-US",
  primaryProviderId: undefined as string | undefined,
  task: { task_id: "T1", name: "Review", status: "graded", workflow_revision: 5, problem_data: {}, student_data: {}, grading_job_id: null as string | null, last_failed_job_id: null as string | null },
  result: { results: [] as unknown[] } as { results: unknown[]; grading_run_status?: string; primary_provider_id?: string },
  finalization: { remaining_review_count: 0, ready_for_confirmation: true, workflow_revision: 5 },
  retry: vi.fn(), bulk: vi.fn(), update: vi.fn(), generate: vi.fn(), refetch: vi.fn(),
}));
vi.mock("@/api/hooks/gradingSetup", () => ({
  useGradingSetup: () => ({ data: { grading_setup: { primary_provider_id: state.primaryProviderId } } }),
}));
vi.mock("@/api/hooks/tasks", () => ({
  useStartGrading: () => ({ mutateAsync: state.retry }),
  useTask: () => ({ data: state.task, refetch: state.refetch }),
  useTaskResult: () => ({ data: state.result, refetch: state.refetch }),
  useTeacherComments: () => ({ data: { comments: {} }, refetch: state.refetch }),
  useTaskFinalization: () => ({ data: state.finalization, refetch: state.refetch }),
  useGenerateTaskResultArtifacts: () => ({ mutate: state.generate }),
  useUpdateCorrectionReview: () => ({ mutateAsync: state.update }),
}));
vi.mock("@/hooks/useConfirmResultReviews", () => ({
  useConfirmResultReviews: () => ({ mutateAsync: state.bulk, progress: { completed: 1, total: 2 } }),
}));
vi.mock("@/components/new-task/NewTaskStepper", () => ({
  NewTaskStepper: ({ onLockedStepActivate }: { onLockedStepActivate: () => void }) => <button onClick={onLockedStepActivate}>Locked results</button>,
}));
vi.mock("@/components/tasks/AskQueryBar", () => ({ TaskQueryBar: () => null }));
vi.mock("@/hooks/useTaskFilterIntent", () => ({ useTaskFilterIntent: () => ({ intent: null, cancel: vi.fn() }) }));
vi.mock("@/components/tasks/ResultQuestionQuery", () => ({
  ResultQuestionQuery: () => null,
  useResultQuestionFilter: ({ questions }: { questions: unknown[] }) => ({ filter: {}, visibleQuestions: questions }),
}));
vi.mock("@/components/knowledge-base/KnowledgeCitationPreview", () => ({ KnowledgeCitationPreview: ({ citation }: { citation: { citation_id: string } }) => <span>{citation.citation_id}</span> }));
vi.mock("@/i18n/I18nProvider", () => ({ useI18n: () => ({ locale: state.locale, t: (key: string) => key }) }));
function correction(qId: string, patch = {}) {
  return { q_id: qId, type: "calculation", score: 7, provisional_score: 7, max_score: 10, confidence: 0.4,
    comment: "AI note", steps: [], expert_results: [], requires_human_review: false, review_status: "confirmed", ...patch };
}
function show(detail = false, suffix = "") {
  const router = createMemoryRouter([{ element: <DraftLeaveProvider><Outlet /><DraftActions /></DraftLeaveProvider>, children: [
    { path: "/tasks/:taskId/review", element: <ReviewOverviewPage /> },
    { path: "/tasks/:taskId/review/:studentId/:questionId", element: <ReviewDetailPage /> },
    { path: "/tasks/:taskId/grading/progress", element: <div>Grading recovery progress</div> },
    { path: "/tasks/:taskId/results", element: <div>Current results page</div> },
  ] }], { initialEntries: [`/tasks/T1/review${detail ? "/S1/Q1" : suffix}`] });
  render(<PageDraftSession ownerId="review-teacher"><RouterProvider router={router} /></PageDraftSession>);
  return router;
}
beforeEach(async () => {
  state.locale = "en-US";
  state.primaryProviderId = undefined;
  await clearPageDrafts();
  state.task.status = "graded";
  state.task.grading_job_id = null;
  state.task.last_failed_job_id = null;
  vi.clearAllMocks();
  state.result.grading_run_status = undefined;
  state.result.primary_provider_id = undefined;
  state.result.results = [{ student_id: "S1", student_name: "Sample", corrections: [correction("Q1"), correction("Q2", { score: 0, provisional_score: 0, teacher_comment: "Keep this" })] }];
  state.finalization = { remaining_review_count: 0, ready_for_confirmation: true, workflow_revision: 5 };
  state.bulk.mockResolvedValue(7);
  state.update.mockImplementation(async (input) => ({ workflow_revision: input.expected_workflow_revision + 1,
    correction: correction(input.qId, { teacher_score: input.teacher_score, teacher_comment: input.teacher_comment }) }));
  vi.stubGlobal("scrollTo", vi.fn());
  HTMLElement.prototype.scrollIntoView = vi.fn();
});
describe("one-click grading review", () => {
  it("shows the current saved score and comment when an earlier receipt arrives late", async () => {
    const newer = correction("Q1", { teacher_score: 9, teacher_comment: "Newer confirmed comment" });
    state.update.mockImplementationOnce(async () => {
      state.result = { results: [{ student_id: "S1", corrections: [newer] }] };
      return { workflow_revision: 6, correction: correction("Q1", { teacher_score: 8, teacher_comment: "Earlier" }) };
    });
    show(true);
    const score = screen.getByRole("textbox", { name: "Q1 final score" });
    fireEvent.change(score, { target: { value: "8" } });
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(score).toHaveValue("9"));
    expect(screen.getByDisplayValue("Newer confirmed comment")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
  });

  it.each(["zh-CN", "en-US"])("keeps review instructions outside final expert feedback (%s)", async locale => {
    state.locale = locale;
    const zh = locale === "zh-CN";
    const note = zh ? "请核对各专家的评分和依据。" : "Check each expert’s score and reasoning.";
    const alternative = zh ? "解题思路与标答不同，按另解标准评分。" : "Different approach from the reference; scored using the alternative rubric.";
    const experts = ["a", "b"].map((provider, index) => ({ provider, provider_id: provider, score: 10, max_score: 10,
      confidence: .95, comment: index ? alternative : "Final reference scoring.",
      steps: [{ step_no: 1, desc: `Final scored step ${provider}`, score: 10, is_correct: true }] }));
    state.result.results = [{ student_id: "S1", corrections: [correction("Q1", { score: 10, provisional_score: 10,
      confidence: .95, review_status: "pending", review_reasons: ["math_method_review_incomplete"], expert_results: experts })] }];
    show(true);
    const card = document.querySelector('[data-question-id="Q1"]')!;
    const result = within(card as HTMLElement).getByRole("region", { name: zh ? "SmarTAI 批改结果" : "SmarTAI Grading Result" });
    expect(within(card as HTMLElement).getByText(note)).toBeVisible();
    expect(result).not.toHaveTextContent(note);
    expect(result).not.toHaveTextContent(/重判|改判|联合复核|reassess|joint review/i);
    expect(result).not.toHaveTextContent(zh ? "待复核" : "pending review");
    await userEvent.click(within(result).getByText(zh ? "查看各专家批改结果" : "View Expert Grading Details"));
    await userEvent.click(within(result).getByRole("tab", { name: /^b$/ }));
    expect(within(result).getByRole("tabpanel")).toHaveTextContent(alternative);
    expect(within(result).getByRole("tabpanel")).toHaveTextContent("Final scored step b");
    expect(within(result).getByRole("tabpanel")).not.toHaveTextContent("Final scored step a");
  });
  it.each(["zh-CN", "en-US"])("keeps partial completion, low confidence and every math concern visible (%s)", locale => {
    state.locale = locale;
    state.result.results = [{ student_id: "S1", corrections: [correction("Q1", {
      review_status: "pending", review_reasons: ["math_expert_disagreement", "math_verification_conflict", "math_proof_concern", "math_model_review"],
      expert_results: [
        { provider: "valid", score: 7, max_score: 10, confidence: .4, comment: "", steps: [] },
        { provider: "failed", score: 0, max_score: 10, confidence: 0, comment: "", steps: [], error_kind: "parse_failed" },
      ],
    })] }];
    show();
    const queue = screen.getByRole("region", { name: locale === "en-US" ? "Review queue" : "待复核队列" });
    const expected = locale === "en-US"
      ? ["Some experts did not finish", "low confidence (0.4)", "Verification evidence still needs checking.", "Key reasoning evidence needs checking."]
      : ["部分专家未完成", "置信度较低（0.4）", "核验结果与评分依据待核对。", "关键推理依据待核对。"];
    for (const label of expected) expect(queue).toHaveTextContent(label);
    expect(queue).not.toHaveTextContent(locale === "en-US" ? "Expert disagreement; review suggested." : "专家分歧，建议复核。");
    expect(queue).not.toHaveTextContent(locale === "en-US" ? "The model suggests human review." : "模型建议人工复核。");
    expect(state.update).not.toHaveBeenCalled();
    expect(state.bulk).not.toHaveBeenCalled();
  });

  it.each([false, true])("keeps small disagreement only beside the question in detail (detail=%s)", detail => {
    state.result.results = [{ student_id: "S1", corrections: [correction("Q1", {
      confidence: .95, review_status: "pending", review_reasons: ["math_expert_disagreement"],
      expert_results: [10, 9.34].map(score => ({ provider: "expert", score, max_score: 10, confidence: .95, comment: "", steps: [] })),
    })] }];
    show(detail);
    const label = "Expert disagreement; review suggested.";
    if (detail) expect(screen.getByText(label, { exact: true })).toBeVisible();
    else expect(screen.getByRole("region", { name: "Review queue" })).not.toHaveTextContent(label);
  });

  it.each([false, true])("shows a 10-versus-6 review signal without requiring confirmation (detail=%s)", async detail => {
    state.result.results = [{ student_id: "S1", corrections: [correction("Q1", {
      review_status: "pending", expert_results: [10, 6].map(score => ({ provider: "expert", score, max_score: 10, confidence: .95, comment: "", steps: [] })),
    })] }];
    show(detail);
    if (!detail) expect(within(screen.getByRole("region", { name: "Review queue" })).getByRole("link")).toHaveTextContent(/disagreement/i);
    await userEvent.click(screen.getByRole("button", { name: "View Results & Analysis" }));
    expect(screen.getByText("Current results page")).toBeInTheDocument();
    expect(state.update).not.toHaveBeenCalled();
    expect(state.bulk).not.toHaveBeenCalled();
  });

  it.each([false, true])("allows results without confirming extremely low confidence (detail=%s)", async detail => {
    state.result.results = [{ student_id: "S1", corrections: [correction("Q1", { confidence: 0.2499, review_status: "pending" })] }];
    show(detail);
    await userEvent.click(screen.getByRole("button", { name: "View Results & Analysis" }));
    expect(screen.getByText("Current results page")).toBeInTheDocument();
    expect(state.update).not.toHaveBeenCalled(); expect(state.bulk).not.toHaveBeenCalled();
  });

  it.each([0.25, 0.5999, 0.60])("allows results navigation at confidence %s without forced confirmation", async confidence => {
    state.result.results = [{ student_id: "S1", corrections: [correction("Q1", { confidence, review_status: "pending" })] }];
    show();
    expect(screen.getByText("Low-confidence responses").closest("section")).toHaveTextContent(confidence < 0.6 ? "1" : "0");
    expect(within(screen.getByRole("region", { name: "Review queue" })).queryAllByRole("link")).toHaveLength(confidence < 0.6 ? 1 : 0);
    await userEvent.click(screen.getByRole("button", { name: "View Results & Analysis" }));
    expect(await screen.findByText("Current results page")).toBeVisible();
    expect(state.bulk).not.toHaveBeenCalled();
    expect(state.update).not.toHaveBeenCalled();
  });

  it.each([0.25, 0.5999, 0.60])("shows optional confidence text only beside detail confirmation at %s", confidence => {
    state.result.results = [{ student_id: "S1", corrections: [correction("Q1", { confidence, review_status: "pending" })] }];
    show(true);
    const hint = screen.queryByText(`Low confidence (${confidence}). Review suggested.`);
    if (confidence < 0.60) {
      expect(hint?.closest("ul")).toHaveClass("text-[11px]");
      expect(hint?.closest("header")).toContainElement(screen.getByRole("button", { name: /Q1.*Confirm review/ }));
    } else expect(hint).not.toBeInTheDocument();
  });

  it.each(["zh-CN", "en-US"])("keeps disputed AI evidence and matching teacher defaults visible in %s", async locale => {
    state.locale = locale;
    const experts = [7, 10].map((score, index) => ({ provider: `expert-${index}`, score, max_score: 10, confidence: index ? 0.99 : 0.95,
      comment: `Expert rationale ${index}`, steps: [{ step_no: 1, desc: `Expert reasoning ${index}`, score, is_correct: true }] }));
    state.result.results = [{ student_id: "S1", corrections: [
      correction("Q1", { score: 8.53, provisional_score: 8.53, expert_results: experts, comment: "Spread-only rationale" }),
      correction("Q2", { score: null, provisional_score: 8.53, expert_results: experts, comment: "Flagged rationale", requires_human_review: true,
        review_reasons: ["high_indecisiveness", "low_confidence"], review_status: "pending", confidence: 0.4,
        steps: [{ step_no: 1, desc: "Combined reasoning", score: 8.53, is_correct: true }] }),
    ] }];
    show(true);
    for (const id of ["Q1", "Q2"]) {
      const card = within(document.querySelector(`[data-question-id="${id}"]`) as HTMLElement);
      const result = card.getByRole("region", { name: locale === "zh-CN" ? "SmarTAI 批改结果" : "SmarTAI Grading Result" });
      expect(result).toHaveTextContent("8.5 / 10");
      expect(card.getByRole("textbox", { name: `${id} ${locale === "zh-CN" ? "最终得分" : "final score"}` })).toHaveValue("8.5");
      expect(result).toHaveTextContent("Expert rationale 0");
      expect(result).not.toHaveTextContent(id === "Q1" ? "Spread-only rationale" : "Flagged rationale");
      await userEvent.click(card.getByText(locale === "zh-CN" ? "查看各专家批改结果" : "View Expert Grading Details"));
      expect(within(card.getByRole("tabpanel")).getByText("Expert rationale 0")).toBeVisible();
      expect(card.queryByText("Expert reasoning 1")).not.toBeInTheDocument();
      await userEvent.click(card.getByRole("tab", { name: "expert-1" }));
      expect(within(card.getByRole("tabpanel")).getByText("Expert reasoning 1")).toBeVisible();
    }
    expect(screen.queryByText("Combined reasoning")).not.toBeInTheDocument();
    expect(screen.queryByText(/已隐藏|details are hidden/)).not.toBeInTheDocument();
    expect(state.update).not.toHaveBeenCalled();
  });

  it("keeps the completed run's primary model after setup changes and switches only with a new result", async () => {
    state.primaryProviderId = "A";
    state.result.primary_provider_id = "A";
    const originalCorrection = correction("Q1", { expert_results: [
      { provider_id: "B", provider: "Model B", score: 4, max_score: 10, confidence: 1, comment: "B comment", steps: [{ step_no: 1, desc: "B step", score: 4, is_correct: false }] },
      { provider_id: "A", provider: "Model A", score: 10, max_score: 10, confidence: 1, comment: "A comment", steps: [{ step_no: 1, desc: "A step", score: 10, is_correct: true }] },
    ] });
    state.result.results = [{ student_id: "S1", corrections: [originalCorrection] }];
    const originalResults = JSON.stringify(state.result.results);
    const router = show(true);
    const expectPrimary = (name: string) => {
      const result = screen.getByRole("region", { name: "SmarTAI Grading Result" });
      expect(within(result).getAllByText(`${name} comment`)[0]).toBeVisible();
      expect(within(result).getAllByText(`${name} step`)[0]).toBeVisible();
      expect(result).toHaveTextContent("7 / 10");
    };
    expectPrimary("A");
    await act(() => router.navigate("/tasks/T1/results"));
    state.primaryProviderId = "B";
    await act(() => router.navigate("/tasks/T1/review/S1/Q1"));
    expectPrimary("A");
    expect(JSON.stringify(state.result.results)).toBe(originalResults);
    expect(state.retry).not.toHaveBeenCalled();
    expect(state.update).not.toHaveBeenCalled();
    await act(() => router.navigate("/tasks/T1/results"));
    state.result = { ...state.result, primary_provider_id: "B" };
    await act(() => router.navigate("/tasks/T1/review/S1/Q1"));
    expectPrimary("B");
    await act(() => router.navigate("/tasks/T1/results"));
    state.result.results = [{ student_id: "S1", corrections: [{ ...originalCorrection, primary_provider_id: "A" }] }];
    await act(() => router.navigate("/tasks/T1/review/S1/Q1"));
    expectPrimary("A");
  });

  it("uses the frozen primary model rather than the first result and keeps compact scores outside the disclosure", async () => {
    state.primaryProviderId = "first";
    state.result.primary_provider_id = "second";
    const experts = ["first", "second", "third", "fourth"].map((provider_id, index) => ({
      provider_id, provider: `model-${index}`, score: index + 2, max_score: 10, confidence: 0.9,
      comment: `Original ${provider_id} comment`, steps: [0, 0, 1, index + 1].map((score, step) => ({ step_no: step + 1, desc: `${provider_id} step ${step + 1}`, score, is_correct: score > 0 })),
    }));
    state.result.results = [{ student_id: "S1", corrections: [correction("Q1", { expert_results: experts, comment: "Repeated aggregate", steps: [{ step_no: 1, desc: "Repeated aggregate step", score: 7, is_correct: true }] })] }];
    show(true);
    const result = screen.getByRole("region", { name: "SmarTAI Grading Result" });
    expect(within(result).getByText("model-1（3/10, [0,0,1,2], conf=0.90）")).toBeVisible();
    expect(within(result).getByText("Original second comment")).toBeVisible();
    expect(within(result).getByText("second step 4")).toBeVisible();
    expect(within(result).queryByText("Repeated aggregate")).not.toBeInTheDocument();
    expect(within(result).queryByText("Repeated aggregate step")).not.toBeInTheDocument();
    const scores = result.querySelectorAll("dl")[1];
    expect(scores.children).toHaveLength(4);
    expect(scores.children[0]).toHaveTextContent("model-02/10[0,0,1,1]");
    expect(scores.children[1]).toHaveTextContent("model-13/10[0,0,1,2]");
    expect(within(result).queryByText("Original first comment")).not.toBeVisible();
    expect(result).toHaveTextContent("7 / 10");
    await userEvent.click(within(result).getByText("View Expert Grading Details"));
    const tabs = within(result).getAllByRole("tab");
    expect(tabs).toHaveLength(4);
    await userEvent.click(tabs[0]);
    await userEvent.keyboard("{ArrowRight}");
    expect(tabs[1]).toHaveFocus();
    expect(tabs[1]).toHaveAttribute("aria-selected", "true");
    expect(within(within(result).getByRole("tabpanel")).getByText("Original second comment")).toBeVisible();
    await userEvent.keyboard("{End}");
    expect(tabs[3]).toHaveFocus();
    await userEvent.keyboard("{ArrowRight}");
    expect(tabs[0]).toHaveFocus();
    await userEvent.keyboard("{ArrowLeft}");
    expect(tabs[3]).toHaveFocus();
    await userEvent.keyboard("{Home}");
    expect(tabs[0]).toHaveFocus();
    expect(state.update).not.toHaveBeenCalled();
  });

  it("shows ordered test awards inside a single programming scoring step", () => {
    const testPoints = [0.4, 0, 0.4, 0.4, 0.4, 0, 0, 0.4, 0.4, 0.4];
    const steps = [
      { step_no: 1, part_id: "p1", desc: "Code criterion", score: 5, is_correct: false },
      { step_no: 2, part_id: "p1", desc: "Tests passed 7/10. Failed cases 2, 6, 7.", score: 2.8, is_correct: false,
        awards: testPoints.map((points, index) => ({ item_id: `case-${index + 1}`, desc: `Case ${index + 1}`, points, is_correct: points > 0 })) },
    ];
    const expert = { provider: "programming-model", score: 7.8, max_score: 10, confidence: 0.9, steps, comment: "",
      programming_evidence: { contract: "smartai.programming_evidence", execution_status: "executed", score_status: "final" } };
    state.result.results = [{ student_id: "S1", corrections: [correction("Q1", {
      type: "programming", score: 7.8, provisional_score: 7.8, expert_results: [expert], steps,
    })] }];
    show(true);
    const result = screen.getByRole("region", { name: "SmarTAI Grading Result" });
    expect(result).toHaveTextContent("[5,[0.4,0,0.4,0.4,0.4,0,0,0.4,0.4,0.4]]");
    expect(within(within(result).getAllByRole("list")[0]).getByText("Tests passed 7/10. Failed cases 2, 6, 7.")).toBeVisible();
  });

  it("falls back to a valid model when the primary failed and preserves its failure in the model tab", async () => {
    state.result.primary_provider_id = "failed";
    state.result.results = [{ student_id: "S1", corrections: [correction("Q1", { expert_results: [
      { provider_id: "failed", provider: "failed", score: 0, max_score: 10, confidence: 0, error_kind: "transient_llm", comment: "Original failure", steps: [] },
      { provider_id: "good", provider: "good", score: 0, max_score: 10, confidence: 0.9, comment: "Valid zero grade", steps: [] },
    ] })] }];
    show(true);
    const result = screen.getByRole("region", { name: "SmarTAI Grading Result" });
    expect(within(result).getByText("Valid zero grade")).toBeVisible();
    expect(result.querySelectorAll("dl")[1].children[0]).toHaveTextContent("failed--/10");
    expect(result.querySelectorAll("dl")[1].children[1]).toHaveTextContent("good0/10");
    await userEvent.click(within(result).getByText("View Expert Grading Details"));
    expect(within(result).getByRole("tabpanel")).toHaveTextContent("Network error or timeout · No valid score; excluded from synthesis");
    expect(within(within(result).getByRole("tabpanel")).getByText("Original failure")).toBeVisible();
  });

  it.each([0, 1, 2])("omits the extra score cards for %s results from at most one model", count => {
    state.result.results = [{ student_id: "S1", corrections: [correction("Q1", { expert_results: Array.from({ length: count }, (_, i) => ({
      provider_id: "single", provider: `model#sample${i + 1}`, score: 7, max_score: 10, confidence: 1, comment: "Single model", steps: [],
    })) })] }];
    show(true);
    const result = screen.getByRole("region", { name: "SmarTAI Grading Result" });
    expect(result.querySelectorAll("dl")).toHaveLength(1);
    if (!count) expect(within(result).getByText("AI note")).toBeVisible();
  });

  it("distinguishes a retrieved source from verified support before expanding", () => {
    state.result.results = [{ student_id: "S1", corrections: [correction("Q1", { expert_results: [{
      provider: "first", score: 7, max_score: 10, confidence: 1, comment: "first", steps: [],
      knowledge_citations: [{ citation_id: "first-reference", coverage_complete: true }],
    }] })] }];
    show(true);
    expect(screen.getByText(/check whether the sources support the grade/)).toBeVisible();
    expect(screen.queryByText(/Some retrieved material needs checking/)).not.toBeInTheDocument();
  });

  it("keeps retrieval references with their own model when switching tabs", async () => {
    state.result.results = [{ student_id: "S1", corrections: [correction("Q1", { expert_results: ["first", "second"].map(provider => ({
      provider, score: 7, max_score: 10, confidence: .9, comment: provider, steps: [], knowledge_citations: [{ citation_id: `${provider}-reference`, coverage_complete: provider === "first" }],
    })) })] }];
    show(true);
    expect(screen.getByText(/Some retrieved material needs checking/)).toBeVisible();
    await userEvent.click(screen.getByText("View Expert Grading Details"));
    expect(within(screen.getByRole("tabpanel")).getByText("first-reference")).toBeVisible();
    await userEvent.click(screen.getByRole("tab", { name: "second" }));
    expect(screen.queryByText("first-reference")).not.toBeInTheDocument();
    expect(within(screen.getByRole("tabpanel")).getByText("second-reference")).toBeVisible();
    expect(screen.getByText("Retrieved references (not verified support)")).toBeVisible();
  });

  it.each([
    ["operation_cancelled", "Manually stopped before completion"],
    ["quota_exhausted", "Quota exhausted · No valid score; excluded from synthesis"],
    ["general", "Model error · No valid score; excluded from synthesis"],
  ])("preserves %s feedback without fabricating a grade", async (error_kind, feedback) => {
    state.result.results = [{ student_id: "S1", corrections: [correction("Q1", { score: null, provisional_score: null, synthesis_method: "all_failed", expert_results: [
      { provider: "failed-model", score: 0, max_score: 10, confidence: 0, error_kind, comment: "Original failure details", steps: [] },
    ] })] }];
    show(true);
    const result = screen.getByRole("region", { name: "SmarTAI Grading Result" });
    expect(result).toHaveTextContent("No valid score");
    expect(within(result).getByText("AI note")).toBeVisible();
    await userEvent.click(within(result).getByText("View Expert Grading Details"));
    expect(within(result).getByRole("tabpanel")).toHaveTextContent(feedback);
    expect(within(result).getByRole("tabpanel")).not.toHaveTextContent("0/10");
  });

  it.each([
    ["zh-CN", "未评分。测试服务未能完成运行，请稍后重试失败项。", "SmarTAI 批改结果", "查看各专家批改结果", "无有效分数"],
    ["en-US", "Ungraded. The test service could not finish running the tests. Retry the failed items.", "SmarTAI Grading Result", "View Expert Grading Details", "No valid score"],
  ])("shows the programming failure without blaming the model or showing a zero (%s)", async (locale, message, heading, expand, noScore) => {
    state.locale = locale;
    state.result.results = [{ student_id: "S1", corrections: [correction("Q1", { score: null, provisional_score: null,
      comment: message, synthesis_method: "all_failed", expert_results: [{ provider: "expert", score: 0, max_score: 10,
        confidence: 0, steps: [], error_kind: "programming_execution_unavailable", comment: message,
        programming_evidence: { contract: "smartai.programming_evidence", execution_status: "not_executed", score_status: "unavailable" } }],
    })] }];
    show(true);
    const result = screen.getByRole("region", { name: heading });
    expect(result).toHaveTextContent(noScore);
    await userEvent.click(within(result).getByText(expand));
    const details = within(result).getByRole("tabpanel");
    expect(details).toHaveTextContent(message);
    expect(details).not.toHaveTextContent(/模型出错|Model error|0\/10|programming_execution_unavailable/);
  });

  it("shows a full-credit boundary note in yellow and a disputed deduction in red", async () => {
    state.locale = "zh-CN";
    state.result.results = [{student_id: "S1", corrections: [
      correction("Q1", {type: "programming", confidence: .95, score: 10, provisional_score: 10, review_reasons: ["programming_extra_boundary"]}),
      correction("Q2", {score: 8, provisional_score: 8, review_reasons: ["programming_extra_boundary", "programming_teacher_tests_passed_deduction"]}),
    ]}];
    show();
    const required = screen.getByRole("tabpanel", {name: "需要处理 (1)"});
    expect(within(required).getByText(/教师用例全部通过/)).toHaveClass("text-red-700");
    await userEvent.click(screen.getByRole("tab", {name: "建议处理 (2)"}));
    const advisory = screen.getByRole("tabpanel", {name: "建议处理 (2)"});
    for (const note of within(advisory).getAllByText(/额外输入/)) expect(note).toHaveClass("text-amber-700");
  });

  it("puts both teacher-test score conflicts in the existing red required queue", () => {
    state.locale = "zh-CN";
    state.result.results = [{student_id: "S1", corrections: [
      correction("Q1", {score: 8, provisional_score: 8, review_reasons: ["programming_teacher_tests_passed_deduction"]}),
      correction("Q2", {score: 10, provisional_score: 10, review_reasons: ["programming_teacher_tests_failed_full_credit"]}),
    ]}];
    show();
    const tab = screen.getByRole("tab", {name: "需要处理 (2)"});
    expect(tab).toHaveAttribute("aria-selected", "true");
    expect(tab).toHaveClass("text-red-700");
    const panel = screen.getByRole("tabpanel", {name: "需要处理 (2)"});
    for (const explanation of [/教师用例全部通过/, /有教师用例未通过/]) {
      expect(within(panel).getByText(explanation)).toHaveClass("text-red-700");
    }
    expect(screen.getByRole("tab", {name: "建议处理 (2)"})).toBeInTheDocument();
  });

  it("shows student interface failures only in the yellow advisory queue", async () => {
    state.locale = "zh-CN";
    state.result.results = [{student_id: "S1", corrections: [
      correction("Q1", {type: "programming", confidence: .95, score: 8, provisional_score: 8, review_reasons: ["programming_interface_only"]}),
    ]}];
    show();
    expect(screen.getByRole("tab", {name: "需要处理 (0)"})).toBeInTheDocument();
    await userEvent.click(screen.getByRole("tab", {name: "建议处理 (1)"}));
    const advisory = screen.getByRole("tabpanel", {name: "建议处理 (1)"});
    expect(within(advisory).getByText(/无法按题目要求调用函数/)).toHaveClass("text-amber-700");
  });

  it.each([
    ["zh-CN", "SmarTAI 批改结果", "建议 9 / 10，待复核", "教师用例 5/5 通过。模型建议扣分，待核对。"],
    ["en-US", "SmarTAI Grading Result", "Suggested 9 / 10, pending review", "All 5/5 teacher tests passed. Review the proposed deduction."],
  ])("leads with shared facts when a later expert disagrees (%s)", (locale, title, pending, note) => {
    state.locale = locale;
    state.result.results = [{ student_id: "S1", corrections: [correction("Q1", { score: 9, provisional_score: 9,
      comment: note, expert_results: [
        {provider: "first", score: 10, max_score: 10, confidence: .99, steps: [], comment: "First expert's own conclusion"},
        {provider: "second", score: 8, max_score: 10, confidence: .99, steps: [], comment: "Disputed deduction",
          programming_evidence: {contract: "smartai.programming_evidence", execution_status: "executed",
          score_status: "provisional", score_review_reason: "programming_teacher_tests_passed_deduction"}},
      ]})]}];
    show(true);
    const result = within(screen.getByRole("region", { name: title }));
    expect(result.getByText(pending)).toBeVisible();
    expect(result.getByText(note)).toBeVisible();
    expect(result.queryByText("First expert's own conclusion")).not.toBeVisible();
  });

  it("keeps original AI score after a teacher override and labels failed experts without a zero grade", () => {
    state.result.results = [{ student_id: "S1", corrections: [correction("Q1", {
      score: 9, provisional_score: 8.53, teacher_score: 9,
      expert_results: [{ provider: "failed-model", score: 0, max_score: 10, confidence: 0, error_kind: "parse_failed", comment: "No parseable score", steps: [] }],
    })] }];
    show(true);
    expect(screen.getByRole("region", { name: "SmarTAI Grading Result" })).toHaveTextContent("8.5 / 10");
    expect(screen.getByRole("textbox", { name: "Q1 final score" })).toHaveValue("9");
    expect(screen.getByText(/failed-model ·/)).toHaveTextContent("No valid score; excluded from synthesis");
  });

  it("preserves a precise maximum in the default, fallback hint, and validation", () => {
    state.result.results = [{ student_id: "S1", corrections: [correction("Q1", {
      score: 2.55, provisional_score: 2.55, max_score: 2.55,
    })] }];
    show(true);
    const input = screen.getByRole("textbox", { name: "Q1 final score" });
    expect(input).toHaveValue("2.55");
    fireEvent.change(input, { target: { value: "" } });
    expect(screen.getByText(/Leaving this blank/)).toHaveTextContent("AI score of 2.55.");
    fireEvent.change(input, { target: { value: "2.6" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(screen.getByText("Enter a score from 0 to 2.55.")).toBeInTheDocument();
    expect(state.update).not.toHaveBeenCalled();
  });

  it.each([false, true])("retires direct failed-result access until manual handoff (detail=%s)", detail => {
    Object.assign(state.task, { status: "error", grading_job_id: "failed-run", last_failed_job_id: "failed-run" });
    show(detail, "?resolveFailures=1");
    expect(screen.getByText("Grading recovery progress")).toBeInTheDocument();
    expect(screen.queryByRole("textbox", { name: "Q1 final score" })).not.toBeInTheDocument();
  });
  it("provides a reachable partial failure retry while keeping the existing results visible", async () => {
    state.result.grading_run_status = "partial_failed";
    state.result.results = [{ student_id: "S1", corrections: [correction("Q1"), correction("Q2", { score: null, provisional_score: null, result_status: "failed" })] }];
    show();
    await userEvent.click(screen.getByRole("button", { name: "Retry failed items" }));
    expect(state.retry).toHaveBeenCalledWith(expect.objectContaining({taskId: "T1", retryScope: "failed_only", expectedWorkflowRevision: 5}));
    expect(screen.getByText(/Successful results and teacher scores/)).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Some answers could not be graded" })).toBeInTheDocument();
  });
  it("deduplicates a double click and replays only an uncertain submission", async () => {
    state.result.grading_run_status = "partial_failed";
    state.result.results = [{ student_id: "S1", corrections: [correction("Q1", { score: null, provisional_score: null, result_status: "failed" })] }];
    state.retry.mockRejectedValueOnce(new Error("connection lost")).mockResolvedValueOnce({ status: "already_running" });
    show();
    const retry = screen.getByRole("button", { name: "Retry failed items" });
    await act(async () => { retry.click(); retry.click(); });
    expect(state.retry).toHaveBeenCalledTimes(1);
    await userEvent.click(retry);
    expect(state.retry).toHaveBeenCalledTimes(2);
    expect(state.retry.mock.calls[1][0]).toEqual(state.retry.mock.calls[0][0]);
    expect(await screen.findByText("Grading recovery progress")).toBeVisible();
  });
  it("bulk-confirms suggested results while a required item stays blocked", async () => {
    state.result.results = [{student_id:"S1", corrections:[correction("Q1"), correction("Q2", {score:null, provisional_score:null, result_status:"failed"})]}];
    show();
    expect(screen.queryByRole("button", {name:"Confirm all"})).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("tab", {name:/Suggested review/}));
    await userEvent.click(screen.getByRole("button", {name:"Confirm all"}));
    expect(state.bulk).toHaveBeenCalledWith(expect.objectContaining({ entries: [{ studentId: "S1", qId: "Q1", score: 7, comment: "" }] }));
    expect(state.generate).not.toHaveBeenCalled();
  });
  it("shows the total confirmed count even when no AI result required review", () => {
    state.result.results = [{ student_id: "S1", corrections: [correction("Q1", { teacher_score: 7 }), correction("Q2", { teacher_score: 0 })] }];
    show();
    expect(screen.getByText("2/2")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Confirm all" })).not.toBeInTheDocument();
  });
  it("releases a saved replacement score without suggesting another model retry", async () => {
    state.result.results = [{ student_id: "S1", corrections: [correction("Q1", { score: 6, provisional_score: null, teacher_score: 6, review_status: "edited", confidence: 0.6 })] }];
    state.finalization = { remaining_review_count: 0, ready_for_confirmation: true, workflow_revision: 5 };
    show();
    await userEvent.click(screen.getByRole("button", { name: "View Results & Analysis" }));
    expect(await screen.findByText("Current results page")).toBeInTheDocument();
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
    expect(state.retry).not.toHaveBeenCalled();
    expect(state.update).not.toHaveBeenCalled();
  });

  it("keeps confirmation separate from the next stage when reopening completed results", async () => {
    state.task.status = "finalized";
    show();
    const actions = document.querySelector('[data-review-stage-actions]') as HTMLElement;
    expect(actions.querySelectorAll('button,a')).toHaveLength(2);
    await userEvent.click(within(screen.getByRole("region", { name: "Review queue" })).getByRole("button", { name: "Confirm all" }));
    expect(state.bulk).toHaveBeenCalledTimes(1);
    expect(state.generate).not.toHaveBeenCalled();
  });
  it.each([false, true])("lists each missing score separately without expert suggestions in detail=%s", async detail => {
    state.result.results = [{ student_id: "S1", corrections: ["Q1", "Q2"].map(qId => correction(qId, {
      score: null, provisional_score: null, review_status: "pending", expert_results: [
        { provider: "low", score: 7, max_score: 10, confidence: .2, comment: "Advice", steps: [] },
      ],
    })) }];
    state.finalization = { remaining_review_count: 2, ready_for_confirmation: false, workflow_revision: 5 };
    show(detail);
    await userEvent.click(screen.getByRole("button", { name: "View Results & Analysis" }));
    const dialog = screen.getByRole("alertdialog");
    const items = within(dialog).getAllByRole("listitem");
    expect(items).toHaveLength(2);
    expect(items[0]).toHaveTextContent("Question Q1 · Enter a valid score");
    expect(items[1]).toHaveTextContent("Question Q2 · Enter a valid score");
    expect(dialog).not.toHaveTextContent(/confidence|suggested|Advice/);
    expect(state.update).not.toHaveBeenCalled();
  });

  it.each(["zh-CN", "en-US"])("reuses every saved red note when bulk confirmation encounters missing scores (%s)", async locale => {
    state.locale = locale;
    state.result.results = [{ student_id: "S1", corrections: ["Q1", "Q2"].map(qId => correction(qId, {
      score: null, provisional_score: null, review_status: "pending", review_reasons: ["parse_failed", "low_confidence"],
    })) }];
    show(true);
    await userEvent.click(screen.getByRole("button", { name: locale === "zh-CN" ? "全部确认" : "Confirm all" }));
    const dialog = screen.getByRole("alertdialog");
    const rows = within(dialog).getAllByRole("listitem");
    expect(rows).toHaveLength(4);
    for (const [index, id] of ["Q1", "Q2"].entries()) {
      const label = locale === "zh-CN" ? `第 ${id} 题` : `Question ${id}`;
      expect(rows[index * 2]).toHaveTextContent(`${label} · ${locale === "zh-CN" ? "缺少有效分数，请填写" : "Enter a valid score"}`);
      expect(rows[index * 2 + 1]).toHaveTextContent(`${label} · ${locale === "zh-CN" ? "模型返回的评分格式无法读取" : "Could not parse result"}`);
    }
    expect(dialog).not.toHaveTextContent(/置信度|confidence|建议|suggested/);
    expect(state.update).not.toHaveBeenCalled();
  });

  it("explicitly confirms automatically scored results including zero, without finalizing", async () => {
    show();
    await userEvent.click(screen.getByRole("button", { name: "Confirm all" }));
    expect(state.bulk).toHaveBeenCalledWith({ taskId: "T1", revision: 5, entries: [
      { studentId: "S1", qId: "Q1", score: 7, comment: "" },
      { studentId: "S1", qId: "Q2", score: 0, comment: "Keep this" },
    ] });
    expect(state.generate).not.toHaveBeenCalled();
  });
  it("keeps saved teacher overrides without requiring confirmation to clear yellow advice", () => {
    state.result.results = [{ student_id: "S1", corrections: [correction("Q1", { teacher_score: 9, review_status: "edited", teacher_comment: "Override" }), correction("Q2", { teacher_score: 7 })] }];
    show();
    expect(screen.getByRole("region", { name: "Review queue" })).toHaveTextContent("No pending items.");
    expect(state.bulk).not.toHaveBeenCalled();
  });
  it("bulk confirmation handles valid score decisions and yellow advice while excluding missing scores", async () => {
    state.result.results = [{ student_id: "S1", corrections: [
      correction("Q1", { score: 9, provisional_score: 9, review_status: "pending", teacher_comment: "Keep this", initial_review_reasons: ["math_method_review_incomplete"] }),
      correction("Q2", { review_status: "pending" }),
      correction("Q3", { score: null, provisional_score: null, review_status: "pending" }),
    ] }];
    show();
    await userEvent.click(screen.getByRole("tab", { name: /Suggested review/ }));
    await userEvent.click(screen.getByRole("button", { name: "Confirm all" }));
    expect(state.bulk.mock.calls[0][0].entries).toEqual([
      { studentId: "S1", qId: "Q1", score: 9, comment: "Keep this" },
      { studentId: "S1", qId: "Q2", score: 7, comment: "" },
    ]);
  });
  it("takes a blocked result directly to its missing score even with a no-match filter", async () => {
    state.result.results = [{ student_id: "S1", corrections: [correction("Q1", { score: null, provisional_score: null, result_status: "failed", synthesis_method: "all_failed", requires_human_review: true, review_reasons: ["llm_failed"] })] }];
    state.finalization = { remaining_review_count: 1, ready_for_confirmation: false, workflow_revision: 5 };
    const router = show(false, "?q=no-match");
    await userEvent.click(screen.getByRole("button", { name: "Locked results" }));
    expect(screen.getByRole("alertdialog")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Go to the missing score" }));
    await waitFor(() => expect(router.state.location.pathname).toBe("/tasks/T1/review/S1/Q1"));
    expect(state.bulk).not.toHaveBeenCalled();
  });
  it.each([false, true])("keeps confirmation and results navigation separate in detail=%s", async detail => {
    show(detail);
    const actions = document.querySelector("[data-review-stage-actions]") as HTMLElement;
    expect(actions.children).toHaveLength(detail ? 3 : 2);
    if (detail) expect(actions.children[0]).toHaveTextContent("Confirm all");
    else expect(within(screen.getByRole("region", { name: "Review queue" })).getByRole("button", { name: "Confirm all" })).toBeVisible();
    expect(actions.children[detail ? 1 : 0]).toHaveTextContent(detail ? "Back to Review Overview" : "View Grading Details");
    expect(actions.children[detail ? 2 : 1]).toHaveTextContent("View Results & Analysis");
    Array.from(actions.children).forEach(button => expect(button).toHaveClass("h-10", "rounded-lg"));
    if (detail) {
      expect(within(document.querySelector('[data-question-id="Q1"]') as HTMLElement).getAllByRole("button", { name: /Q1.*Confirm review/ })).toHaveLength(1);
    }
    await userEvent.click(within(actions).getByRole("button", { name: "View Results & Analysis" }));
    expect(await screen.findByText("Current results page")).toBeInTheDocument();
    expect(state.generate).not.toHaveBeenCalled();
    expect(state.bulk).not.toHaveBeenCalled();
    expect(state.update).not.toHaveBeenCalled();
  });

  it.each([false, true])("allows a saved zero score without confirmation in detail=%s", async detail => {
    state.result.results = [{ student_id: "S1", corrections: [correction("Q1", { score: null, provisional_score: null, teacher_score: 0, review_status: "edited" })] }];
    state.finalization = { remaining_review_count: 0, ready_for_confirmation: true, workflow_revision: 5 };
    show(detail);
    await userEvent.click(screen.getByRole("button", { name: "View Results & Analysis" }));
    expect(await screen.findByText("Current results page")).toBeInTheDocument();
    expect(state.generate).not.toHaveBeenCalled();
    expect(state.update).not.toHaveBeenCalled();
    expect(state.bulk).not.toHaveBeenCalled();
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
  });

  it("confirms every student result in one action while chaining workflow revisions", async () => {
    show(true);
    await userEvent.click(screen.getByRole("button", { name: "Confirm all" }));
    await waitFor(() => expect(state.update).toHaveBeenCalledTimes(2));
    expect(state.update.mock.calls.map(([input]) => input.expected_workflow_revision)).toEqual([5, 6]);
    expect(state.update.mock.calls[1][0]).toMatchObject({ teacher_score: 0, teacher_comment: "Keep this" });
  });
  it("confirms valid saved scores in detail while leaving missing scores for review", async () => {
    state.result.results = [{ student_id: "S1", corrections: [
      correction("Q1", { score: null, provisional_score: null, review_status: "pending" }),
      correction("Q2", { score: 0, provisional_score: 0, teacher_comment: "Keep this" }),
    ] }];
    show(true);
    await userEvent.click(screen.getByRole("button", { name: "Confirm all" }));
    expect(await screen.findByRole("alertdialog")).toHaveTextContent("Question Q1 · Enter a valid score");
    expect(state.update).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      qId: "Q2", teacher_score: 0, teacher_comment: "Keep this", expected_workflow_revision: 5, confirm: true,
    }));
    expect(state.generate).not.toHaveBeenCalled();
  });
  it("validates all drafts before saving and preserves the form on an invalid score", async () => {
    show(true);
    const inputs = screen.getAllByRole("textbox").filter((element) => element.tagName === "INPUT");
    await userEvent.clear(inputs[0]);
    await userEvent.type(inputs[0], "-1");
    await userEvent.clear(inputs[1]);
    await userEvent.type(inputs[1], "99");
    await userEvent.click(screen.getByRole("button", { name: "Confirm all" }));
    expect(state.update).not.toHaveBeenCalled();
    const dialog = screen.getByRole("alertdialog");
    const rows = within(dialog).getAllByRole("listitem");
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent("Q1 · Enter a score from 0 to 10.");
    expect(rows[1]).toHaveTextContent("Q2 · Enter a score from 0 to 10.");
    expect(dialog).not.toHaveTextContent(/confidence|suggested|Genuine blank/);
    expect(inputs[1]).toHaveValue("99");
    await userEvent.click(within(dialog).getByRole("button", { name: "Back" }));
    await userEvent.clear(inputs[0]);
    await userEvent.type(inputs[0], "7");
    await userEvent.click(screen.getByRole("button", { name: "Confirm all" }));
    expect(within(screen.getByRole("alertdialog")).getAllByRole("listitem")).toHaveLength(1);
    expect(within(screen.getByRole("alertdialog")).getByRole("listitem")).toHaveTextContent("Q2 · Enter a score from 0 to 10.");
    expect(state.update).not.toHaveBeenCalled();
  });
  it("stops after a failed item and reports a truthful partial confirmation", async () => {
    state.update.mockResolvedValueOnce({ workflow_revision: 6, correction: correction("Q1", { teacher_score: 7 }) }).mockRejectedValueOnce(new Error("Unavailable"));
    show(true);
    await userEvent.click(screen.getByRole("button", { name: "Confirm all" }));
    await waitFor(() => expect(screen.getAllByRole("alert").some((element) => element.textContent?.includes("Confirmed 1/2"))).toBe(true));
    expect(state.update).toHaveBeenCalledTimes(2);
  });
  it("treats a saved teacher override as resolved without another request", () => {
    state.result.results = [{ student_id: "S1", corrections: [correction("Q1", {
      teacher_score: 9, review_status: "edited", teacher_comment: "Keep my override",
    })] }];
    show(true);
    expect(screen.getAllByRole("button", { name: /Q1.*Resolved/ })[0]).toBeDisabled();
    expect(state.update).not.toHaveBeenCalled();
  });
  it.each(["single", "student batch"])("keeps the current student's drafts isolated during %s saving", async (mode) => {
    state.result.results = [
      { student_id: "S1", student_name: "Sample", corrections: [correction("Q1"), correction("Q2", {
        score: 0, provisional_score: 0, requires_human_review: true, review_status: "pending", teacher_comment: "Keep this",
      })] },
      { student_id: "S2", student_name: "Other", corrections: [correction("Q1", { score: 2, teacher_comment: "Other student's note" })] },
    ];
    let completeFirst!: (value: unknown) => void;
    state.update.mockImplementationOnce(() => new Promise((resolve) => { completeFirst = resolve; }));
    const router = show(true);
    await userEvent.click(screen.getAllByRole("button", {
      name: mode === "single" ? /Q1.*Confirm/ : "Confirm all",
    })[0]);
    expect(screen.getByText(/Saving review results\. Please wait before switching students/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Other" }));
    fireEvent.keyDown(window, { key: "ArrowRight" });
    expect(router.state.location.pathname).toBe("/tasks/T1/review/S1/Q1");
    await act(async () => { await router.navigate("/tasks/T1/review/S2/Q1"); });
    expect(router.state.location.pathname).toBe("/tasks/T1/review/S1/Q1");
    expect(screen.getByRole("alertdialog")).toHaveTextContent("正在保存，请稍后。");
    expect(screen.getByRole("button", { name: "不暂存并离开" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "正在暂存…" })).toBeDisabled();
    await waitFor(() => expect(screen.getByRole("textbox", { name: "Q1 final score" })).toHaveValue("7"));
    const unload = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(unload);
    expect(unload.defaultPrevented).toBe(true);
    // The requested navigation resumes once the current student's save finishes.
    expect(screen.getByRole("button", { name: "继续编辑" })).toBeDisabled();

    await act(async () => {
      completeFirst({ workflow_revision: 6, correction: correction("Q1", { teacher_score: 7 }) });
    });
    await waitFor(() => expect(state.update).toHaveBeenCalledTimes(mode === "single" ? 1 : 2));
    expect(state.update.mock.calls.every(([input]) => input.studentId === "S1")).toBe(true);
    await waitFor(() => expect(router.state.location.pathname).toBe("/tasks/T1/review/S2/Q1"));
    await waitFor(() => expect(screen.getByRole("textbox", { name: "Q1 final score" })).toHaveValue("2"));
    expect(screen.getByDisplayValue("Other student's note")).toBeInTheDocument();
    expect(screen.queryByText(/Saving review results\. Please wait before switching students/)).not.toBeInTheDocument();
  });
  it("locates the score and feedback being saved without navigating or confirming", async () => {
    let finish!: () => void;
    state.update.mockImplementationOnce(() => new Promise(resolve => {
      finish = () => resolve({ workflow_revision: 6, correction: correction("Q1", { teacher_score: 8 }) });
    }));
    const router = show(true);
    fireEvent.change(screen.getByRole("textbox", { name: "Q1 final score" }), { target: { value: "8" } });
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    const next = screen.getByRole("button", { name: "View Results & Analysis" });
    await userEvent.click(next);
    const dialog = screen.getByRole("alertdialog", { name: "This step is still in progress" });
    await userEvent.click(within(dialog).getByRole("link", { name: "Sample · Question Q1 · Saving score and feedback" }));
    await waitFor(() => expect(document.getElementById("teacher-result-Q1")).toHaveFocus());
    expect(router.state.location.pathname).toBe("/tasks/T1/review/S1/Q1");
    expect(state.update).toHaveBeenCalledTimes(1);
    await act(async () => finish());
    expect(state.bulk).not.toHaveBeenCalled();
  });
  it("stashes without confirming and continues the original destination only once", async () => {
    const router = show(true);
    const score = screen.getByRole("textbox", { name: "Q1 final score" });
    await userEvent.clear(score); await userEvent.type(score, "9");
    await userEvent.click(screen.getAllByRole("link", { name: "Back to Review Overview" })[0]);
    await userEvent.dblClick(screen.getByRole("button", { name: "暂存并离开" }));
    await waitFor(() => expect(router.state.location.pathname).toBe("/tasks/T1/review"));
    expect(state.update).not.toHaveBeenCalled(); expect(state.generate).not.toHaveBeenCalled(); expect(state.bulk).not.toHaveBeenCalled();
    await act(async () => { await router.navigate("/tasks/T1/review/S1/Q1"); });
    await waitFor(() => expect(screen.getByRole("textbox", { name: "Q1 final score" })).toHaveValue("9"));
    expect(state.update).not.toHaveBeenCalled();
  });
  it.each([true, false])("saving a grade clears only its corresponding draft on success=%s", async (success) => {
    show(true);
    const score = screen.getByRole("textbox", { name: "Q1 final score" });
    await userEvent.clear(score); await userEvent.type(score, "9");
    await userEvent.click(screen.getByRole("button", { name: "暂存" }));
    await screen.findByText(/已暂存 ·/);
    if (!success) state.update.mockRejectedValueOnce(new Error("Retry later"));
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(state.update).toHaveBeenCalledTimes(1));
    const scope = "results-review:T1:S1:Q1";
    await waitFor(async () => {
      const loaded = await readPageDraft("review-teacher", scope, objectDraftCodec({ score: "", comment: "" }));
      if (success) expect(loaded.value).toBeNull();
      else { expect(loaded.value?.score).toBe("9"); expect(score).toHaveValue("9"); expect(screen.getAllByRole("alert").some(el=>el.textContent?.includes("This action did not complete"))).toBe(true); }
    });
  });
  it("loads fresh drafts when another task has the same student and question IDs", async () => {
    const router = show(true);
    expect(screen.getByRole("textbox", { name: "Q1 final score" })).toHaveValue("7");
    state.result = { results: [{ student_id: "S1", corrections: [correction("Q1", {
      score: 2, provisional_score: 2, teacher_comment: "Other task's note",
    })] }] };
    await act(async () => { await router.navigate("/tasks/T2/review/S1/Q1"); });
    expect(screen.getByRole("textbox", { name: "Q1 final score" })).toHaveValue("2");
    expect(screen.getByDisplayValue("Other task's note")).toBeInTheDocument();
    expect(state.update).not.toHaveBeenCalled();
  });
});

it("shows ordinary grading as green and removes confirmed uncertainty from counts and queue", () => {
  state.result.results = [{ student_id: "S1", student_name: "Sample", corrections: [
    correction("Q1", { review_status: "pending", confidence: 0.9 }),
    correction("Q2", { review_status: "confirmed", teacher_score: 7, confidence: 0.3, requires_human_review: true }),
  ] }];
  show();
  expect(screen.getByRole("link", { name: /^Graded · Q1/ })).toHaveClass("bg-emerald-100");
  expect(screen.getByRole("link", { name: /^Confirmed · Q2/ })).toHaveClass("bg-emerald-100");
  expect(screen.getByText("Low-confidence responses").closest("div")).toHaveTextContent("0");
  expect(screen.queryByRole("link", { name: /Sample.*Q2/ })).not.toBeInTheDocument();
});


it("does not reopen a stale missing-score dialog after a successful batch", async () => {
  state.finalization = { remaining_review_count: 1, ready_for_confirmation: false, workflow_revision: 5 };
  show();
  await userEvent.click(screen.getByRole("button", { name: "Confirm all" }));
  await waitFor(() => expect(state.bulk).toHaveBeenCalledTimes(1));
  expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
});
