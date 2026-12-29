import { createContext, useContext, useMemo, type ReactNode } from "react";
import { answerReviewNextBlocked } from "@/lib/reviewConfirmation";
import { Link, useSearchParams } from "react-router-dom";
import { useI18n } from "@/i18n/I18nProvider";
import { SortableTableHead, directionFor, type ColumnSort } from "@/components/ui/SortableTableHead";
import type { JobProgress, Correction, ProblemInfo, StudentAnswerInfo, Task, TaskCollection, TaskResultResponse } from "@/types";

export const base = "/tasks/student-work/";
export interface Head extends TaskCollection { suggested_model?: string; id: string; name: string; semester?: string; course_name: string; teacher: string; tags: string[] }
export interface Row {
  id: string; name: string; number: string; uploaded?: number; submitted?: number; revision: number;
  confirmed: boolean; needs_confirmation: boolean;
  recognition?: string; grading?: string; original_id?: string; guest: boolean; locked: boolean; factor: number; late: boolean; can_edit: boolean; review_until?: number; total?: number; raw_total?: number; cap: number;
  answers: StudentAnswerInfo[]; results: Correction[];
}
export interface Work { progress?: (JobProgress & { progress_percent?: number | null; eta_seconds?: number | null }) | null; task: Head; questions: ProblemInfo[]; rows: Row[]; revision: number }

export function canGrantRecognition(row: Row) {
  return row.locked && !row.grading && !!row.original_id && row.recognition === "failed";
}

export const canRetryRecognition = (row: Row) => canGrantRecognition(row) && row.can_edit;

export function status(row: Row, grading: boolean, zh: boolean) {
  if (!row.uploaded) return zh ? "未提交" : "Not submitted";
  if (canGrantRecognition(row)) return zh ? "识别失败 · 授权" : "Failed · Allow retry";
  if (row.recognition === "failed") return zh ? "识别失败" : "Recognition failed";
  if (!row.answers.length) return zh ? "识别中" : "Recognizing";
  if (!row.grading && row.answers.some(answerReviewNextBlocked)) return zh ? "需校对" : "Review needed";
  if (row.needs_confirmation) return zh ? "待确认提交" : "Awaiting confirmation";
  if (!grading && row.confirmed) return zh ? "已确认提交" : "Submitted";
  if (grading) {
    if (row.results.length) return row.grading === "partial_failed" ? (zh ? "部分失败" : "Partial") : (zh ? "已批改" : "Graded");
    if (["failed", "cancelled"].includes(row.grading ?? "")) return zh ? "批改失败" : "Failed";
    return row.grading ? (zh ? "批改中" : "Grading") : (zh ? "待批改" : "Not graded");
  }
  return row.grading || row.answers.every(a => a.review_status === "confirmed" || a.review_status === "edited")
    ? (zh ? "复核完成" : "Reviewed") : (zh ? "待复核" : "To review");
}

export const studentUrl = (task: string, step = "questions") => "/student?" + new URLSearchParams({ task, step });

interface Options {
  work: Work;
  student: boolean;
  step: "questions" | "upload" | "answers" | "results";
  refresh: () => Promise<unknown>;
  summary?: ReactNode;
  actions?: ReactNode;
  notice?: ReactNode;
  next: { label: string; href?: string; disabled?: boolean; onClick?: () => void };
}

