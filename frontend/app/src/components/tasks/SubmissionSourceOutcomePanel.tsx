import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  Loader2,
  Upload,
  UserRoundSearch,
} from "lucide-react";
import { useEffect, useState } from "react";
import { Link, useLocation } from "react-router-dom";
import { messages, type Locale } from "@/i18n/messages";
import { cn } from "@/lib/cn";
import { getSubmissionPageErrorLabel, getSubmissionSourceReasonCopy } from "@/lib/submissionSourceOutcomes";
import { useWorkflowTimeouts } from "@/providers/WorkflowTimeouts";
import { isWorkflowTimeout } from "@/lib/workflowTimeouts";
import type { SubmissionSourceOutcome, SubmissionSourceSummary } from "@/types";
import { answerReviewNotes } from "@/lib/reviewConfirmation";

export function SubmissionSourceOutcomePanel({
  summary,
  sources = [],
  locale,
  taskId,
  className,
  requiredOnly = false,
  pendingNotStarted = false,
}: {
  summary?: SubmissionSourceSummary;
  sources?: SubmissionSourceOutcome[];
  locale: Locale;
  taskId?: string;
  className?: string;
  requiredOnly?: boolean;
  pendingNotStarted?: boolean;
}) {
  const { hash } = useLocation();
  const sourceKey = sources.map(source => source.source_id).join(",");
  const [expandedSources, setExpandedSources] = useState<string | null>(null);
  const allFilesVisible = !requiredOnly || expandedSources === sourceKey;
  useEffect(() => {
    if (!hash.startsWith("#source-")) return;
    let id: string;
    try { id = decodeURIComponent(hash.slice(1)); } catch { return; }
    document.getElementById(id)?.scrollIntoView?.({ block: "center" });
  }, [hash, sourceKey]);
  const counts = summary ?? summarize(sources);
  if (counts.uploaded <= 0) return null;
  const hasTerminalAttention = counts.failed > 0 || counts.identity_needs_review > 0 || Boolean(counts.manual_review);
  const requiredAnswerCount = sources.reduce((total, source) => total + (source.answer_required_diagnostic_count
    ?? source.answer_diagnostics?.filter(answer => answerReviewNotes({ ...answer, type: "", content: answer.has_content ? "[present]" : "" }, locale)
      .some(note => note.severity === "blocking")).length ?? 0), 0);
  const hasQuestionWarnings = !requiredOnly && sources.some((source) => source.unknown_question_ids.length > 0);
  const hasAttention = hasTerminalAttention || requiredAnswerCount > 0 || hasQuestionWarnings;
  const ordered = sources.filter(source => !requiredOnly || source.status === "failed"
    || source.status === "identity_needs_review" || source.status === "manual_review"
    || source.answer_diagnostics?.some(answer => answerReviewNotes({ ...answer, type: "", content: answer.has_content ? "[present]" : "" }, locale)
      .some(note => note.severity === "blocking"))).sort((left, right) => {
    const priority = (item: SubmissionSourceOutcome) => (
      item.status === "failed" ? 0
        : item.status === "identity_needs_review" || item.status === "manual_review" ? 1
          : item.status === "processing" ? 2 : 3
    );
    return priority(left) - priority(right) || left.file_name.localeCompare(right.file_name);
  });
  let remainingAnswers = 20;
  const visibleSources = requiredOnly ? ordered.slice(0, allFilesVisible ? ordered.length : 20).map(source => {
    const requiredAnswers = (source.answer_diagnostics ?? []).filter(answer => answerReviewNotes({ ...answer, type: "", content: answer.has_content ? "[present]" : "" }, locale)
      .some(note => note.severity === "blocking"));
    const answerLimit = Math.min(requiredAnswers.length, remainingAnswers);
    remainingAnswers -= answerLimit;
    return { source, answerLimit };
  }) : ordered.map(source => ({ source, answerLimit: undefined }));

  return (
    <section
      aria-labelledby="submission-source-outcomes-title"
      className={cn("rounded-[10px] border bg-card px-4 py-4 sm:px-5", className)}
    >
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="min-w-0">
          <h2 id="submission-source-outcomes-title" className="text-sm font-bold text-foreground">
            {tx(locale, "本批文件识别结果", "Submission source results")}
          </h2>
          <p className="mt-1 text-xs leading-5 text-muted-foreground">
            {equation(counts, locale, pendingNotStarted)}
            {requiredAnswerCount > 0
              ? tx(locale, `。有 ${requiredAnswerCount} 条作答需要逐题核对。`, `. ${requiredAnswerCount} ${requiredAnswerCount === 1 ? "response needs" : "responses need"} action. Review each answer.`)
              : hasTerminalAttention
                ? tx(locale, "。请查看下方原因并处理。", ". Review the details below to continue.")
              : hasQuestionWarnings
                ? tx(locale, "。部分成功文件还包含未匹配题号，请展开核对。", ". Some recognized files also contain unmatched question IDs; expand the list to review them.")
              : tx(locale, "。", ".")}
          </p>
        </div>
        {taskId && (hasTerminalAttention || hasQuestionWarnings) && !counts.manual_review ? (
          <Link
            to={`/tasks/${taskId}/submissions/upload`}
            className="inline-flex h-9 shrink-0 items-center justify-center gap-2 rounded-md border bg-card px-3 text-xs font-semibold text-foreground outline-none hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring"
          >
            <Upload aria-hidden="true" className="h-3.5 w-3.5" />
            {tx(locale, "重新选择文件", "Choose files again")}
          </Link>
        ) : null}
      </div>

      <div className="mt-3 flex flex-wrap gap-2" aria-label={tx(locale, "识别结果统计", "Recognition totals")}>
        <CountBadge tone="success" label={tx(locale, "成功", "Parsed")} value={counts.parsed} />
        <CountBadge tone="danger" label={tx(locale, "失败", "Failed")} value={counts.failed} />
        <CountBadge tone="warning" label={tx(locale, "身份待确认", "Identity review")} value={counts.identity_needs_review} />
        {counts.manual_review ? <CountBadge tone="warning" label={tx(locale, "待人工处理", "Manual review")} value={counts.manual_review} /> : null}
        {counts.pending > 0 ? (
          <CountBadge tone="neutral" label={pendingNotStarted ? tx(locale, "未开始", "Not started") : tx(locale, "处理中", "Processing")} value={counts.pending} />
        ) : null}
      </div>

      {ordered.length > 0 ? (
        <details className="group mt-4" open={hasAttention}>
          <summary className="flex cursor-pointer list-none items-center justify-between gap-3 rounded-md bg-slate-50 px-3 py-2 text-xs font-semibold text-foreground outline-none hover:bg-slate-100 focus-visible:ring-2 focus-visible:ring-ring dark:bg-slate-900/50 dark:hover:bg-slate-900 [&::-webkit-details-marker]:hidden">
            <span>
              {hasAttention
                ? tx(locale, "查看每份文件及具体原因", "Review every file and its exact reason")
                : tx(locale, "查看每份文件", "Review every file")}
            </span>
            <ChevronDown aria-hidden="true" className="h-4 w-4 shrink-0 transition-transform group-open:rotate-180" />
          </summary>
          <ol className={cn("mt-2 space-y-2 overflow-y-auto pr-1", requiredOnly ? "max-h-[260px]" : "max-h-[520px]")}>
            {visibleSources.map(({ source, answerLimit }) => (
              <SourceOutcomeRow key={source.source_id} source={source} locale={locale} requiredOnly={requiredOnly} answerLimit={answerLimit} />
            ))}
          </ol>
          {requiredOnly && ordered.length > 20 ? (
            <button type="button" className="mt-2 text-xs font-medium text-primary underline"
              aria-expanded={allFilesVisible} onClick={() => setExpandedSources(allFilesVisible ? null : sourceKey)}>
              {allFilesVisible ? tx(locale, "只显示前 20 份文件", "Show the first 20 files")
                : tx(locale, `查看全部 ${ordered.length} 份文件`, `Show all ${ordered.length} files`)}
            </button>
          ) : null}
        </details>
      ) : null}
    </section>
  );
}

