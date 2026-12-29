import { describe, expect, it } from "vitest";
import type { Correction } from "@/types";
import {
  aiCorrectionScore,
  buildResultsModel,
  correctionScoreSource,
  correctionReviewDraftScore,
  correctionReviewAttention,
  correctionReviewNextBlocked,
  correctionReviewReasonIds,
  effectiveCorrectionScore,
  formatCorrectionScoreSource,
  formatConfidence,
  reviewConfirmationScore,
  reviewReasonLabel,
  studentNumber,
  summarizeReviewScoreSources,
  scoringRows,
  formatScoringRow,
} from "./resultsModel";

it("shows only charged errors for a deduction subtotal and preserves step awards", () => {
  const subtotal = { step_no: 1, part_id: "p1", desc: "Net score", score: 7, is_correct: false,
    deductions: [1, 2, 3].map(n => ({ desc: `Error ${n}`, points: 1 })) };
  expect(scoringRows([subtotal]).map(row => [row.desc, row.score])).toEqual([
    ["Error 1", -1], ["Error 2", -1], ["Error 3", -1],
  ]);
  expect(subtotal.score).toBe(7);
  expect(scoringRows([{ ...subtotal, score: 10, deductions: [] }])).toEqual([]);
  const step = { step_no: 1, desc: "First rubric goal", score: 0, is_correct: false };
  expect(scoringRows([step])).toEqual([{ ...step, deduction: false }]);
});

it("expands mixed awards and losses without displaying or adding the saved net subtotal", () => {
  const subtotal = { step_no: 1, part_id: "p", desc: "Net subtotal", score: 4, is_correct: false,
    awards: [
      { item_id: "setup", desc: "Correct setup", points: 5, is_correct: true },
      { item_id: "result", desc: "Wrong result", points: 0, is_correct: false },
    ], deductions: [{ desc: "A sign is reversed", points: 1 }] };
  const before = structuredClone(subtotal);
  const rows = scoringRows([subtotal]);
  expect(rows.map(row => [row.desc, row.score, row.deduction])).toEqual([
    ["Correct setup", 5, false], ["Wrong result", 0, false], ["A sign is reversed", -1, true],
  ]);
  expect(rows.reduce((sum, row) => sum + row.score, 0)).toBe(subtotal.score);
  expect(rows.map(formatScoringRow)).toEqual(["5", "0", "-1"]);
  expect(subtotal).toEqual(before);
});

it.each([
  { net: 3.33, base: 10, amounts: [1, 1, 1, 1, 1, 1, 2 / 3], shown: ["-1", "-1", "-1", "-1", "-1", "-1", "≈-0.666667"] },
  { net: 9.63, base: 10, amounts: [.125, .125, .125], shown: ["-0.125", "-0.125", "-0.125"] },
  { net: 4.67, base: 5, amounts: [.125, .125, 1 / 12], shown: ["-0.125", "-0.125", "≈-0.0833333"] },
])("keeps actual charges independent from saved rounded net $net", ({ net, base, amounts, shown }) => {
  const step = { step_no: 1, part_id: "p", score: net, deduction_base: base, desc: "Net", is_correct: false,
    deductions: amounts.map((points, i) => ({ desc: `Equation ${i} loses a solution.`, points })) };
  const original = structuredClone(step);
  const rows = scoringRows([step]);
  expect(rows.map(formatScoringRow)).toEqual(shown);
  expect(rows.every(row => row.score < 0)).toBe(true);
  expect(rows.map(row => row.score)).toEqual(amounts.map(points => -points));
  expect(step).toEqual(original);
});

it.each([.001, .0000001, .005, .125, 2 / 3])("never turns a small charge %s into credit or zero", points => {
  const step = { step_no: 2, part_id: "p2", desc: "Net", score: 3.34, is_correct: false,
    deduction_base: 10 / 3, rounding_adjustment: 3.34 - (10 / 3 - points), deductions: [{ desc: "A sign was reversed.", points }] };
  const row = scoringRows([step])[0];
  expect(row.score).toBe(-points);
  expect(Number(formatScoringRow(row).replace("≈", ""))).toBeLessThan(0);
  expect(scoringRows([{ ...step, deductions: [] }])).toEqual([]);
});

function correction(patch: Partial<Correction> = {}): Correction {
  return {
    q_id: "q1",
    type: "concept",
    score: null,
    provisional_score: 7,
    max_score: 10,
    confidence: 0.4,
    comment: "The result needs review.",
    steps: [],
    expert_results: [],
    requires_human_review: true,
    review_reasons: ["low_confidence,high_indecisiveness"],
    review_status: "pending",
    ...patch,
  };
}

