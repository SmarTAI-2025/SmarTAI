import type { ProblemInfo } from "@/types";
import { chineseNumberSortKey, compareText } from "./sortValues";

function questionNumberKey(label: string): string {
  const text = chineseNumberSortKey(label.normalize("NFKC").trim());
  const number = text
    .replace(/(?:第\s*(\d+)\s*(?:章|[节節]|部分|[单單]元)|(?:chapter|section|part|unit)\s+(\d+))\s*[/.:、-]?\s*/giu,
      (_match, chinese, english) => `${chinese ?? english}.`)
    .replace(/(?:^|(?<=\.))(?:第\s*|(?:question|problem|q)\s*)(?=\d)/giu, "")
    .replace(/\s*(?:[大小]?[题題])?[.、:。]?$/u, "")
    .replace(/\s*([./-])\s*/g, ".");
  return /^\d+(?:\.\d+)*$/.test(number) ? number : text;
}

/** Compare printed question numbers for explicit sorting and legacy data. */
export function compareQuestionLabels(left: string, right: string): number {
  return compareText(questionNumberKey(left), questionNumberKey(right));
}

/** The saved source position wins when the task has a complete order. */
export function sortQuestions(problems: ProblemInfo[]): ProblemInfo[] {
  const positions = problems.map(problem => problem.question_structure?.major_order ?? -1);
  const hasSourceOrder = positions.every(position => Number.isInteger(position) && position >= 0)
    && new Set(positions).size === problems.length;
  if (hasSourceOrder) {
    return problems.map((problem, index) => ({ problem, position: positions[index] }))
      .sort((left, right) => left.position - right.position)
      .map(({ problem }) => problem);
  }
  return [...problems].sort((left, right) => compareQuestionLabels(
    left.number?.trim() || left.q_id, right.number?.trim() || right.q_id,
  ) || compareText(left.q_id, right.q_id));
}