function SourceOutcomeRow({ source, locale, requiredOnly, answerLimit }: { source: SubmissionSourceOutcome; locale: Locale; requiredOnly: boolean; answerLimit?: number }) {
  const diagnostics = (source.answer_diagnostics ?? []).map(answer => ({ answer,
    notes: answerReviewNotes({ ...answer, type: "", content: answer.has_content ? "[present]" : "" }, locale, true)
      .filter(note => !requiredOnly || note.severity === "blocking") })).filter(item => item.notes.length > 0);
  const shown = answerLimit === undefined ? diagnostics : diagnostics.slice(0, answerLimit);
  const diagnosticCount = requiredOnly ? source.answer_required_diagnostic_count ?? diagnostics.length
    : source.answer_diagnostic_count ?? diagnostics.length;
  const limits = useWorkflowTimeouts(source.status !== "manual_review" && source.resolution_status !== "manual_resolved"
    && isWorkflowTimeout(source.reason_code ?? source.internal_status));
  const copy = getSubmissionSourceReasonCopy(source, locale, limits);
  const Icon = source.status === "parsed"
    ? CheckCircle2
    : source.status === "identity_needs_review" || source.status === "manual_review"
      ? UserRoundSearch
      : source.status === "processing"
        ? Loader2
        : AlertTriangle;
  const tone = source.status === "parsed"
    ? "text-emerald-700 bg-emerald-50 dark:bg-emerald-950/40 dark:text-emerald-200"
    : source.status === "identity_needs_review" || source.status === "manual_review"
      ? "text-amber-700 bg-amber-50 dark:bg-amber-950/40 dark:text-amber-200"
      : source.status === "processing"
        ? "text-muted-foreground bg-slate-100 dark:bg-slate-800"
        : "text-red-700 bg-red-50 dark:bg-red-950/40 dark:text-red-200";

  return (
    <li id={`source-${source.source_id}`} className="scroll-mt-24 rounded-lg border px-3 py-3">
      <div className="flex items-start gap-3">
        <span className={cn("mt-0.5 inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full", tone)}>
          <Icon aria-hidden="true" className={cn("h-4 w-4", source.status === "processing" && "animate-spin")} />
        </span>
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
            <h3 className="min-w-0 break-all text-xs font-bold text-foreground">{source.file_name}</h3>
            <span className="shrink-0 text-[10px] text-muted-foreground">
              {source.content_type === "application/pdf" ? "PDF" : source.content_type?.startsWith("image/") ? tx(locale, "图片", "Image") : source.content_type?.startsWith("text/") ? tx(locale, "文本", "Text") : tx(locale, "文件", "File")}{source.size_bytes != null && ` · ${formatBytes(source.size_bytes, locale)}`}
            </span>
          </div>
          <p className="mt-1 text-xs font-semibold text-foreground">{copy.title}</p>
          {source.requires_identity_review ? (
            <p className="mt-1 text-xs font-medium text-red-700 dark:text-red-300">{messages[locale].submissionReviewQueueIdentity}</p>
          ) : null}
          <p className="mt-1 text-[11px] leading-5 text-muted-foreground">{copy.description}</p>
          {copy.nextStep ? (
            <p className="mt-1 text-[11px] font-medium leading-5 text-foreground">
              {tx(locale, "建议：", "Next: ")}{copy.nextStep}
            </p>
          ) : null}
          {source.page_diagnostics ? <PageDiagnostics source={source} locale={locale} /> : null}
          {source.status === "failed" && source.matched_answer_count > 0 ? (
            <p className="mt-1 text-xs text-muted-foreground">
              {tx(locale, `已匹配 ${source.matched_answer_count} 条作答`, `${source.matched_answer_count} ${source.matched_answer_count === 1 ? "response" : "responses"} matched`)}
            </p>
          ) : null}
          {source.student_candidate ? <p className="mt-1 text-xs text-muted-foreground">{tx(locale, "已识别身份：", "Recognized identity: ")}{source.student_candidate}</p> : null}
          {diagnosticCount > 0 ? <p className="mt-2 text-xs font-medium">{tx(locale, `${diagnosticCount} 条作答需要关注`, `${diagnosticCount} ${diagnosticCount === 1 ? "response needs" : "responses need"} attention`)}</p> : null}
          {shown.map(({ answer, notes }, index) => {
            return notes.length ? <div key={`${answer.q_id}:${index}`} className="mt-2 rounded-md border px-3 py-2 text-xs leading-5">
              <strong>{tx(locale, `第 ${answer.number || answer.q_id} 题`, `Question ${answer.number || answer.q_id}`)}</strong>
              {notes.map(note => <p key={note.label} className={note.severity === "blocking" ? "text-red-700 dark:text-red-300" : "text-amber-700 dark:text-amber-300"}>
                {tx(locale, note.severity === "blocking" ? "需处理：" : "建议复核：", note.severity === "blocking" ? "Required: " : "Suggested: ")}{note.label}
              </p>)}
            </div> : null;
          })}
          {diagnosticCount > shown.length ? <p className="mt-1 text-xs text-muted-foreground">{tx(locale, "这里先列出部分问题，进入复核可查看全部。", "Some issues are shown here. Open review to see them all.")}</p> : null}
          {!requiredOnly && source.unknown_question_ids.length > 0 && source.reason_code !== "no_matching_answer" ? (
            <p className="mt-1 rounded-md bg-amber-50 px-2 py-1.5 text-[11px] font-medium leading-5 text-amber-800 dark:bg-amber-950/35 dark:text-amber-200">
              {tx(locale, "同时发现未匹配题号：", "Also found unmatched question IDs: ")}
              {source.unknown_question_ids.join(locale === "zh-CN" ? "、" : ", ")}
            </p>
          ) : null}
          {source.reason_code || source.failure_phase ? (
            <details className="mt-2">
              <summary className="w-fit cursor-pointer text-[10px] font-medium text-muted-foreground outline-none hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring">
                {tx(locale, "诊断信息", "Diagnostic details")}
              </summary>
              <dl className="mt-1.5 grid gap-x-4 gap-y-1 rounded-md bg-slate-50 px-2.5 py-2 text-[10px] dark:bg-slate-950/40 sm:grid-cols-2">
                <TechnicalRow label={tx(locale, "处理结果", "Resolution")} value={source.resolution_status === "identity_resolved" ? tx(locale, "教师已确认身份", "Identity confirmed by teacher") : source.resolution_status === "manual_review" ? tx(locale, "等待人工处理", "Awaiting manual review") : source.resolution_status === "manual_resolved" ? tx(locale, "教师已完成处理", "Resolved by the teacher") : null} />
                <TechnicalRow label={tx(locale, "可直接重试", "Retryable")} value={source.retryable ? tx(locale, "是", "Yes") : tx(locale, "否", "No")} />
              </dl>
            </details>
          ) : null}
        </div>
      </div>
    </li>
  );
}