describe("review score presentation", () => {
  it("uses roster numbers for display and ordering, preserving distinct accounts and legacy IDs", () => {
    const result = { task_id: "T", status: "completed" as const, results: [
      { student_id: "a", student_number: "002", corrections: [] },
      { student_id: "b", student_number: "001", corrections: [] },
      { student_id: "c", student_number: "001", corrections: [] },
      { student_id: "003", corrections: [] },
    ] };
    const { students } = buildResultsModel(undefined, result, "id");
    expect(students.map(studentNumber)).toEqual(["001", "001", "002", "003"]);
    expect(students.map(student => student.id)).toEqual(["b", "c", "a", "003"]);
  });

  it("counts nonblank responses separately from grade rows and preserves zero scores", () => {
    const answer = (content: string) => ({ q_id: "q1", number: "1", type: "concept", flag: [], content });
    const result = { task_id: "T", status: "completed" as const, student_data: {
      d: { stu_id: "d", stu_name: "D", stu_ans: [answer("ungraded")] },
    }, results: [
      { student_id: "a", corrections: [correction({ score: 0, provisional_score: 0 })],
        student_answers: [answer(" ")] },
      { student_id: "b", corrections: [correction({ score: 8 })],
        student_answers: [answer("answer")] },
      { student_id: "c", corrections: [correction({ score: 4 })] },
    ] };
    const [question] = buildResultsModel(undefined, result).questions;
    expect(question.count).toBe(2);
    expect(question.entries).toHaveLength(3);
    expect(question.avgScore).toBe(4);
  });

  it("shows a residual math concern as optional despite high confidence and clears it after confirmation", () => {
    const pending = correction({
      score: 8, provisional_score: 8, confidence: .95,
      expert_results: [{ provider: "math", score: 8, max_score: 10, confidence: .95, comment: "Check the omitted condition.", steps: [] }],
      review_reasons: ["math_scoring_uncertainty"],
    });
    expect(correctionReviewAttention(pending)).toBe("advisory");
    expect(correctionReviewNextBlocked(pending)).toBe(false);
    expect(reviewReasonLabel("math_scoring_uncertainty", "zh-CN")).toBe("评分依据仍有疑点，建议核对");
    expect(reviewReasonLabel("math_scoring_uncertainty", "en-US")).toBe("Scoring evidence needs checking");
    expect(correctionReviewAttention({
      ...pending, teacher_score: 8, review_status: "confirmed", review_reasons: [],
      initial_review_reasons: ["math_scoring_uncertainty"],
    })).toBe("none");
  });

  it("preserves unknown confidence in display and excludes it from averages", () => {
    const result = { task_id: "T", status: "graded", timestamp: 0, results: [{ student_id: "S", corrections: [
      correction({ q_id: "unknown", confidence: null, score: 7, review_reasons: [] }),
      correction({ q_id: "known", confidence: 0.6, score: 7, review_reasons: [] }),
    ] }] };
    const model = buildResultsModel(undefined, result as Parameters<typeof buildResultsModel>[1]);
    expect(model.students[0].avgConfidence).toBe(0.6);
    expect(model.reviewCount).toBe(1);
    expect(formatConfidence(null)).toBe("--");
    expect(formatConfidence(60)).toBe("--");
  });

  it("shows a soft-review AI score and uses the same one-decimal teacher default", () => {
    const pending = correction();

    expect(correctionReviewDraftScore(pending)).toBe("7");
    expect(aiCorrectionScore(pending)).toBe(7);
    expect(effectiveCorrectionScore(pending)).toBe(7);
    expect(reviewConfirmationScore(pending, "")).toBe(7);
    expect(correctionScoreSource(pending)).toBe("ai_untouched");
    expect(correctionReviewDraftScore(correction({ provisional_score: 8.53 }))).toBe("8.5");
    expect(reviewConfirmationScore(correction({ provisional_score: 8.53 }), "")).toBe(8.5);
    expect(aiCorrectionScore(correction({ provisional_score: 2.55 }))).toBe(2.6);
    expect(correctionReviewDraftScore(correction({ provisional_score: 2.55, max_score: 2.55 }))).toBe("2.55");
  });

  it("does not mistake an auto-confirmed payload for teacher review", () => {
    const autoConfirmed = correction({
      score: 7,
      teacher_score: null,
      review_status: "confirmed",
    });

    expect(correctionScoreSource(autoConfirmed)).toBe("ai_untouched");
    expect(correctionReviewDraftScore(autoConfirmed)).toBe("7");
  });

  it("distinguishes a same-score confirmation from a teacher override", () => {
    const confirmed = correction({ score: 6, provisional_score: 6, teacher_score: 6, review_status: "confirmed" });
    const changed = correction({ score: 8, provisional_score: 6, teacher_score: 8, review_status: "confirmed" });

    expect(effectiveCorrectionScore(confirmed)).toBe(6);
    expect(correctionScoreSource(confirmed)).toBe("teacher_confirmed_same");
    expect(effectiveCorrectionScore(changed)).toBe(8);
    expect(correctionScoreSource(changed)).toBe("teacher_changed");
    expect(aiCorrectionScore(changed)).toBe(6);
  });

  it.each(["zh-CN", "en-US"] as const)("removes AI/unhandled labels after same-score confirmation (%s)", (locale) => {
    expect(formatCorrectionScoreSource(correction({ teacher_score: 7, review_status: "confirmed" }), locale)).toBe(locale === "zh-CN" ? "教师已确认" : "Teacher confirmed");
  });

  it("keeps a soft-review zero but rejects a legacy hard-failure zero", () => {
    const realZero = correction({ score: 0, provisional_score: 0 });
    const hardFailure = correction({
      score: 0,
      provisional_score: 0,
      synthesis_method: "all_failed",
      review_reasons: ["llm_failed"],
    });

    expect(effectiveCorrectionScore(realZero)).toBe(0);
    expect(reviewConfirmationScore(realZero, "")).toBe(0);
    expect(effectiveCorrectionScore(hardFailure)).toBeNull();
    expect(reviewConfirmationScore(hardFailure, "")).toBeNull();
    expect(correctionScoreSource(hardFailure)).toBe("hard_failure");
    const repaired = { ...hardFailure, teacher_score: 0, review_status: "confirmed" as const };
    expect(aiCorrectionScore(repaired)).toBeNull();
    expect(effectiveCorrectionScore(repaired)).toBe(0);
    expect(correctionScoreSource(repaired)).toBe("teacher_changed");
  });

  it("normalizes comma-joined backend review reasons", () => {
    expect(correctionReviewReasonIds(correction())).toEqual(["low_confidence", "high_indecisiveness"]);
  });

  it("counts review sources without treating hard failures as untouched AI scores", () => {
    const summary = summarizeReviewScoreSources([
      correction(),
      correction({ teacher_score: 7, score: 7, review_status: "confirmed" }),
      correction({ teacher_score: 8, score: 8, provisional_score: 7, review_status: "edited" }),
      correction({ score: 0, provisional_score: 0, synthesis_method: "all_failed", review_reasons: ["llm_failed"] }),
    ]);

    expect(summary).toEqual({
      aiUntouched: 1,
      teacherConfirmedSame: 1,
      teacherChanged: 0,
      hardFailure: 1,
      total: 3,
    });
  });
});

