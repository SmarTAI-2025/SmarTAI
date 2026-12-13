import { describe, expect, it } from "vitest";
import { answerNeedsConfirmation, answerReviewAttention, answerReviewNotes, answerReviewQueueReason, formatSubmissionFlag, getAnswerState, getSubmissionReviewStats, selectSubmissionReview, studentNeedsAttention } from "./submissionReview";

import { answerReviewNextBlocked } from "./reviewConfirmation";

describe("OCR review labels", () => {
  it.each([
    ["unclear_text", "部分作答识别不清，建议对照原文件核对。"],
    ["formula_crop_review", "作答中的公式待核对，建议对照原文件。"],
    ["crossed_out_text_unclear", "部分划掉的文字识别不清，建议对照原文件核对。"],
    ["question_identifier_conflict", "请对照学生作答原文件，确认该题对应的题号。"],
  ])("shows only the specific %s suggestion in the queue and detail", (flag, label) => {
    const answer = { q_id: "q1", number: "1.1.20", type: "reasoning", content: "Saved work",
      recognition_confidence: .97, flag: [flag] };
    expect(answerReviewAttention(answer)).toBe("advisory");
    expect(answerReviewNextBlocked(answer)).toBe(false);
    expect(answerReviewQueueReason(answer, "zh-CN")).toBe(label);
    expect(answerReviewNotes(answer, "zh-CN")).toEqual([{ label, severity: "advisory" }]);
    expect(answerReviewNotes({ ...answer, review_status: "confirmed" }, "zh-CN")).toEqual([]);
  });

  it("shows a page-boundary doubt as one optional review message", () => {
    const answer = { q_id: "q1", number: "1", type: "reasoning", content: "Saved text", recognition_confidence: .95,
      flag: ["recognition_uncertain", "recognition_boundary_uncertain"] };
    expect(answerReviewAttention(answer)).toBe("advisory");
    expect(answerReviewNextBlocked(answer)).toBe(false);
    expect(answerReviewNotes(answer, "zh-CN")).toEqual([
      { label: "作答可能未识别完整，请对照原文件核对。", severity: "advisory" },
    ]);
    expect(answerReviewNotes({ ...answer, review_status: "confirmed" }, "zh-CN")).toEqual([]);
  });

  it.each([
    ["previous", "上一页"],
    ["next", "下一页"],
  ])("shares the %s failed-page advisory between the queue and detail", (direction, page) => {
    const answer = { q_id: "q1", number: "1", type: "reasoning", content: "Saved text",
      flag: ["recognition_boundary_uncertain", `recognition_boundary_${direction}_page_failed`, "unreadable_crossed_out_text"] };
    const label = `作答识别可能不完整，请核对识别失败的${page}是否有遗漏。`;
    expect(answerReviewAttention(answer)).toBe("advisory");
    expect(answerReviewQueueReason(answer, "zh-CN")).toBe(label);
    expect(answerReviewNotes(answer, "zh-CN")).toEqual([{ label, severity: "advisory" }]);
    expect(answerReviewQueueReason(answer, "en-US")).toContain(`Check the ${direction} page`);
    expect(answerReviewNotes({ ...answer, recognition_confidence: .4 }, "zh-CN")).toHaveLength(2);
  });

  it("identifies an empty source awaiting replacement in the question queue and detail", () => {
    const answer = { q_id: "q3", number: "3", type: "programming", content: "",
      flag: ["submission_source_empty", "recognition_failed", "recognition_incomplete", "recognition_manual_pending"] };
    expect(answerReviewNextBlocked(answer)).toBe(true);
    expect(answerReviewQueueReason(answer, "zh-CN")).toBe("源码文件为空，待补交。");
    expect(answerReviewNotes(answer, "en-US")).toEqual([
      { label: "The source file is empty. A replacement is needed.", severity: "blocking" },
    ]);
  });

  it("shows only the blocking reason on empty answers affected by a failed page", () => {
    const answer = { q_id: "q1", number: "1", type: "reasoning", content: " ", recognition_confidence: .4,
      flag: ["recognition_failed", "recognition_failed_pages:1", "recognition_manual_pending", "recognition_incomplete", "unclear_text"] };
    expect(answerReviewQueueReason(answer, "zh-CN")).toBe("第 1 页识别失败，作答内容缺失。");
    expect(answerReviewNotes(answer, "en-US")).toEqual([
      { label: "Recognition failed on page 1. Answer content is missing. Complete it using the original.", severity: "blocking" },
    ]);
  });

  it.each([
    ["  ", "作答内容缺失", "Answer content is missing"],
    ["Partial text", "作答识别不完整", "Answer transcription is incomplete"],
  ])("describes an already-blocking recognition failure according to the displayed answer", (content, chinese, english) => {
    const answer = { q_id: "q1", number: "1", type: "reasoning", content,
      flag: ["recognition_failed", "recognition_failed_pages:2", "recognition_manual_pending", "recognition_incomplete"] };
    expect(answerReviewNextBlocked(answer)).toBe(true);
    expect(answerReviewQueueReason(answer, "zh-CN")).toBe(`第 2 页识别失败，${chinese}。`);
    expect(answerReviewNotes(answer, "zh-CN")).toEqual([
      { label: `第 2 页识别失败，${chinese}，请对照原文件补全。`, severity: "blocking" },
    ]);
    expect(answerReviewNotes(answer, "en-US")[0].label).toContain(english);
  });

  it("combines synonymous recognition labels and localizes unknown flags", () => {
    const answer = { q_id: "q1", number: "1", type: "reasoning", content: "Saved text", flag: [
      "unclear_text", "recognition_unclear", "recongnition_unreadable", "unreadable_text", "unreadable", "unknown_model_flag",
    ] };
    const chinese = answerReviewQueueReason({ ...answer, recognition_confidence: .58 }, "zh-CN");
    expect(chinese).toContain("作答");
    expect(chinese).not.toMatch(/[a-z]/i);
    expect(answerReviewNotes(answer, "zh-CN")).toHaveLength(1);
    expect(answerReviewNotes(answer, "en-US")).toHaveLength(1);
  });

  it.each(["edited", "confirmed"] as const)("clears yellow advice after %s while retaining an unresolved red issue", review_status => {
    const answer = { q_id: "q1", number: "1", type: "reasoning", content: "Saved text", recognition_confidence: .2,
      flag: ["authorship_uncertain"], review_status };
    expect(answerReviewAttention(answer)).toBe("none");
    expect(answerReviewNotes(answer, "zh-CN")).toEqual([]);
    expect(answerNeedsConfirmation(answer)).toBe(false);
    const failed = { ...answer, flag: ["recognition_failed", "recognition_failed_pages:2", "authorship_uncertain"] };
    expect(answerReviewAttention(failed)).toBe("blocking");
    expect(answerNeedsConfirmation(failed)).toBe(true);
    expect(answerReviewNotes(failed, "zh-CN").every(note => note.severity === "blocking")).toBe(true);
  });

  it("explains incomplete fields without exposing internal parser markers", () => {
    const flag = "recognition_invalid_fields:type,content,untrusted_detail";
    expect(formatSubmissionFlag(flag, "zh-CN")).toBe("待核对：题型、作答内容");
    expect(formatSubmissionFlag(flag, "en-US")).toBe("Review needed: question type, answer content");
    const notes = answerReviewNotes({ q_id: "q1", number: "1", type: "", content: "Saved text",
      flag: ["recognition_manual_pending", flag] }, "en-US");
    expect(notes.every(note => note.severity === "blocking")).toBe(true);
    expect(notes.some(note => /recognition_invalid|untrusted_detail/.test(note.label))).toBe(false);
  });
  it("counts every unconfirmed answer, including optional checks and genuine blanks", () => {
    const questions = ["q1", "q2", "q3", "q4"].map(id => ({ id, label: id, type: "", stem: "" }));
    const students = [{ stu_id: "s1", stu_name: "Sample", identity_status: "matched" as const, stu_ans: [
      { q_id: "q1", number: "q1", type: "concept", content: "normal", flag: ["external_annotation_present"] },
      { q_id: "q2", number: "q2", type: "concept", content: "", flag: [] },
      { q_id: "q3", number: "q3", type: "concept", content: "uncertain", flag: ["recognition_needs_review"] },
    ] }];
    expect(getSubmissionReviewStats(students, questions).reviewCells).toBe(3);
    expect(getAnswerState(students[0].stu_ans[0])).toBe("flagged");
    expect(selectSubmissionReview(students, questions, "", "review", "student_id").students).toHaveLength(1);
    const confirmed = [{ ...students[0], stu_ans: students[0].stu_ans.map(a => ({ ...a, review_status: "confirmed" as const })) }];
    expect(getSubmissionReviewStats(confirmed, questions).reviewCells).toBe(0);
    expect(selectSubmissionReview(confirmed, questions, "", "review", "student_id").students).toHaveLength(0);
    expect(selectSubmissionReview([{ ...confirmed[0], identity_status: "needs_review" }], questions, "", "review", "student_id").students).toHaveLength(1);
    expect(getAnswerState({ q_id: "q4", number: "q4", type: "concept", content: "", flag: ["recognition_failed"], review_status: "confirmed" })).toBe("flagged");
  });
  it("distinguishes required review from a claim of low accuracy", () => {
    expect(formatSubmissionFlag("recognition_needs_review", "zh-CN")).toBe("识别结果需对照原件核对");
    expect(formatSubmissionFlag("recognition_matching_review", "zh-CN")).toBe("请对照学生作答原文件，确认该题对应的题号。");
    expect(formatSubmissionFlag("external_annotation_present", "en-US")).toContain("not student answers");
    expect(formatSubmissionFlag("authorship_uncertain", "zh-CN")).toContain("归属不明");
    expect(formatSubmissionFlag("unfamiliar observation", "zh-CN")).toBe("建议对照原文件核对作答。");
  });

  it("retains source flags after review without keeping the cell pending", () => {
    const answer = { q_id: "q1", number: "1", type: "reasoning", content: "0*x=0", flag: ["recognition_needs_review"] };
    expect(getAnswerState(answer)).toBe("recognized");
    expect(getAnswerState({ ...answer, review_status: "confirmed" })).toBe("reviewed");
    expect(answer.flag).toEqual(["recognition_needs_review"]);
  });

  it("does not turn document-wide warnings or ordinary pending answers into risks", () => {
    const answers = Array.from({ length: 12 }, (_, index) => ({ q_id: `q${index}`, number: `${index}`, type: "reasoning", content: "Readable answer", flag: ["recognition_needs_review"] }));
    expect(answers.every(answer => answerReviewAttention(answer) === "none")).toBe(true);
    expect(answers.every(answer => getAnswerState(answer) === "recognized" && answerNeedsConfirmation(answer))).toBe(true);
    expect(studentNeedsAttention({ stu_id: "s1", stu_name: "Sample", stu_ans: answers }, answers.map(answer => ({ id: answer.q_id, label: answer.number, type: answer.type, stem: "" })))).toBe(false);
  });

  it.each(["very_low_confidence", "recognition_low_confidence", "low_confidence"])("retires uncalibrated %s from all review advice", (flag) => {
    const answer = { q_id: "q1", number: "1", type: "reasoning", content: "Readable answer", flag: [flag] };
    expect(answerReviewAttention(answer)).toBe("none");
    expect(answerReviewNotes(answer, "zh-CN")).toEqual([]);
    expect(answerReviewAttention({ ...answer, flag: ["recognition_failed"] })).toBe("blocking");
    expect(answerReviewAttention({ ...answer, flag: [], review_status: "pending" })).toBe("none");
    expect(answerReviewAttention({ ...answer, review_status: "confirmed" })).toBe("none");
  });

  it.each([0, .25, .5999, .6, .95])("uses real confidence instead of stale flags (%s)", recognition_confidence => {
    const answer = { q_id: "q1", number: "1", type: "reasoning", content: "Partial text retained", recognition_confidence, flag: ["low_confidence"] };
    expect(answerReviewAttention(answer)).toBe(recognition_confidence < .6 ? "advisory" : "none");
    expect(answerReviewAttention({ ...answer, flag: ["authorship_uncertain"] })).toBe("advisory");
    const incomplete = { ...answer, flag: ["recognition_manual_pending", "recognition_unprocessed_pages:2"] };
    expect(answerReviewAttention(incomplete)).toBe("blocking");
    expect(answerReviewNotes(incomplete, "en-US").map(note => note.severity).sort()).toEqual(recognition_confidence < .6 ? ["advisory", "blocking"] : ["blocking"]);
    expect(answerReviewNotes(incomplete, "en-US").some(note => note.label.includes("pages:2"))).toBe(false);
  });

  it.each(["calculation", "concept", "reasoning", "programming", "other"])("shows advice only on the low-confidence %s answer, across questions and students", type => {
    const scores = [[.96, .3], [.6, null]];
    const attention = scores.map(student => student.map((recognition_confidence, i) => {
      const answer = { q_id: `q${i}`, number: `${i}`, type, content: "Literal work",
        recognition_confidence, flag: ["recognition_low_confidence"] };
      const notes = answerReviewNotes(answer, "zh-CN");
      expect(notes).toHaveLength(recognition_confidence === .3 ? 1 : 0);
      return answerReviewAttention(answer);
    }));
    expect(attention).toEqual([["none", "advisory"], ["none", "none"]]);
  });

  it.each(["recognition_failed_pages:2", "recognition_unprocessed_pages:2"])("keeps server-projected page failure %s blocked after confirmation", (flag) => {
    const answer = { q_id: "q1", number: "1", type: "reasoning", content: "", flag: ["recognition_needs_review", flag, "recognition_failed"], review_status: "confirmed" as const };
    expect(answerReviewAttention(answer)).toBe("blocking");
    expect(getAnswerState(answer)).toBe("flagged");
  });
});

it("retains notices for the other answer module and requires an explicit confirmation", () => {
  const answer = { q_id: "q1", number: "1", type: "concept", content: "Visible work",
    review_status: "edited" as const, recognition_confidence: .2, flag: ["unclear_text", "question_identifier_conflict"] };
  for (const field of ["content", "assignment"] as const) {
    const saved = { ...answer, reviewed_field: field };
    const notes = answerReviewNotes(saved, "zh-CN");
    expect(notes).toHaveLength(1);
    expect(notes[0].label).toContain(field === "content" ? "题号" : "识别不清");
    expect(answerReviewAttention(saved)).toBe("advisory");
    expect(answerNeedsConfirmation(saved)).toBe(true);
  }
});