function PageDiagnostics({ source, locale }: { source: SubmissionSourceOutcome; locale: Locale }) {
  const pages = source.page_diagnostics!;
  const format = (numbers: number[]) => numbers.length ? numbers.join(locale === "zh-CN" ? "、" : ", ") : tx(locale, "无", "None");
  const incomplete = pages.failed_pages.length > 0 || pages.unprocessed_pages.length > 0;
  return <div className="mt-2 rounded-md border bg-slate-50 px-3 py-2 text-[11px] leading-5 dark:bg-slate-950/40">
    <p className="font-semibold text-foreground">{tx(locale, `页面读取情况（共 ${pages.total_pages} 页）`, `Page reading status (${pages.total_pages} total)`)}</p>
    <dl className="mt-1 text-muted-foreground">
      <div><dt className="inline">{tx(locale, "读取成功页码：", "Successfully read pages: ")}</dt><dd className="inline">{format(pages.processed_pages)}</dd></div>
      <div><dt className="inline">{tx(locale, "读取失败页码：", "Failed pages: ")}</dt><dd className="inline">{format(pages.failed_pages)}</dd></div>
      <div><dt className="inline">{tx(locale, "尚未读取页码：", "Unread pages: ")}</dt><dd className="inline">{format(pages.unprocessed_pages)}</dd></div>
    </dl>
    {pages.page_errors.length > 0 ? <ul className="mt-1 text-red-700 dark:text-red-200">{pages.page_errors.map((error, index) => <li key={`${error.page}-${index}`}>{getSubmissionPageErrorLabel(source, error, locale)}</li>)}</ul> : null}
    {incomplete ? <p className="mt-1 font-medium text-foreground">{pages.processed_pages.length > 0
      ? tx(locale, "成功页结果已保留；文件与模型设置未变时，重试会复用可用结果，补读其余页面。", "Successful page results are retained. If the file and model settings are unchanged, retry reuses eligible results and reads the remaining pages.")
      : tx(locale, "文件与模型设置未变时，重试会补读未成功页。", "If the file and model settings are unchanged, retry reads the unsuccessful pages.")}</p> : null}
  </div>;
}