// Adapt the authorized projection once. The six normal review pages own all
// rendering, filtering, editing, navigation and draft protection.
function useProjection({ work, student, step, refresh, ...slots }: Options) {
  const [params] = useSearchParams();
  const zh = useI18n().locale === "zh-CN";
  const taskId = work.task.id;
  const grading = step === "results";
  const rowId = params.get("row");
  const focus = params.get("focus");
  const rows = useMemo(() => new Map(work.rows.map(r => [r.id, r])), [work.rows]);
  const row = rowId ? rows.get(rowId) : undefined;
  const overviewParams = new URLSearchParams(params);
  for (const key of ["row", "focus", "question", "questionFilter", "retry"]) overviewParams.delete(key);
  const overview = "?" + overviewParams;
  const detail = (id?: string, q?: string | null) => {
    const next = new URLSearchParams(overview);
    if (id) next.set("row", id);
    if (q) next.set(step === "answers" ? "question" : "focus", q);
    return "?" + next;
  };
  const ready = (id: string) => !!rows.get(id)?.[grading ? "results" : "answers"].length;
  const number = (id: string) => rows.get(id)?.number || id;
  const state = (id: string) => {
    const item = rows.get(id);
    return item ? status(item, grading, zh) + (item.late ? zh ? " · 迟交" : " · Late" : "") : "";
  };
  const columns = {
    statuses: student ? undefined : work.rows.map(r => state(r.id)),
  };
  const { task, result } = useMemo(() => {
    const name = (r: Row) => r.name + (r.guest && !student ? (zh ? "(旁听)" : " (guest)") : "");
    const task: Task = {
      task_id: taskId, name: work.task.name, owner_id: "",
      status: "graded",
      workflow_revision: student ? work.rows[0].revision : work.revision,
      problem_count: work.questions.length, student_count: work.rows.length,
      created_at: 0, updated_at: 0, kb_docs: {}, kb_doc_count: 0,
      collection: work.task,
      problem_data: Object.fromEntries(work.questions.map(q => [q.q_id, q])),
      student_data: Object.fromEntries(work.rows.filter(r => !rowId || r.answers.length).map(r => [r.id, {
        stu_id: r.id, stu_name: name(r), stu_ans: r.answers, identity_status: "matched", source_id: r.original_id ? "student-" + r.id : undefined,
      }])),
    };
    const result: TaskResultResponse = {
      status: "completed", task_id: taskId, problem_data: task.problem_data, student_data: task.student_data,
      results: work.rows.filter(r => !rowId || r.results.length).map(r => ({
        student_id: r.id, student_name: name(r), total_cap: r.cap, corrections: r.results,
      })),
    };
    return { task, result };
  }, [work, rowId, zh, student, taskId]);
  const loaded = { isLoading: false, isFetching: false, isSuccess: true, isError: false, refetch: refresh } as const;
  return { ...slots, columns, step, student, work, row, rows, taskId, focus, overview, detail, ready, number, state, refresh,
    taskQuery: { ...loaded, data: task }, resultQuery: { ...loaded, data: result } };
}

const Context = createContext<ReturnType<typeof useProjection> | null>(null);
export function CollectionProvider({ children, ...options }: Options & { children: ReactNode }) {
  const value = useProjection(options);
  return <Context.Provider value={value}>{children}</Context.Provider>;
}
export const useCollection = () => useContext(Context);

export function CollectionHeading({ sort, onSort, layout }: { layout: { statusWidth?: number | string }; sort: ColumnSort | null; onSort: (key: string) => void }) {
  const collection = useCollection();
  const { locale } = useI18n();
  if (!collection || collection.student) return null;
  const zh = locale === "zh-CN";
  return <SortableTableHead style={{ width: layout.statusWidth }} className="whitespace-nowrap px-3" locale={locale} direction={directionFor(sort, "status")} onSort={() => onSort("status")}>
    {collection.step === "results" ? zh ? "批改状态" : "Grading" : zh ? "提交状态" : "Submission"}
  </SortableTableHead>;
}

export function CollectionStatus({ id }: { id: string }) {
  const collection = useCollection();
  if (!collection || collection.student) return null;
  const row = collection.rows.get(id);
  const label = collection.state(id);
  return <td className="whitespace-nowrap px-3 text-xs font-semibold">
    {row && canGrantRecognition(row)
      ? <Link className="text-primary underline" to={"?" + new URLSearchParams({ retry: id })}>{label}</Link>
      : label}
  </td>;
}
