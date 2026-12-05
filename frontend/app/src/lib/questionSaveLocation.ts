import type { ProblemInfo, QuestionStemSave } from "@/types";

const fields = {
  number: ["题号", "Question number"], type: ["题型", "Question type"], stem: ["题干", "Question text"],
  reference_answer: ["标答", "Reference answer"], scoring: ["满分与评分标准", "Points and rubric"],
  solution_code: ["参考代码", "Reference code"], test_cases: ["测试样例", "Test cases"], confirm: ["复核确认", "Review confirmation"],
} as const;
export type QuestionSaveField = keyof typeof fields;
export function questionSaveAnchor(qId: string, field: QuestionSaveField) {
  return `question-save-${qId}-${field}`;
}

export function questionSaveLocation(taskId: string, problem: Pick<ProblemInfo, "q_id" | "number">,
  field: QuestionSaveField, locale: string, phase?: "linked" | "refreshing") {
  const zh = locale === "zh-CN";
  const name = fields[field][zh ? 0 : 1];
  const number = problem.number || problem.q_id;
  let status = zh ? "正在保存" : "Saving";
  if (phase === "refreshing") {
    status = zh ? "正在读取已保存的资料" : "Loading saved materials";
  } else if (phase === "linked") {
    status = field === "stem" || field === "type"
      ? (zh ? "正在保存并核对标答和评分标准" : "Saving and checking the reference answer and rubric")
      : (zh ? "正在核对关联资料" : "Checking related materials");
  } else if (field === "confirm") {
    status = zh ? "正在确认" : "Confirming";
  }
  return {
    label: `${zh ? `第 ${number} 题` : `Question ${number}`} · ${name} · ${status}`,
    href: `/tasks/${encodeURIComponent(taskId)}/questions/${encodeURIComponent(problem.q_id)}/content#${encodeURIComponent(questionSaveAnchor(problem.q_id, field))}`,
  };
}

export type PendingQuestionSave = { qId: string; field: NonNullable<QuestionStemSave["field"]>; readingSaved?: boolean };

export function linkedSaveLocations(taskId: string, problems: Record<string, ProblemInfo> | undefined,
  pending: PendingQuestionSave[], locale: string) {
  return pending.map(({ qId, field, readingSaved }) =>
    questionSaveLocation(taskId, problems?.[qId] ?? { q_id: qId, number: qId }, field, locale, readingSaved ? "refreshing" : "linked"));
}