function TechnicalRow({ label, value }: { label: string; value?: string | null }) {
  if (!value) return null;
  return (
    <div className="grid grid-cols-[max-content_minmax(0,1fr)] gap-2">
      <dt className="text-muted-foreground">{label}</dt>
      <dd className="min-w-0 break-all font-mono text-foreground">{value}</dd>
    </div>
  );
}

function CountBadge({
  label,
  value,
  tone,
}: {
  label: string;
  value: number;
  tone: "success" | "danger" | "warning" | "neutral";
}) {
  return (
    <span className={cn(
      "inline-flex min-h-7 items-center gap-1.5 rounded-full px-2.5 text-[11px] font-semibold",
      tone === "success" && "bg-emerald-50 text-emerald-700 dark:bg-emerald-950/40 dark:text-emerald-200",
      tone === "danger" && "bg-red-50 text-red-700 dark:bg-red-950/40 dark:text-red-200",
      tone === "warning" && "bg-amber-50 text-amber-700 dark:bg-amber-950/40 dark:text-amber-200",
      tone === "neutral" && "bg-slate-100 text-muted-foreground dark:bg-slate-800",
    )}>
      {label}<strong className="font-mono text-xs">{value}</strong>
    </span>
  );
}

function summarize(sources: SubmissionSourceOutcome[]): SubmissionSourceSummary {
  return {
    uploaded: sources.length,
    parsed: sources.filter((item) => item.status === "parsed").length,
    failed: sources.filter((item) => item.status === "failed").length,
    identity_needs_review: sources.filter((item) => item.status === "identity_needs_review").length,
    manual_review: sources.filter((item) => item.status === "manual_review").length,
    pending: sources.filter((item) => item.status === "processing").length,
  };
}

