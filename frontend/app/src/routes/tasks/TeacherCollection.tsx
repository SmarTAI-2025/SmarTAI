import { effortLabels } from "@/components/models/ByokModelSelect";
import { useMutation, useQuery } from "@tanstack/react-query";
import { ArrowRight, LoaderCircle } from "lucide-react";
import { useState } from "react";
import { Link, Navigate, useParams, useSearchParams } from "react-router-dom";
import { getAPIErrorCode, getJSON, postJSON } from "@/api/client";
import { useGradingSetup } from "@/api/hooks/gradingSetup";
import { useTask } from "@/api/hooks/tasks";
import { NewTaskStepper } from "@/components/new-task/NewTaskStepper";
import { canGrantRecognition, CollectionProvider, type Work } from "@/components/tasks/CollectionContext";
import { LiveReview } from "@/components/tasks/LiveReview";
import { effectiveCorrectionScore } from "@/components/tasks/resultsModel";
import { confirmationRule, gradingModeLabel } from "@/components/tasks/CollectionSetup";
import { CopyCode } from "@/components/tasks/CopyCode";
import { Button } from "@/components/ui/Button";
import { Input } from "@/components/ui/Input";
import { useI18n } from "@/i18n/I18nProvider";
import { answerReviewNextBlocked } from "@/lib/reviewConfirmation";

export function CollectionRoute({ step, children }: { step: number; children: React.ReactNode }) {
  const { taskId, studentId, questionId } = useParams();
  const task = useTask(taskId);
  // The recovery page shares this query. Keep it mounted while it retries a failed initial read.
  if (task.isLoading && !task.isFetched) return <LoaderCircle className="animate-spin"/>;
  if (!task.data?.collection || !taskId) return children;
  if (studentId) {
    const query = new URLSearchParams({ row: studentId, focus: questionId ?? "" });
    return <Navigate replace to={"/tasks/" + taskId + (step === 4 ? "/submissions?" : "/review?") + query}/>;
  }
  return <Live key={taskId + step} taskId={taskId} step={step}/>;
}

