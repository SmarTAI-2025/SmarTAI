import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { taskKeys } from "@/api/hooks/keys";
import { getProgrammingCases } from "@/api/tasks";
import { useCollection } from "./CollectionContext";
import { CaseNumberPicker } from "./CaseNumberPicker";
import { programmingCaseInput } from "@/lib/programmingCaseInput";
import type { ProgrammingJudge } from "@/types";

const verdictLabels: Record<string, [string, string]> = {
  AC: ["通过", "Accepted"],
  WA: ["答案错误", "Wrong answer"],
  CE: ["编译或语法错误", "Compilation or syntax error"],
  RE: ["运行错误", "Runtime error"],
  TLE: ["超时", "Time limit exceeded"],
  MLE: ["超出内存限制", "Memory limit exceeded"],
  OLE: ["超出输出限制", "Output limit exceeded"],
  PLE: ["超出进程数限制", "Process limit exceeded"],
};

const reasonLabels: Record<string, [string, string]> = {
  syntax_error: ["语法错误", "Syntax error"],
  compile_error: ["编译错误", "Compilation error"],
  link_error: ["链接错误", "Link error"],
  target_function_missing: ["缺少要求的函数", "Required function missing"],
  signature_mismatch: ["函数参数不匹配", "Function signature mismatch"],
};

function localizedLabel(code: string, zh: boolean, reason?: string) {
  const label = reason && Object.hasOwn(reasonLabels, reason) ? reasonLabels[reason]
    : Object.hasOwn(verdictLabels, code) ? verdictLabels[code] : undefined;
  return label?.[zh ? 0 : 1] ?? (zh ? "未分类判定" : "Unclassified verdict");
}

function ValueBlock({ label, value, zh }: { label: string; value: string | null; zh: boolean }) {
  return <div className="min-w-0">
    <p className="text-xs font-semibold text-muted-foreground">{label}</p>
    <pre className="mt-1.5 max-h-72 min-h-14 overflow-auto whitespace-pre-wrap [overflow-wrap:anywhere] rounded-md bg-slate-900 p-3 font-mono text-xs leading-5 text-slate-100">
      {value === null ? <span className="text-slate-400">{zh ? "未记录" : "Not recorded"}</span>
        : value === "" ? <span className="text-slate-400">{zh ? "（空）" : "(empty)"}</span> : value}
    </pre>
  </div>;
}

export function ProgrammingCaseDetails({ taskId, resultId, locale, active = false }: {
  taskId: string; resultId: string; locale: string; active?: boolean;
}) {
  const [opened, setOpened] = useState(active);
  useEffect(() => {
    if (active) setOpened(true);
  }, [active]);
  const zh = locale === "zh-CN";
  const collection = useCollection();
  const scope = !collection ? "batch" : collection.student ? "student" : "collection";
  const key = taskKeys.programmingCases(taskId, resultId);
  const query = useQuery({
    queryKey: collection ? [...key, scope] : key,
    queryFn: ({ signal }) => getProgrammingCases(taskId, resultId, signal, scope),
    enabled: active || opened,
  });
  if (!active && !opened) return <button type="button" onClick={() => setOpened(true)}
    className="mt-3 text-xs font-semibold text-primary hover:underline">{zh ? "查看测试样例结果" : "View test case results"}</button>;
  if (query.isError) return <p className="mt-3 text-xs text-muted-foreground" role="alert">
    {zh ? "无法加载测试样例结果。" : "Could not load test case results."}{" "}
    <button type="button" className="font-semibold text-primary hover:underline" onClick={() => void query.refetch()}>
      {zh ? "重试" : "Retry"}
    </button>
  </p>;
  if (query.isPending) return <p className="mt-3 text-xs text-muted-foreground" role="status">
    {zh ? "正在加载测试样例结果…" : "Loading test case results…"}
  </p>;
  const judge = query.data.programming_judge;
  return judge?.cases.length ? <ProgrammingJudgeResults key={judge.evidence_id} judge={judge} locale={locale} />
    : <p className="mt-3 text-xs text-muted-foreground">{zh ? "没有可查看的测试样例明细。" : "No test case details are available."}</p>;
}

