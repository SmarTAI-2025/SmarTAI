import { describe, expect, it } from "vitest";
import { messages } from "./messages";

function placeholders(value: string) {
  return [...value.matchAll(/\{[^{}]+\}/g)].map((match) => match[0]).sort();
}

describe("interface translations", () => {
  it("keeps Chinese and English keys and placeholders aligned", () => {
    const chineseKeys = Object.keys(messages["zh-CN"]);
    const englishKeys = Object.keys(messages["en-US"]);

    expect(englishKeys).toEqual(chineseKeys);
    for (const key of chineseKeys) {
      const messageKey = key as keyof typeof messages["zh-CN"];
      expect(placeholders(messages["en-US"][messageKey])).toEqual(
        placeholders(messages["zh-CN"][messageKey]),
      );
    }
  });

  it("uses the shared workflow terminology and avoids parenthetical plurals", () => {
    const english = messages["en-US"];

    expect([
      english.newTaskStepUpload,
      english.newTaskStepQuestionReview,
      english.newTaskStepSubmissions,
      english.newTaskStepGradingSetup,
      english.newTaskStepGrading,
      english.newTaskStepReview,
      english.newTaskStepComplete,
    ]).toEqual([
      "Add Questions",
      "Review Questions",
      "Upload Submissions",
      "Review Submissions",
      "Run Grading",
      "Review Results",
      "Results & Analysis",
    ]);
    expect(Object.values(english).join("\n")).not.toMatch(/\b(?:model|item|case|task|problem|answer)\(s\)/i);
  });

  it("states the one-file-per-student boundary in both upload languages", () => {
    expect(messages["zh-CN"].submissionUploadFileContract).toContain("每位学生一份文件");
    for (const locale of ["zh-CN", "en-US"] as const) {
      expect(messages[locale].submissionUploadFileContract).toContain("20 MiB");
      expect(messages[locale].submissionUploadFileContract).toContain("150 MiB");
      expect(messages[locale].submissionUploadFileContract).toContain("200 MiB");
    }
    expect(messages["zh-CN"].submissionUploadFileContract).toContain("打包为 ZIP");
    expect(messages["zh-CN"].submissionUploadFileContract).toContain("合并 PDF 请先按学生拆分");
    expect(messages["en-US"].submissionUploadFileContract).toContain("one file per student");
    expect(messages["en-US"].submissionUploadFileContract).toContain("ZIP multiple files");
    expect(messages["en-US"].submissionUploadFileContract).toContain("Split combined PDFs by student first");
  });
});
