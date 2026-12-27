import { effortLabels } from "@/components/models/ByokModelSelect";
import { useMutation, useQuery } from "@tanstack/react-query";
import { ArrowRight, LoaderCircle } from "lucide-react";
import { useState } from "react";
import { Link, Navigate, useParams, useSearchParams } from "react-router-dom";
import { getAPIErrorCode, getJSON, postJSON } from "@/api/client";
import { useGradingSetup } from "@/api/hooks/gradingSetup";
import { useTask } from "@/api/hooks/tasks";
import { NewTaskStepper } from "@/components/new-task/NewTaskStepper";
import { CollectionReview, type Work } from "@/components/tasks/CollectionReview";
import { CopyCode } from "@/components/tasks/CopyCode";
import { Button } from "@/components/ui/Button";
import { Input } from "@/components/ui/Input";
import { useI18n } from "@/i18n/I18nProvider";
import { answerReviewNextBlocked } from "@/lib/reviewConfirmation";

export function CollectionRoute({ step, children }: { step: number; children: React.ReactNode }) {
  const { taskId, studentId, questionId } = useParams();
  const task = useTask(taskId);
  if (task.isLoading) return <LoaderCircle className="animate-spin"/>;
  if (!task.data?.collection || !taskId) return children;
  if (studentId) {
    const query = new URLSearchParams({ row: studentId, q: questionId ?? "" });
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
    mutationFn: (revisions: Record<string, number>) => postJSON<{queued:string[];blocked:string[]}>(path + "/grade", revisions),
    onSettled: refresh,
  });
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
  const pending = data.rows.filter(r => r.uploaded && !r.grading);
  const ready = pending.filter(r => r.answers.length && !r.answers.some(answerReviewNextBlocked));
  const title = step === 4 ? (zh ? "作答复核总览" : "Submission review") : step === 5 ? (zh ? "批改配置" : "Grading settings") : (zh ? "批改复核总览" : "Grading review");
  const saved = setup.data?.grading_setup;
  return <div className="w-full max-w-[1300px]">
    <div className="flex flex-wrap items-center justify-between gap-3">
      <div><h1 className="text-[30px] font-bold tracking-tight">{title}</h1><p className="mt-1 text-sm text-muted-foreground">{data.task.name}</p></div>
      {step !== 5 && <CopyCode code={data.task.code}/>}
    </div>
    <NewTaskStepper currentStep={step}/>
    <div className="mt-8 grid min-w-0 gap-5">
      {step === 5 ? <section className="grid gap-4 rounded-xl border bg-card p-6">
        <h2 className="text-lg font-semibold">{zh ? "全班批改配置已锁定" : "Class grading settings locked"}</h2>
        {saved?.selected_provider_ids.map(id => {
          const expert = setup.data?.available_experts.find(m => m.provider_id === id);
          return <p key={id}>{expert?.display_name || expert?.model || id} · {zh ? "推理强度" : "Reasoning"} {expert?.reasoning_effort ? effortLabels[expert.reasoning_effort][zh ? 0 : 1] : (zh ? "默认" : "Default")}</p>;
        })}
        <p className="text-sm text-muted-foreground">{zh ? "学生自行启动与教师统一启动使用相同的模型、题目、评分依据和参考资料。批改费用计入你的账号。" : "All grading uses the same settings, materials and your quota."}</p>
      </section> : <>
        {!row && <div className="flex flex-wrap items-center justify-between gap-3">
          <p className="text-sm font-medium">{zh ? "已提交 " : "Submitted "}{data.rows.filter(r => r.uploaded).length} / {data.rows.length}　{zh ? "已批改 " : "Graded "}{data.rows.filter(r => r.results.length).length}</p>
          {grading && <Button disabled={batch.isPending || ready.length === 0} onClick={() => {
            const message = zh ? "将锁定并批改 " + ready.length + " 份作答，使用你的模型额度。另有 " + (pending.length-ready.length) + " 份识别未完成或有红色复核项，暂时跳过。已开始批改的不会重复计费。确认继续？"
              : "Lock and grade " + ready.length + " submissions using your quota? " + (pending.length-ready.length) + " are not ready and will be skipped.";
            if (window.confirm(message)) batch.mutate(Object.fromEntries(ready.map(r => [r.id, r.revision])));
          }}>{batch.isPending ? (zh ? "提交中…" : "Starting…") : (zh ? "批改剩余作答" : "Grade remaining work")}</Button>}
        </div>}
        {!row && <p className="text-sm text-muted-foreground">{grading
          ? (zh ? "可随时批改剩余作答。开始后，学生不能再修改或换文件。已开始批改、识别未完成或有红色复核项的作答会自动跳过。" : "Grade remaining work anytime. This locks answers. Work in progress and required reviews are skipped.")
          : (zh ? "点击题目格查看作答和原件。只有学生可以修改或确认作答。截止后如有红色复核项，可在学生详情中授权限时校对。" : "Open a cell to view the original and answer. Only students can edit or confirm. After closing you can grant extra review time for required items.")}</p>}
        {batch.isSuccess && <p role="status">{zh ? "已加入批改队列 " : "Queued "}{batch.data.queued.length} · {zh ? "需先处理 " : "Needs attention "}{batch.data.blocked.length}</p>}
        {batch.isError && <p role="alert" className="text-sm text-danger">{getAPIErrorCode(batch.error) === "collection_grading_basis_changed" ? (zh ? "模型或评分依据已变化，已暂停新批改。请恢复发码时的配置。" : "Restore the original model and grading inputs to continue.") : (zh ? "请刷新核对已加入队列的作答，再重试剩余部分。" : "Refresh and retry the remaining work.")}</p>}
        {row && !grading && !row.grading && row.locked && row.answers.some(answerReviewNextBlocked) && <div className="flex flex-wrap items-center gap-3 rounded-xl border bg-card p-4 text-sm">
          <label htmlFor="until">{zh ? "允许该生校对至" : "Allow review until"}</label>
          <Input id="until" className="w-auto" type="datetime-local" step={60} value={until} onChange={e => setUntil(e.target.value)}/>
          <Button disabled={!until || Date.parse(until) <= Date.now() || grant.isPending} onClick={() => grant.mutate(row)}>{zh ? "授权校对" : "Allow corrections"}</Button>
          <p>{zh ? "保留原提交时间，只能修正识别文字，不能换文件。" : "Original time is retained. File replacement stays disabled."}</p>
          {row.review_until && row.review_until * 1000 > Date.now() && <p role="status">{zh ? "已授权至 " : "Allowed until "}{new Date(row.review_until * 1000).toLocaleString(locale, {dateStyle:"medium",timeStyle:"short"})}</p>}
          {grant.isError && <p role="alert">{zh ? "授权失败，请刷新核对复核状态。" : "Refresh to check review status."}</p>}
        </div>}
        <CollectionReview work={data} grading={grading} student={false} refresh={refresh}/>
      </>}
      {!row && <div className="flex justify-end gap-5 text-sm font-semibold text-primary">
        {step === 5 ? <Link className="inline-flex items-center gap-1" to={root + "/submission-code"}>
          {zh ? "查看作业码" : "View code"}<ArrowRight size={16}/>
        </Link> : <>
          {grading && <Link to={root + "/submissions"}>{zh ? "查看学生作答" : "View submissions"}</Link>}
          <Link className="inline-flex items-center gap-1" to={root + (step === 6 ? "/results" : "/review")}>{step === 6 ? (zh ? "学情分析与导出" : "Performance analysis") : (zh ? "批改复核" : "Review grading")}<ArrowRight size={16}/></Link>
        </>}
      </div>}
    </div>
  </div>;
}
