import { useMutation, useQuery } from "@tanstack/react-query";
import { ArrowLeft, ArrowRight, CheckCircle2, FileUp, GraduationCap, LoaderCircle } from "lucide-react";
import { useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { getAPIErrorCode, getJSON, postJSON } from "@/api/client";
import { useStageProviders } from "@/api/hooks";
import { StageProviderSelect } from "@/components/models/StageProviderSelect";
import { CollectionReview, Files, base, status, type Head, type Work } from "@/components/tasks/CollectionReview";
import { dateTime } from "@/components/tasks/CollectionSetup";
import { Button } from "@/components/ui/Button";
import { Input } from "@/components/ui/Input";
import { useI18n } from "@/i18n/I18nProvider";
import { enabledStageProviders } from "@/lib/modelPresentation";
import { answerReviewNextBlocked } from "@/lib/reviewConfirmation";
import { SUBMISSION_SUFFIXES } from "./tasks/AddSubmissionsPage";
import { QuestionPackageCard } from "./tasks/QuestionPreparationDetailPage";
import { ExpertsPage } from "./ExpertsPage";

const primary = "inline-flex min-h-10 items-center justify-center gap-2 rounded-lg bg-primary px-5 py-2 text-sm font-semibold text-primary-foreground hover:opacity-90";
const panel = "grid gap-5 rounded-xl border bg-card p-6 sm:p-8";
const back = "inline-flex items-center gap-2 text-sm font-semibold text-primary";
const url = (id: string, step = "questions") => "?task=" + encodeURIComponent(id) + "&step=" + step;

function Header({ head }: { head: Head }) {
  const { locale } = useI18n();
  const zh = locale === "zh-CN";
  return <div className="grid gap-2">
    <div className="flex flex-wrap items-center gap-2 text-sm font-medium text-muted-foreground">
      {[head.semester, head.course_name, ...head.tags, head.teacher].filter(Boolean).join(" · ")}
    </div>
    <h1 className="text-2xl font-bold tracking-tight">{head.name}</h1>
    <div className="flex flex-wrap gap-x-6 gap-y-1 text-sm text-muted-foreground">
      {head.soft_due && <span>{zh ? "迟交起始 " : "Late from "}{dateTime(head.soft_due, locale)} · {zh ? "最高得分 " : "Maximum "}{Number((head.late_factor*100).toFixed(2))}%</span>}
      <span>{head.hard_due ? (zh ? "停止提交 " : "Closes ") + dateTime(head.hard_due, locale) : (zh ? "无硬性截止时间" : "No closing time")}</span>
    </div>
  </div>;
}

function Join({ identified }: { identified: boolean }) {
  const zh = useI18n().locale === "zh-CN";
  const [, setParams] = useSearchParams();
  const [code, setCode] = useState("");
  const mine = useQuery({ queryKey: ["student-work"], queryFn: () => getJSON<{id:string;name:string}[]>(base+"mine") });
  const lookup = useMutation({ mutationFn: () => postJSON<Head>(base + "lookup", { code: code.trim() }) });
  const join = useMutation({ mutationFn: () => postJSON<Head>(base + "join", { code: lookup.data?.code }),
    onSuccess: head => setParams(url(head.id)) });
  return <div className="mx-auto grid max-w-3xl gap-6 pt-4 sm:pt-12">
    <h1 className="flex items-center gap-2 text-2xl font-bold"><GraduationCap className="text-primary" />{zh ? "我的作业" : "My work"}</h1>
    {!lookup.data ? <form className={panel} onSubmit={e => { e.preventDefault(); if (code.trim()) lookup.mutate(); }}>
      <label className="text-lg font-semibold" htmlFor="work-code">{zh ? "输入作业码" : "Enter a submission code"}</label>
      <div className="flex flex-wrap gap-3">
        <Input id="work-code" autoComplete="off" className="h-12 min-w-40 flex-1 font-mono text-lg uppercase tracking-widest" maxLength={32}
          value={code} onChange={e => setCode(e.target.value)} placeholder={zh ? "教师分享的 12 位作业码" : "12-character code"} />
        <Button type="submit" className="h-12 px-7" disabled={!code.trim() || lookup.isPending}>{zh ? "识别作业码" : "Look up"}<ArrowRight size={16}/></Button>
      </div>
      {lookup.isError && <p role="alert" className="text-sm text-danger">{zh ? "没有找到作业，请核对作业码。" : "Check the code and try again."}</p>}
    </form> : <section className={panel}>
      <Header head={lookup.data} />
      {!identified && <p className="text-sm text-amber-700">{zh ? "请先在右上角填写实名信息，保存后再确认课程。" : "Add your name and student ID in the top right before joining."}</p>}
      {join.isError && <p role="alert" className="text-sm text-danger">{zh ? "暂时无法加入，请重新核对作业码和实名信息。" : "Check your profile and code, then try again."}</p>}
      <div className="flex flex-wrap justify-end gap-3">
        <Button variant="secondary" onClick={() => { lookup.reset(); join.reset(); }}>{zh ? "不是我的课程，修改作业码" : "Wrong class, change code"}</Button>
        <Button disabled={!identified || join.isPending} onClick={() => join.mutate()}>{zh ? "确认课程" : "Confirm class"}</Button>
      </div>
    </section>}
    {!!mine.data?.length && <section className={panel}><h2 className="font-semibold">{zh ? "已加入的作业" : "Your work"}</h2>
      {mine.data.map(a => <Link key={a.id} className="flex items-center justify-between gap-4 border-t pt-4 text-sm hover:text-primary" to={url(a.id)}>{a.name}<ArrowRight size={16}/></Link>)}
    </section>}
  </div>;
}

function Questions({ work }: { work: Work }) {
  const { locale } = useI18n();
  const zh = locale === "zh-CN";
  const [params, set] = useSearchParams();
  const i = work.questions.findIndex(q => params.get("q") === q.q_id);
  const root = url(work.task.id);
  const detail = (q: string) => root + "&q=" + encodeURIComponent(q);
  const noop = async () => {};
  return <div className="grid min-w-0 gap-4">
    <Files task={work.task.id} student/>
    {i < 0 ? <div className="overflow-auto rounded-xl border bg-card">
      <table className="w-full text-left text-sm max-sm:[&_td]:px-2 max-sm:[&_th]:px-2">
        <thead className="bg-muted/60 text-xs text-muted-foreground"><tr>
          {[zh ? "题号" : "No.", zh ? "题目" : "Question", zh ? "满分" : "Points", ""].map(x => <th key={x} className="whitespace-nowrap px-5 py-4">{x}</th>)}
        </tr></thead>
        <tbody>{work.questions.map(q => <tr key={q.q_id} className="border-t hover:bg-muted/30">
          <td className="px-5 py-5 font-semibold">{q.number}</td>
          <td className="max-w-[42vw] truncate px-5"><Link to={detail(q.q_id)}>{q.stem}</Link></td>
          <td className="px-5">{q.max_score}</td><td className="px-5 text-right"><Link className={back + " whitespace-nowrap"} to={detail(q.q_id)}>{zh ? "查看详情" : "Open"}<ArrowRight size={16}/></Link></td>
        </tr>)}</tbody>
      </table>
    </div> : <>
      <Link className={back} to={root}><ArrowLeft size={16}/>{zh ? "返回题目总览" : "All questions"}</Link>
      <QuestionPackageCard key={i} publicView problem={work.questions[i]} index={i} total={work.questions.length} previous={work.questions[i-1]} next={work.questions[i+1]}
        readOnly saving={false} confirming={false} fieldSave={() => undefined} locale={locale} onDirtyChange={noop}
        onSaveScoring={noop} onSaveTests={noop} onSaveText={noop} onNavigate={q => set(detail(q))} />
    </>}
    {work.rows[0].locked && !work.rows[0].uploaded
      ? <p className="text-sm text-muted-foreground">{zh ? "已过截止时间，无法上传作答。" : "Submissions have closed."}</p>
      : <Link className={primary + " justify-self-end"} to={url(work.task.id, work.rows[0].uploaded ? "answers" : "upload")}>
      {work.rows[0].uploaded ? (zh ? "查看作答" : "View work") : (zh ? "上传作答" : "Upload work")}<ArrowRight size={16}/>
    </Link>}
  </div>;
}

function Upload({ work, refresh }: { work: Work; refresh: () => Promise<unknown> }) {
  const row = work.rows[0];
  const { locale } = useI18n();
  const zh = locale === "zh-CN";
  const [, set] = useSearchParams();
  const [file, choose] = useState<File>();
  const models = useStageProviders();
  const experts = enabledStageProviders(models.data, "llm");
  const [model, select] = useState("");
  const suggested = experts.find(x => x.is_shared && x.provider_id === work.task.suggested_model);
  const provider = model || suggested?.provider_id || experts.find(x => x.is_default)?.provider_id || experts[0]?.provider_id || "";
  const save = useMutation({
    mutationFn: () => {
      const body = new FormData();
      body.set("revision", String(row.revision)); body.set("file", file!); body.set("provider_id", provider);
      return postJSON(base + work.task.id + "/upload", body);
    },
    onSuccess: async () => { await refresh(); set(url(work.task.id, "answers")); },
  });
  const pending = !!row.recognition && !["completed","failed","cancelled"].includes(row.recognition);
  return <div className="mx-auto grid w-full max-w-4xl gap-4">
    <div className={panel}>
      <h2 className="text-lg font-semibold">{zh ? "上传我的作答" : "Upload your work"}</h2>
      <p className="text-sm leading-6 text-muted-foreground">{zh ? "上传后立即识别，使用你的模型和额度。锁定前可重新上传或修改识别文字。重新上传会替换当前作答，重新识别会再次计费。开始批改后不能再改。最后一次上传或保存的时间就是提交时间。" : "Recognition uses your own quota. Before locking, you can edit or replace the file. A replacement starts a new paid recognition. Grading locks your answers."}</p>
      {!row.locked && <p className="text-sm text-muted-foreground">{work.task.soft_due && (zh ? "按时提交的作答在迟交开始时锁定。迟交只限制整份作业的最高分。" : "On-time work locks when late submission starts. Late work has a total score cap. ")}
        {work.task.hard_due && (zh ? "停止提交后无法上传或修改。" : "You cannot upload or edit after closing.")}</p>}
      {row.locked ? <p>{zh ? "作答已锁定，不能再换文件。" : "Uploads are locked."}</p> :
        <label className="grid min-h-56 cursor-pointer place-content-center justify-items-center gap-4 rounded-[10px] border-2 border-dashed bg-muted/30 p-6 text-center hover:border-primary focus-within:ring-2"
          onDragOver={e => e.preventDefault()} onDrop={e => { e.preventDefault(); choose(e.dataTransfer.files[0]); }}>
          <span className="grid size-14 place-items-center rounded-full bg-primary/10 text-primary"><FileUp /></span>
          <span className="break-all font-semibold">{file?.name || (zh ? "拖放文件到这里，或点击选择文件" : "Drop a file here or click to select")}</span>
          <span className="text-sm text-muted-foreground">{zh ? "多页作答可合并成一个 PDF 或压缩包" : "Combine pages into one PDF or archive"}</span>
          <input className="sr-only" type="file" accept={SUBMISSION_SUFFIXES.join(",")} disabled={save.isPending || pending} onChange={e => choose(e.target.files?.[0])}/>
        </label>}
    </div>
    {suggested && !row.locked && <p className="text-sm text-muted-foreground">
      {zh ? "教师推荐的识别模型" : "Recommended by your teacher"} · {suggested.display_name || suggested.model}
      {zh ? "。你可以改选其他可用模型。" : ". You can use any of your own models."}
    </p>}
    {!row.locked && <StageProviderSelect id="recognition" experts={experts} label={zh ? "作答识别模型" : "Recognition model"} locale={locale} value={provider} onChange={select}
      hint={zh ? "请选用自己的模型。扫描件和照片需要支持图片输入。" : "Scans and photos require image support."} />}
    {!experts.length && !row.locked && <Link to="?models=1" className={back}>{zh ? "前往模型设置" : "Set up models"}</Link>}
    {save.isError && <p role="alert" className="text-sm text-danger">{getAPIErrorCode(save.error) === "source_storage_quota_exceeded"
      ? (zh ? "空间不足，请在右上角管理原件并清理后重试。" : "Free up space in Manage originals and retry.")
      : (zh ? "上传未完成，请刷新核对截止时间、文件和模型。" : "Upload failed. Check the deadline, file and model.")}</p>}
    <Button className="justify-self-end" disabled={!file || !provider || pending || row.locked || save.isPending} onClick={() => {
      if (!row.uploaded || window.confirm(zh ? "替换作答并重新识别？将消耗你的模型额度。" : "Replace your work and use your quota again?")) save.mutate();
    }}>{zh ? "上传并识别" : "Upload and recognize"}<ArrowRight size={16}/></Button>
  </div>;
}

function PersonalWork({ task }: { task: string }) {
  const [params, set] = useSearchParams();
  const zh = useI18n().locale === "zh-CN";
  const step = params.get("step") || "questions";
  const query = useQuery({ queryKey: ["student-work", task], queryFn: () => getJSON<Work>(base + task), refetchInterval: 3000, retry: false });
  const grade = useMutation({
    mutationFn: (revision: number) => postJSON(base + task + "/grade", { revision }),
    onSuccess: async () => { await query.refetch(); set(url(task, "results")); },
  });
  if (!query.data || query.isError) return <Link className={back} to="/student">{query.isLoading ? (zh ? "读取中…" : "Loading…") : (zh ? "作业已不可用，返回我的作业" : "Work unavailable. Go back")}</Link>;
  const work = query.data;
  const row = work.rows[0];
  const grading = step === "results";
  const blocked = row.answers.some(a => answerReviewNextBlocked(a));
  const links = [
    ["questions", zh ? "题目总览" : "Questions"],
    ...(!row.locked ? [["upload", zh ? "上传作答" : "Upload"]] : []),
    ...(row.uploaded ? [["answers", zh ? "作答复核" : "Review"]] : []),
    ...(row.grading ? [["results", zh ? "批改结果" : "Results"]] : []),
  ];
  return <div className="grid min-w-0 gap-5">
    <Link className={back} to="/student"><ArrowLeft size={16}/>{zh ? "我的作业" : "My work"}</Link>
    <Header head={work.task} />
    <nav className="flex flex-wrap gap-x-6 border-b">{links.map(([key,title]) => <Link key={key} to={url(task, key)} className={"border-b-2 py-3 text-sm font-semibold " + (key===step ? "border-primary text-primary" : "border-transparent text-muted-foreground")}>{title}</Link>)}</nav>
    {step === "questions" ? <Questions work={work}/> : step === "upload" ? <Upload work={work} refresh={query.refetch}/> : <>
      {!params.has("row") && <div className="flex flex-wrap items-center gap-3 text-sm">
        <strong>{status(row, grading, zh)}</strong>
        {(grading ? row.grading === "running" || row.grading === "queued" : row.recognition === "running" || row.recognition === "pending") && <LoaderCircle className="animate-spin" size={16}/>}
        {!grading && !row.can_edit && <span>{zh ? "作答已锁定" : "Locked"}</span>}
        {!grading && !row.locked && <Link className={back} to={url(task, "upload")}>{zh ? "重新上传" : "Replace file"}</Link>}
        {!grading && !row.grading && !!row.answers.length && <Button className="ml-auto" disabled={blocked || grade.isPending} onClick={() => {
          if (window.confirm(zh ? "确认作答无误并开始批改？使用教师指定模型与教师额度。开始后无法再修改或换文件。" : "Start grading? Your answers will be locked.")) grade.mutate(row.revision);
        }}><CheckCircle2 size={16}/>{zh ? "确认并开始批改" : "Confirm and grade"}</Button>}
      </div>}
      {!grading && row.can_edit && row.review_until && <p role="status" className="text-sm text-primary">
        {zh ? "教师已允许你校对至 " : "You may correct recognition until "}{dateTime(row.review_until, zh ? "zh-CN" : "en-US")}
        {zh ? "。只能改识别文字，不能更换文件，原提交时间不变。" : ". The file and original submission time stay unchanged."}
      </p>}
      {row.submitted && !params.has("row") && <p className="text-sm text-muted-foreground">
        {zh ? "提交时间 " : "Submitted "}{dateTime(row.submitted, zh ? "zh-CN" : "en-US")}
        {row.late && (zh ? " · 迟交，整份作业最高 " + row.cap + " 分" : " · Late, total capped at " + row.cap)}
      </p>}
      {grading && row.results.some(item => item.review_status === "pending") && <p className="text-sm text-muted-foreground">
        {zh ? "有题目待教师复核，你可以查看当前反馈。教师调整后，得分和评语会自动更新。" : "Some results are awaiting teacher review. Scores and feedback update automatically."}
      </p>}
      {!grading && (grade.isError || blocked) && <p role="alert" className="text-sm text-danger">{blocked
        ? row.can_edit
          ? (zh ? "请先打开标红的题目，对照原件修正作答并保存。" : "Open each red question, check your original and save your corrections.")
          : (zh ? "作答已锁定。请联系教师授权限时校对，再处理标红的题目。" : "Contact your teacher for time to correct the marked answers.")
        : (zh ? "暂时无法开始批改，请刷新核对作答或联系教师。" : "Unable to grade. Refresh or contact your teacher.")}</p>}
      <CollectionReview work={work} student grading={grading} refresh={query.refetch}/>
    </>}
  </div>;
}

export function StudentWork({ identified }: { identified: boolean }) {
  const [params] = useSearchParams();
  const zh = useI18n().locale === "zh-CN";
  const task = params.get("task");
  if (params.has("models")) return <><Link className={back} to="/student"><ArrowLeft size={16}/>{zh ? "我的作业" : "My work"}</Link><ExpertsPage student/></>;
  return task ? <PersonalWork key={task} task={task}/> : <Join identified={identified}/>;
}