export function ProgrammingJudgeResults({ judge, locale }: { judge: ProgrammingJudge; locale: string }) {
  const { cases, total_count: total } = judge;
  const [filter, setFilter] = useState("");
  const [number, setNumber] = useState<number>();
  const zh = locale === "zh-CN";
  const counts = new Map<string, number>();
  for (const row of cases) {
    const code = row.verdict;
    counts.set(code, (counts.get(code) ?? 0) + 1);
  }
  const visible = cases.filter(row => !filter || row.verdict === filter);
  const active = visible.find(row => row.case_number === number) ?? visible[0];
  if (!active) return null;
  return <section aria-label={zh ? "测试样例结果" : "Test case results"} className="mt-4 min-w-0 border-t pt-3">
    <h4 className="text-sm font-semibold text-foreground">{zh ? "测试样例结果" : "Test case results"}</h4>
    {total > cases.length && <p className="mt-1 text-xs text-muted-foreground">{zh
      ? `共 ${total} 例，公开 ${cases.length} 例` : `${cases.length} public cases of ${total} total`}</p>}
    <div className="my-3 flex flex-wrap items-end gap-2">
      <CaseNumberPicker key={filter} locale={locale} value={active.case_number} onChange={setNumber}
        options={visible.map(row => ({ number: row.case_number, label: [row.title, row.verdict].filter(Boolean).join(" · ") }))} />
      <label className="grid gap-1 text-xs font-semibold text-muted-foreground">
        {zh ? "判定状态" : "Verdict"}
        <select className="h-9 rounded-md border bg-card px-2 text-sm text-foreground focus-visible:outline-primary"
          value={filter} onChange={event => setFilter(event.target.value)}>
          <option value="">{zh ? "全部" : "All"} ({cases.length})</option>
          {Array.from(counts, ([key, total]) => <option value={key} key={key}>{key} · {localizedLabel(key, zh)} ({total})</option>)}
        </select>
      </label>
    </div>
    <div className="@container rounded-lg border bg-slate-50 p-3 dark:bg-slate-950/20">
      <div className="mb-3 flex flex-wrap items-center gap-2 text-xs">
        <strong className={active.passed ? "text-emerald-700 dark:text-emerald-400" : "text-amber-700 dark:text-amber-400"}>
          {active.verdict} · {localizedLabel(active.verdict, zh, active.exit_reason)}
        </strong>
        <span className="text-muted-foreground">{active.title || (zh ? `样例 ${active.case_number}` : `Case ${active.case_number}`)}</span>
        {active.visibility === "hidden" && <span className="text-muted-foreground">{zh ? "隐藏测试" : "Hidden test"}</span>}
        {active.io_mode === "function" && active.function_name && <code>{active.function_name}</code>}
      </div>
      <div className="grid gap-3 @min-[25rem]:grid-cols-2 @min-[44rem]:grid-cols-3">
        <div className="@min-[25rem]:col-span-2 @min-[44rem]:col-span-1"><ValueBlock zh={zh} label={zh ? "输入" : "Input"} value={programmingCaseInput(active)} /></div>
        <ValueBlock zh={zh} label={zh ? "期望输出" : "Expected output"} value={active.expected} />
        <ValueBlock zh={zh} label={zh ? "实际输出" : "Actual output"} value={active.actual} />
      </div>
      {active.io_mode === "function" && active.stdout && <div className="mt-3"><ValueBlock zh={zh} label="stdout" value={active.stdout} /></div>}
      {active.stdout_truncated && <p className="mt-2 text-xs text-muted-foreground">{zh ? "标准输出已截断" : "Standard output truncated"}</p>}
    </div>
  </section>;
}
