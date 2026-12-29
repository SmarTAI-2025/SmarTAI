import { useMutation, useQuery } from "@tanstack/react-query";
import { ArrowLeft, ArrowUpDown, FileText } from "lucide-react";
import { useEffect, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { getJSON, putJSON } from "@/api/client";
import { loadSourcePreviewFile, sourcePreviewErrorCode } from "@/api/sourcePreview";
import { Button } from "@/components/ui/Button";
import { useI18n } from "@/i18n/I18nProvider";
import { answerReviewAttention, answerReviewQueueReason } from "@/lib/submissionReview";
import { AnswerReviewCard } from "@/routes/tasks/StudentAnswerReviewPage";
import { ReviewQuestionCard } from "@/routes/tasks/ReviewDetailPage";
import type { Correction, ProblemInfo, StudentAnswerInfo, TaskCollection, TaskResultResponse } from "@/types";
import type { SourceFileDescriptor, TaskSourceFiles } from "@/types/sourcePreview";
import { MatrixQueueWorkspace } from "./MatrixQueueWorkspace";
import { MatrixStatusCell } from "./MatrixStatusCell";
import { ReviewQueue, type ReviewQueueEntry } from "./ReviewQueue";
import { buildResultsModel } from "./resultsModel";
import { correctionReviewBlocked, correctionReviewNotes } from "./resultsReviewModel";
import { OriginalFilePreviewPanel } from "./OriginalFilePreviewPanel";

export const base = "/tasks/student-work/";
export interface Head extends TaskCollection { suggested_model?: string; id: string; name: string; semester?: string; course_name: string; teacher: string; tags: string[] }
export interface Row {
  id: string; name: string; number: string; uploaded?: number; submitted?: number; revision: number;
  recognition?: string; grading?: string; original_id?: string; guest: boolean; locked: boolean; factor: number; late: boolean; can_edit: boolean; review_until?: number; total?: number; raw_total?: number; cap: number;
  answers: StudentAnswerInfo[]; results: Correction[];
}
export interface Work { task: Head; questions: ProblemInfo[]; rows: Row[]; revision: number }

export function asResults(work: Work): TaskResultResponse {
  return { status: "completed", task_id: work.task.id,
    problem_data: Object.fromEntries(work.questions.map(q => [q.q_id, q])),
    student_data: Object.fromEntries(work.rows.map(r => [r.id, { stu_id: r.id, stu_name: r.name, stu_ans: r.answers }])),
    results: work.rows.filter(r => r.results.length).map(r => ({ student_id: r.id, student_name: r.name, total_cap: r.cap, corrections: r.results })),
  };
}

export function Files({ task, student, row }: { task: string; student: boolean; row?: Row }) {
  const { t, locale } = useI18n();
  const zh = locale === "zh-CN";
  const [selected, setSelected] = useState<string>();
  const sources = useQuery({
    queryKey: ["collection-files", student, task, row?.original_id],
    refetchInterval: selected ? 5000 : false,
    queryFn: async () => student ? getJSON<SourceFileDescriptor[]>(base + task + "/files")
      : Object.values((await getJSON<TaskSourceFiles>("/tasks/" + task + "/source-files")).submission_sources),
  });
  const files = sources.data?.filter(f => row ? f.file_id === row.original_id : !f.source_id?.startsWith("student-"));
  const file = files?.find(f => f.file_id === selected && f.status === "available");
  const [url, setUrl] = useState<string | null>(null);
  const [text, setText] = useState<string | null>(null);
  const preview = useQuery({
    queryKey: ["work-preview", student, task, file?.file_id], enabled: !!file, gcTime: 0,
    queryFn: () => loadSourcePreviewFile(task, file!, student), retry: false,
  });
  useEffect(() => {
    if (!preview.data) { setUrl(null); setText(null); return; }
    const local = URL.createObjectURL(preview.data);
    setUrl(local);
    let active = true;
    if (file?.preview_kind === "text") void preview.data.text().then(value => { if (active) setText(value); });
    return () => { active = false; URL.revokeObjectURL(local); };
  }, [preview.data, file?.preview_kind]);
  return <div className="grid gap-3">
    <div className="flex flex-wrap gap-2">{files?.map(f => <Button key={f.file_id} variant="secondary"
      disabled={f.status !== "available"} onClick={() => setSelected(f.file_id ?? undefined)}>
      <FileText size={16} /><span className="max-w-[220px] truncate">{f.display_name}</span>
      {f.status !== "available" && (zh ? "原件不可用" : "Unavailable")}
    </Button>)}</div>
    {sources.isError && <Button variant="secondary" onClick={() => void sources.refetch()}>{zh ? "重新获取原件" : "Retry files"}</Button>}
    {file && <div key={file.file_id} className="min-w-0 overflow-hidden rounded-xl border bg-card">
      <OriginalFilePreviewPanel descriptor={file} displayName={file.display_name} previewKind={file.preview_kind}
        loadState={preview.isError ? "error" : url ? "ready" : "loading"} errorCode={preview.error ? sourcePreviewErrorCode(preview.error) : null}
        previewUrl={url} previewText={text} onClose={() => setSelected(undefined)} onRetry={() => void preview.refetch()} t={t} />
    </div>}
  </div>;
}

export function status(row: Row, grading: boolean, zh: boolean) {
  if (!row.uploaded) return zh ? "未提交" : "Not submitted";
  if (row.recognition === "failed") return zh ? "识别失败" : "Recognition failed";
  if (!row.answers.length) return zh ? "识别中" : "Recognizing";
  if (grading) {
    if (row.results.length) return row.grading === "partial_failed" ? (zh ? "部分失败" : "Partial") : (zh ? "已批改" : "Graded");
    if (["failed", "cancelled"].includes(row.grading ?? "")) return zh ? "批改失败" : "Failed";
    return row.grading ? (zh ? "批改中" : "Grading") : (zh ? "待批改" : "Not graded");
  }
  return row.grading || row.answers.every(a => a.review_status === "confirmed" || a.review_status === "edited")
    ? (zh ? "复核完成" : "Reviewed") : (zh ? "待复核" : "To review");
}

export function CollectionReview({ work, student, grading, refresh }: {
  work: Work; student: boolean; grading: boolean; refresh: () => Promise<unknown>;
}) {
  const { locale } = useI18n();
  const zh = locale === "zh-CN";
  const [params, setParams] = useSearchParams();
  const [direction, sort] = useState(0);
  const rows = [...work.rows];
  const label = (row: Row) => row.name + (row.guest && !student ? (zh ? "(旁听)" : " (guest)") : "");
  const href = (id?: string, q?: string) => {
    const next = new URLSearchParams(params);
    if (id && q) { next.set("row", id); next.set("q", q); }
    else { next.delete("row"); next.delete("q"); }
    return "?" + next;
  };
  const current = rows.find(r => r.id === params.get("row"));
  const question = work.questions.find(q => q.q_id === params.get("q"));
  const list = (row: Row) => grading ? row.results : row.answers;
  if (current && question && list(current).some(a => a.q_id === question.q_id)) {
    return <div className="grid gap-4">
      <div className="flex flex-wrap items-center gap-3">
        <Link className="flex items-center gap-2 text-sm font-semibold text-primary" to={href()}><ArrowLeft size={16}/>{zh ? "返回总览" : "Overview"}</Link>
        <strong>{label(current)}</strong><span className="text-sm text-muted-foreground">{current.number}</span>
        {current.late && <span className="text-sm text-amber-700">{zh ? "迟交 · 整份作业最高分" : "Late · Overall score cap"} {Number((current.factor * 100).toFixed(2))}%</span>}
      </div>
      <Files task={work.task.id} student={student} row={current} />
      <Detail key={[current.id, question.q_id, grading].join("/")} work={work} row={current} question={question}
        student={student} grading={grading} refresh={refresh} navigate={q => setParams(href(current.id, q))} />
    </div>;
  }
  if (direction) rows.sort((a,b) => direction * status(a, grading, zh).localeCompare(status(b, grading, zh), locale));
  const queue: ReviewQueueEntry[] = [];
  // On phones the student’s name and status are already above the matrix.
  const compact = student ? "max-sm:[&_tr>*:nth-child(-n+3)]:hidden max-sm:[&_th]:py-3 sm:min-h-[330px]" : "min-h-[330px]";
  const matrix = <div className={"min-w-0 overflow-auto rounded-[10px] border bg-card " + compact}>
    <table className="w-full whitespace-nowrap text-left text-sm">
      <thead className="bg-muted/60 text-xs text-muted-foreground"><tr>
        <th className="px-4 py-4">{zh ? "姓名" : "Name"}</th><th className="px-3">{zh ? "学号 / 邮箱" : "ID / email"}</th>
        <th className="px-3"><button type="button" className="inline-flex items-center gap-1" onClick={() => sort(direction === 1 ? -1 : 1)}>
          {grading ? (zh ? "批改状态" : "Grading") : (zh ? "提交状态" : "Submission")}<ArrowUpDown size={14}/></button></th>
        {grading && <th className="px-3">{zh ? "总分 / 上限" : "Total / cap"}</th>}
        {work.questions.map(q => <th className="min-w-14 px-1 text-center" key={q.q_id}>{q.number}</th>)}
      </tr></thead>
      <tbody>{rows.map(row => <tr key={row.id} className="border-t hover:bg-muted/30">
        <td className="px-4 py-4 font-medium">{label(row)}</td><td className="px-3 text-muted-foreground">{row.number}</td>
        <td className="px-3 text-xs font-semibold">{status(row, grading, zh)}{row.late && (zh ? " · 迟交" : " · Late")}</td>
        {grading && <td className="px-3 font-semibold">{row.total ?? "—"} / {row.cap}</td>}
        {work.questions.map(q => {
          const result = row.results.find(a => a.q_id === q.q_id);
          const answer = row.answers.find(a => a.q_id === q.q_id);
          if (!(grading ? result : answer)) return <td key={q.q_id} className="text-center text-muted-foreground">—</td>;
          const attention = grading ? (result?.review_status === "pending" ? correctionReviewBlocked(result) ? "blocking" : "advisory" : "none") : answerReviewAttention(answer);
          const link = href(row.id, q.q_id);
          const title = label(row) + " · " + (zh ? "第 " + q.number + " 题" : "Q" + q.number);
          if (attention !== "none") queue.push({ key: link, title, severity: attention, href: link,
            reason: (grading && result ? correctionReviewNotes(result, locale)[0]?.label : answerReviewQueueReason(answer, locale)) || (zh ? "请核对" : "Check") });
          const resolved = (grading ? result : answer)?.review_status;
          return <td key={q.q_id} className="px-1 py-2"><MatrixStatusCell to={link} label={title + (grading ? " · " + result?.score + "/" + result?.max_score : "")}
            tone={attention === "blocking" ? "error" : attention === "advisory" ? "warning" : resolved === "confirmed" || resolved === "edited" ? "reviewed" : "ok"} /></td>;
        })}
      </tr>)}</tbody>
    </table>
    {!rows.length && <p className="p-10 text-center text-sm text-muted-foreground">{zh ? "还没有学生加入" : "No students yet"}</p>}
  </div>;
  return <MatrixQueueWorkspace matrix={matrix} queue={<ReviewQueue items={queue} confirmation={null} locale={locale} />} />;
}

function Detail({ work, row, question, grading, student, refresh, navigate }: {
  work: Work; row: Row; question: ProblemInfo; grading: boolean; student: boolean;
  refresh: () => Promise<unknown>; navigate: (q: string) => void;
}) {
  const { locale, t } = useI18n();
  const zh = locale === "zh-CN";
  const qid = question.q_id;
  const answer = row.answers.find(a => a.q_id === qid);
  const correction = row.results.find(a => a.q_id === qid);
  const [draft, edit] = useState<{ content: string; revision: number }>();
  const [score, setScore] = useState<{ score: string; comment: string; revision: number }>();
  const saved = { score: String(correction?.score ?? ""), comment: correction?.teacher_comment ?? "", revision: work.revision };
  const value = score ?? saved;
  const save = useMutation({
    mutationFn: (confirm: boolean) => student && !grading
      ? putJSON(base + work.task.id + "/answers/" + encodeURIComponent(qid), draft ?? { content: answer?.content, revision: row.revision })
      : putJSON("/tasks/" + work.task.id + "/reviews/" + encodeURIComponent(row.id) + "/" + encodeURIComponent(qid),
          { teacher_score: Number(value.score), teacher_comment: value.comment, expected_workflow_revision: value.revision, confirm }),
    onSuccess: async () => { await refresh(); edit(undefined); setScore(undefined); },
  });
  const error = save.isError ? (zh ? "保存失败，请刷新核对最新内容。" : "Could not save. Refresh to check the latest version.") : undefined;
  const move = (id: string) => {
    if ((!score && !draft) || window.confirm(zh ? "放弃本题未保存的修改？" : "Discard unsaved changes?")) navigate(id);
  };
  if (grading && correction) {
    const model = buildResultsModel(undefined, asResults({ ...work, rows: [row] }));
    const i = model.questions.findIndex(q => q.id === qid);
    const invalid = !value.score.trim() || !Number.isFinite(Number(value.score)) || Number(value.score) < 0 || Number(value.score) > correction.max_score;
    return <ReviewQuestionCard active taskId={work.task.id} locale={locale} question={model.questions[i]} student={{ ...model.students[0], id: row.number }}
      correction={correction} draft={value} previous={model.questions[i-1]} next={model.questions[i+1]} readOnly={student}
      dirty={!!score} saving={save.isPending} submitting={save.isPending} saveError={error}
      scoreError={invalid && !student ? (zh ? "请检查分数范围" : "Check the score") : undefined}
      onDraftChange={patch => setScore({ ...value, ...patch })} onSave={() => !student && !invalid && save.mutate(false)}
      onConfirm={() => !student && !invalid && save.mutate(true)} onNavigate={move} />;
  }
  const questions = work.questions.map(q => ({ id: q.q_id, label: q.number, stem: q.stem, type: q.type }));
  const index = questions.findIndex(q => q.id === qid);
  const readonly = !student || !row.can_edit;
  return <AnswerReviewCard perspective={student ? "student" : "teacher"} question={questions[index]} answer={answer} previous={questions[index-1]} next={questions[index+1]}
    draft={{ content: draft?.content ?? answer?.content ?? "" }} dirty={!!draft && draft.content !== answer?.content}
    editing={!!draft && !readonly} saving={save.isPending} savingContent={!!draft && save.isPending} confirming={!draft && save.isPending}
    assignmentDirty={false} locked={readonly || save.isPending} readOnly={readonly} showUnmatchedSourceAdvice={false}
    locale={locale} t={t} saveError={error} onNavigate={move} onCancel={() => edit(undefined)}
    onEdit={() => edit({ content: answer?.content ?? "", revision: row.revision })}
    onDraftChange={patch => edit(old => old && ({ ...old, ...patch }))}
    onSave={() => !readonly && save.mutate(false)} onConfirm={() => !readonly && save.mutate(true)} />;
}
