import { StudentIdentity } from "@/components/auth/StudentIdentity";
import { useMutation, useQuery } from "@tanstack/react-query";
import { ArrowLeft, ArrowRight, GraduationCap } from "lucide-react";
import { lazy, useState } from "react";
import { Link, Navigate, useSearchParams } from "react-router-dom";
import { getAPIErrorCode, getJSON, normalizeAPIError, postJSON } from "@/api/client";
import { listStudentWork } from "@/api/tasks";
import { useStageProviders } from "@/api/hooks";
import { CollectionProvider, base, canRetryRecognition, studentUrl as url, type Head, type Work } from "@/components/tasks/CollectionContext";
import { LiveReview } from "@/components/tasks/LiveReview";
import { dateTime } from "@/components/tasks/CollectionSetup";
import { Button } from "@/components/ui/Button";
import { Input } from "@/components/ui/Input";
import { useI18n } from "@/i18n/I18nProvider";
import { enabledStageProviders } from "@/lib/modelPresentation";
import { answerReviewNextBlocked } from "@/lib/reviewConfirmation";
import { userFacingError } from "@/lib/taskActionGuards";
import { SubmissionFilePicker, SubmissionUploadAction, SubmissionUploadLayout } from "./tasks/AddSubmissionsPage";
import { QuestionPreparationDetailPage, QuestionPreparationOverviewPage } from "./tasks/reviewPages";
import { ExpertsPage } from "./ExpertsPage";

const RecognitionProgress = lazy(() => import("./tasks/SubmissionRecognitionProgressPage").then(m => ({ default: m.StudentRecognitionProgress })));
const GradingProgress = lazy(() => import("./tasks/GradingProgressPage").then(m => ({ default: m.StudentGradingProgress })));

const panel = "grid gap-5 rounded-xl border bg-card p-6 sm:p-8";
const back = "inline-flex items-center gap-2 text-sm font-semibold text-primary";
function Deadline({ head }: { head: Head }) {
  const { locale } = useI18n();
  const zh = locale === "zh-CN";
  return <div className="flex flex-wrap gap-x-6 gap-y-1 text-sm text-muted-foreground">
      {head.soft_due && <span>{zh ? "迟交起始 " : "Late from "}{dateTime(head.soft_due, locale)} · {zh ? "最高得分 " : "Maximum "}{Number((head.late_factor*100).toFixed(2))}%</span>}
      <span>{head.hard_due ? (zh ? "停止提交 " : "Closes ") + dateTime(head.hard_due, locale) : (zh ? "无硬性截止时间" : "No closing time")}</span>
    </div>;
}

function Header({ head }: { head: Head }) {
  return <div className="grid gap-2">
    <div className="flex flex-wrap items-center gap-2 text-sm font-medium text-muted-foreground">
      {[head.semester, head.course_name, ...head.tags, head.teacher].filter(Boolean).join(" · ")}
    </div>
    <h1 className="text-2xl font-bold tracking-tight">{head.name}</h1>
    <Deadline head={head}/>
  </div>;
}