function equation(summary: SubmissionSourceSummary, locale: Locale, pendingNotStarted: boolean): string {
  let base = locale === "en-US"
    ? `${summary.uploaded} uploaded = ${summary.parsed} parsed + ${summary.failed} failed + ${summary.identity_needs_review} identity review`
    : `${summary.uploaded} 份上传 = ${summary.parsed} 份成功 + ${summary.failed} 份失败 + ${summary.identity_needs_review} 份身份待确认`;
  if (summary.manual_review) base += locale === "en-US" ? ` + ${summary.manual_review} manual review` : ` + ${summary.manual_review} 份待人工处理`;
  if (!summary.pending) return base;
  if (pendingNotStarted) return locale === "en-US" ? `${base} + ${summary.pending} not started` : `${base} + ${summary.pending} 份未开始`;
  return locale === "en-US" ? `${base} + ${summary.pending} processing` : `${base} + ${summary.pending} 份处理中`;
}

function formatBytes(value: number, locale: Locale): string {
  if (!Number.isFinite(value) || value < 0) return "—";
  return new Intl.NumberFormat(locale, {
    style: "unit",
    unit: value >= 1024 * 1024 ? "megabyte" : value >= 1024 ? "kilobyte" : "byte",
    unitDisplay: "short",
    maximumFractionDigits: 1,
  }).format(value >= 1024 * 1024 ? value / (1024 * 1024) : value >= 1024 ? value / 1024 : value);
}

function tx(locale: Locale, zh: string, en: string): string {
  return locale === "en-US" ? en : zh;
}
