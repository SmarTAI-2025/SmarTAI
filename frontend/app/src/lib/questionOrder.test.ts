import { expect, it } from "vitest";
import { buildResultsModel } from "@/components/tasks/resultsModel";
import type { ProblemInfo, Task, TaskResultResponse } from "@/types";
import { compareQuestionLabels, sortQuestions } from "./questionOrder";
import { compareValues } from "./sortValues";
import { buildSubmissionQuestions } from "./submissionReview";

function problem(number: string, index: number, sourceOrder = true): ProblemInfo {
  return {
    q_id: `q${index + 1}`, number, stem: `Question ${index + 1}`, criterion: "", type: "", max_score: 10,
    ...(sourceOrder ? { question_structure: {
      contract_version: 1, scoring_unit: "major_question", major_number: number, major_order: index,
      shared_stem: "", subparts: [], structure_source: "deterministic", review_status: "confirmed",
    } } : {}),
  };
}

it("restores the seven scan question labels on legacy review data across the three stages", () => {
  const shuffled = ["二", "六", "七", "三", "四", "五", "一"].map((number, i) => problem(number, i, false));
  const task = { problem_data: Object.fromEntries(shuffled.map(row => [row.q_id, row])) } as Task;
  const expected = ["一", "二", "三", "四", "五", "六", "七"];
  expect(sortQuestions(shuffled).map(row => row.number)).toEqual(expected);
  expect(buildSubmissionQuestions(shuffled, []).map(row => row.label)).toEqual(expected);
  expect(buildResultsModel(task).problems.map(row => row.number)).toEqual(expected);
});

it("preserves intentionally nonascending source order and sorts review student IDs numerically", () => {
  const source = ["五", "第二章 / 十", "第二章 / 二", "五"].map((number, i) => problem(number, i));
  const shuffled = [source[3], source[1], source[0], source[2]];
  const task = { problem_data: Object.fromEntries(shuffled.map(row => [row.q_id, row])) } as Task;
  const result = { results: [
    { student_id: "S10", student_name: "A", corrections: [] },
    { student_id: "S2", student_name: "赵", corrections: [] },
    { student_id: "S1", student_name: "Z", corrections: [] },
  ] } as unknown as TaskResultResponse;
  const model = buildResultsModel(task, result, "id");
  expect(model.students.map(student => student.id)).toEqual(["S1", "S2", "S10"]);
  expect(model.questions.map(row => row.id)).toEqual(source.map(row => row.q_id));
  expect(buildSubmissionQuestions(shuffled, []).map(row => row.id)).toEqual(source.map(row => row.q_id));
});

it("sorts mixed numerals by chapter and question while keeping Chinese words in pinyin order", () => {
  expect(["第十章 / 一", "第二章第十题", "第二章 / ２", "Chapter 3 / 1"].sort(compareQuestionLabels))
    .toEqual(["第二章 / ２", "第二章第十题", "Chapter 3 / 1", "第十章 / 一"]);
  expect(["2.10", "1.10", "1.2", "2.2"].sort(compareQuestionLabels)).toEqual(["1.2", "1.10", "2.2", "2.10"]);
  expect(["十", "三", "十二", "2", "五"].sort((a, b) => compareValues(a, b, "desc")))
    .toEqual(["十二", "十", "五", "三", "2"]);
  expect(["张三", "一元方程", "二次函数", "三角函数", "七巧板"].sort((a, b) => compareValues(a, b)))
    .toEqual(["二次函数", "七巧板", "三角函数", "一元方程", "张三"]);
});