function Join() {
  const zh = useI18n().locale === "zh-CN";
  const [, setParams] = useSearchParams();
  const [code, setCode] = useState("");
  const mine = useQuery({ queryKey: ["student-work"], queryFn: listStudentWork });
  const lookup = useMutation({ mutationFn: () => postJSON<Head>(base + "lookup", { code: code.trim() }) });
  const join = useMutation({ mutationFn: () => postJSON<Head>(base + "join", { code: lookup.data?.code }),
    onSuccess: head => setParams({ task: head.id, step: "questions" }) });
  return <div className="mx-auto grid max-w-3xl gap-6 pt-4 sm:pt-12">
    <h1 className="flex items-center gap-2 text-2xl font-bold"><GraduationCap className="text-primary" />{zh ? "我的作业" : "My work"}</h1>
    {!lookup.data ? <form className={panel} onSubmit={e => { e.preventDefault(); if (code.trim()) lookup.mutate(); }}>
      <label className="text-lg font-semibold" htmlFor="work-code">{zh ? "输入作业码" : "Enter a submission code"}</label>
      <div className="flex flex-wrap gap-3">
        <Input id="work-code" autoComplete="off" className="h-12 min-w-40 flex-1 font-mono text-lg uppercase tracking-widest" maxLength={32}
          value={code} onChange={e => { setCode(e.target.value); if (lookup.isError) lookup.reset(); }} placeholder={zh ? "教师分享的 12 位作业码" : "12-character code"} />
        <Button type="submit" className="h-12 px-7" disabled={!code.trim() || lookup.isPending}>{zh ? "识别作业码" : "Look up"}<ArrowRight size={16}/></Button>
      </div>
      {lookup.isError && <p role="alert" className="text-sm text-danger">{normalizeAPIError(lookup.error).status === 404
        ? (zh ? "没有找到作业，请核对作业码。" : "Check the code and try again.")
        : (zh ? "暂时无法识别作业码，请稍后重试。" : "Could not look up this code. Please try again later.")}</p>}
    </form> : <section className={panel}>
      <Header head={lookup.data} />
      {join.isError && <p role="alert" className="text-sm text-danger">{zh ? "暂时无法加入，请重新核对作业码和实名信息。" : "Check your profile and code, then try again."}</p>}
      <div className="flex flex-wrap justify-end gap-3">
        <Button variant="secondary" onClick={() => { lookup.reset(); join.reset(); }}>{zh ? "不是我的课程，修改作业码" : "Wrong class, change code"}</Button>
        <StudentIdentity onConfirmClass={() => join.mutate()} joining={join.isPending} />
      </div>
    </section>}
    {mine.isError && <div role="alert" className="flex items-center gap-3 text-sm text-danger">
      {zh ? "暂时无法刷新已加入的作业。" : "Could not refresh your work."}
      <Button variant="secondary" disabled={mine.isFetching} onClick={() => void mine.refetch()}>{zh ? "重试" : "Retry"}</Button>
    </div>}
    {!!mine.data?.length && <section className={panel}><h2 className="font-semibold">{zh ? "已加入的作业" : "Your work"}</h2>
      {mine.data.map(a => <Link key={a.id} className="flex items-center justify-between gap-4 border-t pt-4 text-sm hover:text-primary" to={url(a.id)}>{a.name}<ArrowRight size={16}/></Link>)}
    </section>}
  </div>;
}

function Upload({ work, refresh }: { work: Work; refresh: () => Promise<unknown> }) {
  const row = work.rows[0];
  const { locale } = useI18n();
  const zh = locale === "zh-CN";
  const [, set] = useSearchParams();
  const [file, choose] = useState<File>();
  const [applying, setApplying] = useState(false);
  const models = useStageProviders();
  const experts = enabledStageProviders(models.data, "recognition");
  const [model, select] = useState("");
  const suggested = experts.find(x => x.is_shared && x.provider_id === work.task.suggested_model);
  const provider = model || suggested?.provider_id || experts.find(x => x.is_default)?.provider_id || experts[0]?.provider_id || "";
  const retry = canRetryRecognition(row);
  const locked = row.locked && !retry;
  const save = useMutation({
    mutationFn: () => {
      const body = new FormData();
      body.set("revision", String(row.revision));
      body.set("provider_id", provider);
      if (retry) body.set("acknowledge_cost", "true");
      else body.set("file", file!);
      return postJSON(base + work.task.id + (retry ? "/retry-recognition" : "/upload"), body);
    },
    onSuccess: async () => { await refresh(); set({ task: work.task.id, step: "answers" }); },
    onError: () => refresh(),
  });
  const busy = save.isPending || recognizing(row) || locked;
  const retryLabel = zh ? "重新识别原件" : "Recognize original again";
  const confirm = retry
    ? (zh ? "确认重新识别原件？本次使用你的模型和额度，可能再次计费。原提交时间不变。" : "Recognize the same file again using your quota? You may be charged again. The original submission time stays unchanged.")
    : (zh ? "替换作答并重新识别？使用你的模型和额度，可能再次计费。" : "Replace your answers and run recognition using your quota? You may be charged again.");
  return <SubmissionUploadLayout title={retry ? retryLabel : zh ? "上传我的作答" : "Upload my answers"}>
    <SubmissionFilePicker originalOnly={retry} selectedFile={file} selectSubmission={f => { if (!busy && !retry) { save.reset(); choose(f); } }}
      isPending={busy} modelDisabled={busy || models.isLoading}
      enabledExperts={experts} recognitionProviderId={provider} setRecognitionProviderId={id => { save.reset(); select(id); }} setApplyingModel={setApplying}
      contract={retry ? <>
        {zh ? "教师已授权重新识别，截止时间为 " : "Your teacher allows recognition until "}{dateTime(row.review_until!, locale)}
        {zh ? "。只能使用已提交的原件，不能换文件，原提交时间不变。识别使用你的模型和额度，可能再次计费。" : ". Only the original file can be used. The submission time stays unchanged. Recognition uses your own model and quota and may incur another charge."}
      </> : <>{row.locked
        ? (zh ? "作答已锁定，不能再换文件。" : "Your work is locked.")
        : (zh ? "识别使用你的模型和额度。锁定前可重新上传或校对识别文字。重新上传会替换原件并再次计费。以最后一次上传或保存为提交时间，开始批改后不能修改。" : "Recognition uses your own quota. Replacing a file starts a new paid recognition. The last upload or save sets your submission time. Grading locks your work.")}
        {" "}{!row.locked && work.task.soft_due && (zh ? "迟交开始时，已提交的作答将锁定。迟交仅限制整份作业最高分。" : "On-time work locks at the late deadline. Only the total is capped.")}
        {" "}{!row.locked && work.task.hard_due && (zh ? "截止后不能上传或修改。" : "No uploads or edits after closing.")}
      </>} />
    <SubmissionUploadAction disabled={(!retry && !file) || !provider || busy || applying} onClick={() => {
      if ((!retry && !row.uploaded) || window.confirm(confirm)) save.mutate();
    }} message={save.isError ? <p role="alert" className="text-danger">{getAPIErrorCode(save.error) === "source_storage_quota_exceeded"
      ? (zh ? "空间不足，请在账户设置中管理原件，清理后重试。" : "Free up space under Account settings → Manage originals, then retry.")
      : userFacingError(save.error, locale)}</p>
      : !experts.length && !locked ? <Link to="?models=1" className={back}>{zh ? "前往模型设置" : "Set up models"}</Link>
      : <div className="text-muted-foreground">{suggested && !locked ? (zh ? "教师推荐的识别模型" : "Recommended model") + " · " + (suggested.display_name || suggested.model) : !retry && <Deadline head={work.task}/>}</div>}>
      {save.isPending ? (zh ? "正在提交…" : "Submitting…") : retry ? retryLabel : zh ? "上传并识别" : "Upload and recognize"}
    </SubmissionUploadAction>
  </SubmissionUploadLayout>;
}