describe("formal result statistics", () => {
  it("includes untouched soft-review scores and real zero while excluding only hard failures", () => {
    const model = buildResultsModel(undefined, {
      status: "completed",
      task_id: "task-1",
      problem_data: {
        q1: {
          q_id: "q1",
          number: "1",
          type: "concept",
          stem: "Question 1",
          criterion: "Rubric 1",
          max_score: 10,
        },
        q2: {
          q_id: "q2",
          number: "2",
          type: "concept",
          stem: "Question 2",
          criterion: "Rubric 2",
          max_score: 20,
        },
      },
      results: [
        {
          student_id: "S1",
          student_name: "Zero Student",
          corrections: [
            correction({
              q_id: "q1",
              score: 0,
              provisional_score: 0,
              confidence: 0.9,
              requires_human_review: false,
              review_reasons: [],
              review_status: "confirmed",
            }),
            correction({ q_id: "q2", score: null, provisional_score: 12, max_score: 20 }),
          ],
        },
        {
          student_id: "S2",
          student_name: "Five Student",
          corrections: [
            correction({
              q_id: "q1",
              score: 5,
              confidence: 0.9,
              requires_human_review: false,
              review_reasons: [],
              review_status: "confirmed",
            }),
            correction({
              q_id: "q2",
              score: 0,
              provisional_score: 0,
              max_score: 20,
              synthesis_method: "all_failed",
              review_reasons: ["llm_failed"],
            }),
          ],
        },
      ],
    });

    expect(model.students[0]).toMatchObject({ totalScore: 5, totalMax: 10, percent: 50 });
    expect(model.students[1]).toMatchObject({ totalScore: 12, totalMax: 30, percent: 40 });
    expect(model.classAverageScore).toBe(8.5);
    expect(model.classAverageMax).toBe(20);
    expect(model.classAveragePercent).toBe(45);
    expect(model.questions[0]).toMatchObject({ avgScore: 2.5, minScore: 0, maxObservedScore: 5 });
    expect(model.questions[1]).toMatchObject({ avgScore: 12, avgPercent: 60, minScore: 12, maxObservedScore: 12 });
  });

  it("returns null class averages when every score is unresolved", () => {
    const model = buildResultsModel(undefined, {
      status: "completed",
      task_id: "task-1",
      results: [{
        student_id: "S1",
        corrections: [correction({
          score: null,
          provisional_score: null,
          synthesis_method: "all_failed",
          review_reasons: ["llm_failed"],
        })],
      }],
    });

    expect(model.students[0]).toMatchObject({ totalScore: 0, totalMax: 0, percent: null });
    expect(model.classAverageScore).toBeNull();
    expect(model.classAverageMax).toBeNull();
    expect(model.classAveragePercent).toBeNull();
  });
});