function Live({ taskId, step }: { taskId: string; step: number }) {
  const { locale } = useI18n();
  const zh = locale === "zh-CN";
  const root = "/tasks/" + taskId;
  const path = root + "/collection";
  const [params] = useSearchParams();
  const [until, setUntil] = useState("");
  const work = useQuery({ queryKey: ["teacher-collection", taskId], queryFn: () => getJSON<Work>(path), refetchInterval: 3000 });
  const setup = useGradingSetup(taskId);
  const refresh = () => work.refetch();
  const batch = useMutation({
    mutationFn: ({ action, revisions }: { action: "grade" | "retry"; revisions: Record<string, number> }) =>
      postJSON<{queued:string[];blocked:string[]}>(path + "/" + action,
        action === "retry" ? { revisions, acknowledge_cost: true } : revisions),
    onSettled: refresh,
  });
  const startBatch = (action: "grade" | "retry", rows: Work["rows"]) =>
    batch.mutate({ action, revisions: Object.fromEntries(rows.map(r => [r.id, r.revision])) });
  const grant = useMutation({
    mutationFn: ({ id, revision }: {id: string; revision: number}) => {
      const body = new FormData();
      body.set("until", String(Date.parse(until)/1000)); body.set("revision", String(revision));
      return postJSON(path + "/" + encodeURIComponent(id) + "/review", body);
    },
    onSuccess: async () => { setUntil(""); await refresh(); },
  });
  const data = work.data;
  if (work.isError) return <Button onClick={() => void refresh()}>{zh ? "重新获取提交记录" : "Retry loading submissions"}</Button>;
  if (!data) return <LoaderCircle className="animate-spin"/>;
  const grading = step !== 4;
  const row = data.rows.find(r => r.id === params.get("row"));
  const retry = !row && data.rows.find(r => r.id === params.get("retry") && canGrantRecognition(r));
  const target = retry || (row && !grading && !row.grading && row.locked && row.answers.some(answerReviewNextBlocked) ? row : undefined);
  const pending = data.rows.filter(r => r.uploaded && !r.grading);
  const failed = data.rows.filter(r => r.grading === "failed" ||
    (r.grading === "partial_failed" && r.results.some(item => effectiveCorrectionScore(item) === null)));
  const ready = pending.filter(r => !r.needs_confirmation && r.answers.length && !r.answers.some(answerReviewNextBlocked));
  const title = zh ? "批改配置" : "Grading settings";
  const saved = setup.data?.grading_setup;
  if (step !== 5) return <CollectionProvider work={data} student={false}
    step={grading ? "results" : "answers"} refresh={refresh}
    next={grading
      ? { label: zh ? "查看结果分析" : "View Results & Analysis", href: root + "/results" }
      : { label: zh ? "复核批改" : "Review grading", href: root + "/review" }}
    actions={<><CopyCode code={data.task.code}/>{grading && <Button disabled={batch.isPending || ready.length === 0} onClick={() => {
            const message = zh ? "将锁定并批改 " + ready.length + " 份作答，使用你的模型额度。另有 " + (pending.length-ready.length) + " 份暂不符合批改条件，将跳过。已开始批改的不会重复计费。确认继续？"
              : "Lock and grade " + ready.length + " submissions using your quota? " + (pending.length-ready.length) + " are not ready and will be skipped.";
            if (window.confirm(message)) startBatch("grade", ready);
          }}>{batch.isPending && batch.variables.action === "grade" ? (zh ? "提交中…" : "Starting…") : (zh ? "批改剩余作答" : "Grade remaining work")}</Button>}
          {grading && failed.length > 0 && <Button variant="secondary" disabled={batch.isPending} onClick={() => {
            const message = zh
              ? `仅重试 ${failed.length} 份作答中批改失败的题目，保留已有成绩和教师终评。将使用发码时的模型和你的额度。上次请求可能已计费，此次重试可能重复计费。确认重试？`
              : `Retry failed questions in ${failed.length} submissions? Existing grades and teacher reviews are kept. The original model will use your quota. Earlier requests may already have been billed, so you may be charged again.`;
            if (window.confirm(message)) startBatch("retry", failed);
          }}>{batch.isPending && batch.variables.action === "retry" ? (zh ? "重试中…" : "Retrying…") : (zh ? "重试失败项" : "Retry failed items")}</Button>}</>}
    notice={<>
        {grading && !row && !data.task.allow_student_grading && <p className="mt-3 text-sm leading-6 text-muted-foreground">
          {confirmationRule(!!data.task.soft_due, !!data.task.hard_due, zh)}
          {zh ? "识别未完成或有红色复核项的作答将跳过。" : " Unfinished recognition and blocking review issues are skipped."}
        </p>}
        {batch.isSuccess && <p role="status">{zh ? "已加入批改队列 " : "Queued "}{batch.data.queued.length} · {zh ? "需先处理 " : "Needs attention "}{batch.data.blocked.length}</p>}
        {batch.isError && <p role="alert" className="text-sm text-danger">{getAPIErrorCode(batch.error) === "collection_grading_basis_changed" ? (zh ? "模型或评分依据已变化，已暂停新批改。请恢复发码时的配置。" : "Restore the original model and grading inputs to continue.") : (zh ? "请刷新核对已加入队列的作答，再重试剩余部分。" : "Refresh and retry the remaining work.")}</p>}
        {target && <div className="flex flex-wrap items-center gap-3 rounded-xl border bg-card p-4 text-sm">
          {retry && <strong>{target.name} · {target.number}</strong>}
          <label htmlFor="until">{retry ? (zh ? "允许重新识别至" : "Allow retry until") : (zh ? "允许该生校对至" : "Allow review until")}</label>
          <Input id="until" className="w-auto" type="datetime-local" step={60} value={until} onChange={e => setUntil(e.target.value)}/>
          <Button disabled={!until || Date.parse(until) <= Date.now() || grant.isPending} onClick={() => grant.mutate(target)}>{retry ? (zh ? "授权重新识别" : "Allow retry") : (zh ? "授权校对" : "Allow corrections")}</Button>
          <p>{retry
            ? (zh ? "学生确认费用后可重新识别原件一次。不能换文件，保留原提交时间。" : "The student can confirm charges and retry the same file once. Submission time stays unchanged.")
            : (zh ? "保留原提交时间，只能修正识别文字，不能换文件。" : "Original time is retained. File replacement stays disabled.")}</p>
          {target.review_until && target.review_until * 1000 > Date.now() && <p role="status">{zh ? "已授权至 " : "Allowed until "}{new Date(target.review_until * 1000).toLocaleString(locale, {dateStyle:"medium",timeStyle:"short"})}</p>}
          {grant.isError && <p role="alert">{zh ? "授权失败，请刷新核对复核状态。" : "Refresh to check review status."}</p>}
        </div>}
    </>}>
    <LiveReview />
  </CollectionProvider>;
  return <div className="w-full max-w-[1300px]">
    <div className="flex flex-wrap items-center justify-between gap-3">
      <div><h1 className="text-[30px] font-bold tracking-tight">{title}</h1><p className="mt-1 text-sm text-muted-foreground">{data.task.name}</p></div>
    </div>
    <NewTaskStepper currentStep={step}/>
    <div className="mt-8 grid min-w-0 gap-5">
      <section className="grid gap-4 rounded-xl border bg-card p-6">
        <h2 className="text-lg font-semibold">{zh ? "全班批改配置已锁定" : "Class grading settings locked"}</h2>
        {saved?.selected_provider_ids.map(id => {
          const expert = setup.data?.available_experts.find(m => m.provider_id === id);
          return <p key={id}>{expert?.display_name || expert?.model || id} · {zh ? "推理强度" : "Reasoning"} {expert?.reasoning_effort ? effortLabels[expert.reasoning_effort][zh ? 0 : 1] : (zh ? "默认" : "Default")}</p>;
        })}
        <p>{gradingModeLabel(data.task.allow_student_grading, zh)}</p>
        <p className="text-sm text-muted-foreground">{zh ? "全班使用相同的模型、题目、评分依据和参考资料。批改费用计入你的账号。" : "All grading uses the same settings, materials and your quota."}</p>
      </section>
      <div className="flex justify-end gap-5 text-sm font-semibold text-primary">
        <Link className="inline-flex items-center gap-1" to={root + "/submission-code"}>
          {zh ? "查看作业码" : "View code"}<ArrowRight size={16}/>
        </Link>
      </div>
    </div>
  </div>;
}
