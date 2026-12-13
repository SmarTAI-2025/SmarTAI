import type { JobProgress } from "@/types";
import { recognitionIssueLabel, questionIssueSeverity } from "@/lib/reviewConfirmation";
import { questionIssueCodeLabel } from "@/lib/reviewLabels";

/** Same field-level explanations as the review pages, before manual handoff. */
export function QuestionPreparationDiagnostics({ progress, locale }: { progress: JobProgress; locale: string }) {
  const requiredRows = (progress.preparation_review ?? []).map(row => ({ ...row,
    issues: row.issues.filter(issue => questionIssueSeverity(issue) === "blocking").map(issue => ({ ...issue, severity: "blocking" as const })) })).filter(row => row.issues.length > 0);
  const rows = requiredRows.slice(0, 20);
  if (!rows.length) return null;
  const zh = locale === "zh-CN";
  const counts = progress.preparation_counts;
  const required = progress.preparation_review_summary?.blocking ?? requiredRows.length;
  return <section aria-label={zh ? "题目待处理详情" : "Question preparation details"} className="rounded-lg border bg-card p-4 text-sm">
    <h3 className="font-semibold">{zh ? `需要处理 ${required} 题` : `${required} questions need action`}</h3>
    {counts && <p className="mt-1 text-muted-foreground">{zh
      ? `已保存 ${counts.stems} 个题干、${counts.reference_answers} 份标答、${counts.rubrics} 份评分标准（共 ${counts.questions} 题）。`
      : `Saved ${counts.stems} question texts, ${counts.reference_answers} reference answers and ${counts.rubrics} rubrics (${counts.questions} questions).`}</p>}
    <ul className="mt-3 grid max-h-48 gap-3 overflow-y-auto">{rows.map(row => {
      const notes = new Map<string, string>();
      for (const issue of row.issues) {
        const unread = progress.error_detail === "material_ocr_confirmation_required"
          && issue.code === "generation_failed" && !issue.details?.provider_error_code
          && !issue.details?.invalid_fields && !issue.details?.reason && !issue.details?.rubric_review_draft;
        const missing = unread && issue.field === "rubric" ? (zh ? "评分标准待补全。" : "Complete the rubric.")
          : unread && issue.field === "programming_tests" ? (zh ? "测试样例待补全。" : "Complete the test cases.") : null;
        const label = missing ?? recognitionIssueLabel(issue, locale) ?? questionIssueCodeLabel(issue.code, locale);
        if (!notes.has(label) || issue.severity === "blocking") notes.set(label, issue.severity);
      }
      return <li key={row.q_id}><strong>{zh ? `第 ${row.number || "未编号"} 题` : `Question ${row.number || "unnumbered"}`}</strong>
        <ul className="mt-1 grid gap-1">{[...notes].sort((a, b) => Number(b[1] === "blocking") - Number(a[1] === "blocking")).map(([label, severity]) => <li key={label}
          className={severity === "blocking" ? "text-danger" : "text-amber-700 dark:text-amber-400"}>
          {severity === "blocking" ? (zh ? "需处理：" : "Required: ") : (zh ? "建议复核：" : "Suggested: ")}{label}
        </li>)}</ul>
      </li>;
    })}</ul>
    {required > rows.length && <p className="mt-3">{zh
      ? `这里显示 ${rows.length} 题；人工继续处理后可查看全部 ${required} 题的待处理事项。`
      : `Showing ${rows.length} questions; continue manually to see all ${required} questions needing action.`}</p>}
    <p className="mt-3 text-muted-foreground">{zh ? "可重试未完成项，或选择人工继续处理，保留已保存的资料。" : "Retry incomplete items or continue manually with saved materials."}</p>
  </section>;
}