function recognizing(row: Work["rows"][number]) {
  return row.recognition === "pending" || row.recognition === "running";
}

async function readWork(task: string) {
  try {
    return await getJSON<Work>(base + task);
  } catch (error) {
    // Clear the cached projection on loss of access. Transient errors keep the editor mounted.
    const { status } = normalizeAPIError(error);
    if (status >= 400 && status < 500 && status !== 408 && status !== 429) return null;
    throw error;
  }
}

function PersonalWork({ task }: { task: string }) {
  const [params, set] = useSearchParams();
  const zh = useI18n().locale === "zh-CN";
  const requested = params.get("step");
  const query = useQuery({ queryKey: ["student-work", task], queryFn: () => readWork(task), refetchInterval: q => q.state.data === null ? false : q.state.data?.progress ? 1500 : 3000, retry: false });
  const selfGrading = query.data?.task.allow_student_grading;
  const submit = useMutation({
    mutationFn: (revision: number) => postJSON(base + task + (selfGrading ? "/grade" : "/confirm"), { revision }),
    onSuccess: async () => { await query.refetch(); set({ task, step: "results" }); },
    onError: () => query.refetch(),
  });
  if (!query.data && query.isError) return <Button variant="secondary" onClick={() => void query.refetch()}>{zh ? "暂时无法读取作业，点击重试" : "Could not load this work. Retry"}</Button>;
  if (!query.data) return <Link className={back} to="/student">{query.isLoading ? (zh ? "读取中…" : "Loading…") : (zh ? "作业已不可用，返回我的作业" : "Work unavailable. Go back")}</Link>;
  const work = query.data;
  const row = work.rows[0];
  const isGrading = row.grading === "queued" || row.grading === "running";
  if (requested === "upload" && recognizing(row)) return <Navigate replace to={url(task, "answers")} />;
  if (requested === "answers" && isGrading) return <Navigate replace to={url(task, "results")} />;
  const step = requested === "upload" || (requested === "answers" && row.uploaded)
    ? requested : requested === "results" && (row.grading || row.confirmed) ? "results" : "questions";
  const showRecognition = step === "answers" && row.recognition !== "completed";
  const showGrading = step === "results" && (isGrading || !row.results.length);
  const grading = step === "results";
  const blocked = row.answers.some(a => answerReviewNextBlocked(a));
  const next = step === "questions"
    ? { href: url(task, row.uploaded ? "answers" : "upload"), disabled: row.locked && !row.uploaded,
        label: row.uploaded ? zh ? "查看作答" : "View answers" : zh ? "进入上传作答" : "Upload answers" }
    : grading ? { href: "/student", label: zh ? "我的作业" : "My work" }
    : row.grading ? { href: url(task, "results"), label: zh ? "查看批改结果" : "View results" }
    : row.confirmed ? { href: url(task, "results"), label: zh ? "查看提交状态" : "View submission" }
    : { disabled: blocked || submit.isPending || !row.answers.length,
      label: selfGrading ? (zh ? "确认并开始批改" : "Confirm and grade") : (zh ? "确认提交" : "Confirm submission"), onClick: () => {
        const message = selfGrading
          ? (zh ? "确认作答无误并开始批改？使用教师指定模型与教师额度。开始后无法再修改或换文件。" : "Start grading? Your answers will be locked.")
          : (zh ? "确认提交这份作答？教师可以随时开始批改，批改开始后无法修改或换文件。" : "Confirm submission? Your teacher can start grading at any time. Grading locks your work.");
        if (window.confirm(message)) submit.mutate(row.revision);
      } };
  const notice = <>
      {step === "answers" && !selfGrading && !row.grading && !blocked && <p role="status" className="mt-3 text-sm leading-6 text-muted-foreground">
        {row.confirmed
          ? (zh ? "已确认提交，等待教师统一批改。" : "Submitted. Waiting for your teacher to start grading.")
          : row.needs_confirmation
          ? (zh ? "请核对作答并点击「确认提交」，等待教师统一批改。" : "Check your answers and confirm submission for your teacher to grade.")
          : (zh ? "教师现在可以统一批改，包括尚未确认的作答。" : "Your teacher can now grade work even without confirmation.")}
        {row.can_edit && (zh ? "修改后请重新确认提交。" : "Confirm again after making changes.")}
      </p>}
      {!grading && row.can_edit && row.review_until && <p role="status" className="text-sm text-primary">
        {zh ? "教师已允许你校对至 " : "You may correct recognition until "}{dateTime(row.review_until, zh ? "zh-CN" : "en-US")}
        {zh ? "。只能改识别文字，不能更换文件，原提交时间不变。" : ". The file and original submission time stay unchanged."}
      </p>}
      {grading && row.results.some(item => item.review_status === "pending") && <p className="text-sm text-muted-foreground">
        {zh ? "有题目待教师复核，你可以查看当前反馈。教师调整后，得分和评语会自动更新。" : "Some results are awaiting teacher review. Scores and feedback update automatically."}
      </p>}
      {!grading && (submit.isError || blocked) && <p role="alert" className="text-sm text-danger">{blocked
        ? row.can_edit
          ? (zh ? "请先打开标红的题目，对照原件修正作答并保存。" : "Open each red question, check your original and save your corrections.")
          : (zh ? "作答已锁定。请联系教师授权限时校对，再处理标红的题目。" : "Contact your teacher for time to correct the marked answers.")
        : getAPIErrorCode(submit.error) === "collection_grading_basis_changed"
          ? (zh ? "批改已暂停。模型或评分依据发生变化，请联系教师。你的作答已保留。" : "Grading is paused because the model or grading materials changed. Your answers are saved. Contact your teacher.")
          : (zh ? "操作未完成，请核对最新作答后重试，或联系教师。" : "Check your latest answers and try again, or contact your teacher.")}</p>}
  </>;
  return <CollectionProvider work={work} student step={step} next={next} refresh={query.refetch}
    actions={!grading && !row.locked && <Link className={back} to={url(task, "upload")}>{zh ? "重新上传" : "Replace file"}</Link>}
    summary={<>
      {row.submitted && (zh ? "提交时间 " : "Submitted ") + dateTime(row.submitted, zh ? "zh-CN" : "en-US")}
      {!grading && !row.can_edit && (zh ? " · 作答已锁定" : " · Locked")}
      {row.late && (zh ? " · 迟交，整份作业最高 " + row.cap + " 分" : " · Late, total capped at " + row.cap)}
    </>}
    notice={notice}>
    {query.isError && <p role="status" className="mb-3 text-sm text-warning">{zh ? "暂时无法刷新作业，已保留当前内容，正在自动重试。" : "Could not refresh your work. Keeping the current view and retrying automatically."}</p>}
    {step === "questions" ? params.has("focus") ? <QuestionPreparationDetailPage/> : <QuestionPreparationOverviewPage/>
      : showRecognition ? <RecognitionProgress />
      : showGrading ? <GradingProgress />
      : step === "upload" ? <Upload work={work} refresh={query.refetch}/>
      : <LiveReview />}
  </CollectionProvider>;
}

export function StudentWork() {
  const [params] = useSearchParams();
  const zh = useI18n().locale === "zh-CN";
  const task = params.get("task");
  if (params.has("models")) return <><Link className={back} to="/student"><ArrowLeft size={16}/>{zh ? "我的作业" : "My work"}</Link><ExpertsPage student/></>;
  return task ? <PersonalWork key={task} task={task}/> : <Join/>;
}
