import { CopyCode } from "./CopyCode";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { ArrowRight, FileSpreadsheet, FolderUp, UsersRound } from "lucide-react";
import { useState } from "react";
import { Link, Navigate, useNavigate, useParams } from "react-router-dom";
import { getAPIErrorCode, postJSON } from "@/api/client";
import { useTask } from "@/api/hooks/tasks";
import { useStageProviders } from "@/api/hooks";
export const collectionDraft = (id: string) => ["collection-preview", id] as const;
import { StageProviderSelect } from "@/components/models/StageProviderSelect";
import { NewTaskStepper } from "@/components/new-task/NewTaskStepper";
import { Button } from "@/components/ui/Button";
import { Field } from "@/components/ui/Field";
import { Input } from "@/components/ui/Input";
import { useI18n } from "@/i18n/I18nProvider";
import { enabledStageProviders } from "@/lib/modelPresentation";
import type { Task } from "@/types";

const action = "inline-flex items-center justify-center gap-2 rounded-lg bg-primary px-5 py-3 text-sm font-semibold text-primary-foreground hover:opacity-90";

export function SubmissionCodePage() {
  const { taskId } = useParams();
  const { locale } = useI18n();
  const zh = locale === "zh-CN";
  const root = "/tasks/" + encodeURIComponent(taskId ?? "");
  const { data: task, isFetching, isError, refetch } = useTask(taskId, { refetchOnMount: "always" });
  if (isError) return <Button onClick={() => void refetch()}>{zh ? "重新获取作业码" : "Retry loading code"}</Button>;
  if (!task?.collection) return isFetching
    ? <p role="status">{zh ? "正在读取作业码…" : "Loading code…"}</p>
    : <Navigate replace to={root + "/submissions/upload"}/>;
  const collection = task.collection;
  return <div className="w-full max-w-[1300px]">
    <h1 className="text-[30px] font-bold leading-9 tracking-[-0.02em]">{zh ? "发放作业码" : "Share Code"}</h1>
    <NewTaskStepper currentStep="code" />
    <section className="mx-auto mt-[45px] max-w-[900px] rounded-xl border bg-card px-5 py-10 text-center">
      <h2 className="font-semibold text-muted-foreground">{task.name}</h2>
      <p className="my-5 select-all font-mono text-[clamp(1.375rem,4.6vw,3.5rem)] font-bold tracking-[0.08em] text-primary">{collection.code}</p>
      <CopyCode code={collection.code} />
      <p className="mx-auto mt-6 max-w-xl text-sm leading-6">{zh ? "将作业码发给学生。学生登录学生端，输入作业码并确认课程后，即可查看题目和提交作答。" : "Share this code with students. They sign in, enter the code and confirm the class to view questions and submit work."}</p>
      <div className="my-6 flex flex-wrap justify-center gap-x-6 gap-y-2 border-y py-4 text-sm text-muted-foreground">
        <span>{collection.has_roster ? (zh ? "名单外标注旁听" : "Guests marked separately") : (zh ? "持码加入" : "Join by code")}</span>
        <span>{collection.soft_due ? (zh ? "迟交起始 " : "Late from ") + dateTime(collection.soft_due, locale) + (zh ? " · 最高得分 " : " · Score cap ") + Number((collection.late_factor * 100).toFixed(2)) + "%" : (zh ? "不设迟交上限" : "No late penalty")}</span>
        <span>{collection.hard_due ? (zh ? "停止提交 " : "Closes ") + dateTime(collection.hard_due, locale) : (zh ? "不限提交时间" : "No closing time")}</span>
      </div>
      <Link className={action} to={root + "/submissions"}>{zh ? "查看提交情况" : "View submissions"}<ArrowRight size={16} /></Link>
    </section>
  </div>;
}

export function gradingModeLabel(allow: boolean, zh: boolean) {
  return allow ? (zh ? "允许学生自行批改" : "Allow students to start grading")
    : (zh ? "教师统一批改" : "Only the teacher can start grading");
}

function FeedbackVisibility({ zh }: { zh: boolean }) {
  return <p className="text-xs leading-5 text-muted-foreground">{zh
    ? "无论选择哪种方式，批改完成后，学生都能立即查看自己的评分标准、评分步骤、专家评语、测试用例和引用的资料原件。"
    : "In either mode, once graded, students can immediately view the rubric, scoring steps, expert comments, test cases and cited documents for their own work."}</p>;
}

export function confirmationRule(soft: boolean, hard: boolean, zh: boolean) {
  if (!soft && !hard) return zh ? "未设截止时间，只有学生确认提交后才能批改。" : "Without a deadline, students must confirm their work before you can grade it.";
  return (zh ? "已确认的作答可随时批改。" : "You can grade confirmed submissions at any time. ") + (soft
    ? (zh ? "迟交开始后，未确认的作答也可批改，包括新收到的迟交作答。" : "Once the late period starts, you can also grade unconfirmed work, including new late submissions.")
    : (zh ? "停止提交后，未确认的作答也可批改。" : "Once submissions close, you can also grade unconfirmed work."));
}

function Rules({ soft, hard, factor, prepared, rubric, allow }: {
  soft: number | null; hard: number | null; factor: number; prepared: boolean; rubric: boolean; allow: boolean;
}) {
  const { locale } = useI18n();
  const zh = locale === "zh-CN";
  return <div className="grid gap-2 text-sm text-muted-foreground">
    <p>{soft ? (zh ? "迟交开始 " : "Late from ") + dateTime(soft, locale) + (zh ? " · 总分上限 " : " · Total cap ") + Number((factor*100).toFixed(2)) + "%" : (zh ? "不设迟交上限" : "No late cap")}
      {" · "}{hard ? (zh ? "停止提交 " : "Closes ") + dateTime(hard, locale) : (zh ? "不限提交时间" : "No closing time")}</p>
    <p>{zh ? "学生查看题目时可见" : "Visible on the questions page"} · {[
      zh ? "题目及原件" : "Questions and originals",
      prepared && (zh ? "AI 整理的评分标准" : "Prepared rubric"),
      rubric && (zh ? "教师提交的评分标准原件" : "Original rubric"),
    ].filter(Boolean).join(" · ")}</p>
    <p>{zh ? "批改方式" : "Grading"} · {gradingModeLabel(allow, zh)}</p>
    {!allow && <p>{confirmationRule(!!soft, !!hard, zh)}</p>}
    <FeedbackVisibility zh={zh} />
  </div>;
}

export function CollectionSetup({ task, student }: { task: Task; student: boolean }) {
  const { locale, t } = useI18n();
  const zh = locale === "zh-CN";
  const root = "/tasks/" + task.task_id;
  const collection = task.collection;
  return <div className="w-full max-w-[1300px]">
    <h1 className="text-[30px] font-bold leading-9 tracking-[-0.02em]">{student || collection ? (zh ? "提交设置" : "Submission Settings") : t("submissionUploadTitle")}</h1>
    <NewTaskStepper currentStep={3} collecting={student} />
    <div className="mx-auto mt-[45px] max-w-[900px]">
      {collection ? <section className="grid gap-5 rounded-xl border bg-card p-6">
        <h2 className="text-xl font-semibold">{task.name}</h2>
        <p className="text-sm">{collection.has_roster
          ? (zh ? "已导入名单，名单外学生标注为旁听。" : "Roster imported. Other students are marked as guests.")
          : (zh ? "未导入名单，持码加入的学生均正常显示。" : "No roster. All students with the code are included.")}</p>
        <Rules soft={collection.soft_due} hard={collection.hard_due} factor={collection.late_factor}
          prepared={collection.show_prepared_rubric} rubric={collection.show_rubric} allow={collection.allow_student_grading}/>
        <Link className={action + " justify-self-end"} to={root + "/grading-setup"}>
          {zh ? "查看批改配置" : "View grading settings"}<ArrowRight size={16}/>
        </Link>
      </section> : !student ? <>
        <h2 className="text-center text-xl font-semibold">{zh ? "如何收集学生作答？" : "How will you collect student work?"}</h2>
        <div className="mt-7 grid gap-5 sm:grid-cols-2">
          {([false, true] as const).map(self => {
            const Icon = self ? UsersRound : FolderUp;
            return <Link key={String(self)} to={"?mode=" + (self ? "student" : "teacher")}
              className="group flex min-h-64 flex-col items-center justify-center rounded-xl border bg-card px-6 py-10 text-center transition hover:border-primary hover:shadow-sm focus-visible:ring-2 focus-visible:ring-ring sm:min-h-80">
              <span className="grid size-20 place-items-center rounded-2xl bg-primary/10 text-primary"><Icon size={42} strokeWidth={1.6} /></span>
              <span className="mt-6 flex items-center gap-2 text-xl font-semibold">{self ? (zh ? "学生自行提交" : "Students submit") : (zh ? "教师统一上传" : "Teacher uploads")}<ArrowRight size={18} className="text-primary transition-transform group-hover:translate-x-1" /></span>
              <span className="mt-3 max-w-[280px] text-sm leading-6 text-muted-foreground">{self
                ? (zh ? "学生凭作业码上传并校对作答。你可以统一批改，也可以允许学生自行启动批改。" : "Students upload and check their work using a code. You decide who can start grading.")
                : (zh ? "上传已收齐的作答文件，由你统一校对和批改。" : "Upload collected files, review the recognized answers and grade the batch.")}</span>
            </Link>;
          })}
        </div>
      </> : <PublishForm task={task} />}
    </div>
  </div>;
}

export function dateTime(seconds: number, locale: string) {
  return new Date(seconds * 1000).toLocaleString(locale, { dateStyle: "medium", timeStyle: "short" });
}

function PublishForm({ task }: { task: Task }) {
  const { locale } = useI18n();
  const zh = locale === "zh-CN";
  const client = useQueryClient();
  const cached = client.getQueryData<FormData>(collectionDraft(task.task_id));
  const localTime = (key: string) => {
    if (!cached?.has(key)) return "";
    const date = new Date(Number(cached.get(key)) * 1000);
    return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0,16);
  };
  const [prepared, showPrepared] = useState(cached?.get("show_prepared_rubric") === "true");
  const [rubric, showRubric] = useState(cached?.get("show_rubric") === "true");
  const [allow, setAllow] = useState(cached?.get("allow_student_grading") === "true");
  const navigate = useNavigate();
  const [soft, setSoft] = useState(() => localTime("soft_due"));
  const [hard, setHard] = useState(() => localTime("hard_due"));
  const [factor, setFactor] = useState(String(cached?.get("late_factor") ?? "0.8"));
  const [file, setFile] = useState<File | undefined>(() => cached?.get("roster") as File || undefined);
  const [provider, setProvider] = useState(String(cached?.get("recognition_provider_id") ?? ""));
  const [applying, setApplying] = useState(false);
  const models = useStageProviders();
  const experts = enabledStageProviders(models.data, "recognition");
  const root = "/tasks/" + task.task_id;
  const preview = useMutation({
    mutationFn: () => {
      const data = new FormData();
      data.set("revision", String(task.workflow_revision));
      data.set("recognition_provider_id", provider);
      data.set("show_prepared_rubric", String(prepared));
      data.set("show_rubric", String(rubric));
      data.set("allow_student_grading", String(allow));
      if (soft) {
        data.set("soft_due", String(Date.parse(soft) / 1000));
        data.set("late_factor", factor);
      }
      if (hard) data.set("hard_due", String(Date.parse(hard) / 1000));
      if (file) data.set("roster", file);
      return postJSON<{ emails: string[] }>(root + "/collection/preview", data).then(result => ({ ...result, data }));
    },
  });
  const code = getAPIErrorCode(preview.error);
  const issue = code === "invalid_email_roster" || code === "submission_roster_too_large"
    ? (zh ? "请检查名单大小、邮箱列和每一行的邮箱格式。" : "Check the file size, email column and each address.")
    : code === "invalid_deadlines" ? (zh ? "请填写将来的时间，迟交起始须早于停止提交时间。" : "Choose future times. The late period must start before submissions close.")
    : (zh ? "未能读取名单。请检查题目、评分细则和模型设置，刷新后再试。" : "Check questions, rubrics and model settings. Refresh and try again.");
  if (preview.data) {
    const emails = preview.data.emails;
    return <section className="grid gap-5 rounded-xl border bg-card p-6">
      <h2 className="text-xl font-semibold">{zh ? "核对学生名单" : "Review roster"} · {emails.length}</h2>
      <Rules soft={soft ? Date.parse(soft)/1000 : null} hard={hard ? Date.parse(hard)/1000 : null}
        factor={Number(factor)} prepared={prepared} rubric={rubric} allow={allow} />
      {!emails.length ? <p className="text-sm">{zh ? "未导入名单，持码加入的学生均正常显示。" : "No roster. All students with the code are included."}</p> :
        <div className="max-h-72 overflow-auto rounded-lg border"><table className="w-full text-left text-sm"><thead className="bg-muted"><tr><th className="p-3">#</th><th>{zh ? "学生注册邮箱" : "Student email"}</th></tr></thead>
          <tbody>{emails.map((email, i) => <tr key={email} className="border-t"><td className="p-3">{i+1}</td><td>{email}</td></tr>)}</tbody>
        </table></div>}
      <p className="text-sm text-muted-foreground">{zh ? "下一步选择全班统一使用的批改模型和反馈设置。确认后才会生成作业码。" : "Choose grading and feedback settings for the whole class before creating a code."}</p>
      <div className="flex flex-wrap justify-between gap-2"><Button variant="secondary" onClick={() => preview.reset()}>{zh ? "返回修改" : "Edit"}</Button>
        <Button onClick={() => { client.setQueryData(collectionDraft(task.task_id), preview.data.data); navigate(root + "/grading-setup?for=collection"); }}>
          {zh ? "下一步，配置批改" : "Configure grading"}<ArrowRight size={16}/></Button></div>
    </section>;
  }
  return <form inert={preview.isPending} onSubmit={e => { e.preventDefault(); if (!preview.isPending) preview.mutate(); }} className="grid gap-5">
    <div className="flex items-center justify-between"><h2 className="text-xl font-semibold">{zh ? "学生自行提交" : "Student submissions"}</h2>
      </div>
    <StageProviderSelect allowByok onApplyingChange={setApplying} id="collect-provider" placeholder={zh ? "请选择推荐模型" : "Choose a recommendation"} label={zh ? "推荐作答识别模型" : "Recognition model"}
      hint={zh ? "学生用自己的可用模型识别作答。图片与扫描件需要支持图片输入。" : "Students choose from their own models. Scans need image support."}
      experts={experts} value={provider} onChange={setProvider} locale={locale} />
    <section className="grid gap-5 rounded-xl border bg-card p-6">
      <div><h3 className="font-semibold">{zh ? "提交时间" : "Submission times"}</h3>
        <p className="mt-1 text-xs text-muted-foreground">{zh ? "留空即不限制。当前时区 " : "Leave blank for no limit. Time zone "}{Intl.DateTimeFormat().resolvedOptions().timeZone}</p></div>
      <div className="grid gap-4 sm:grid-cols-2">
        <Field label={zh ? "迟交开始时间" : "Late period starts"}><Input type="datetime-local" step={60} value={soft} onChange={e => setSoft(e.target.value)} /></Field>
        <Field label={zh ? "停止提交时间" : "Submissions close"}><Input type="datetime-local" step={60} value={hard} onChange={e => setHard(e.target.value)} /></Field>
      </div>
      {soft && <Field label={zh ? "迟交总分上限（满分的 0 到 1 倍）" : "Late score cap (0 to 1)"}>
        <div className="flex items-center gap-4"><input className="flex-1 accent-primary" type="range" aria-label={zh ? "迟交总分上限" : "Late score cap"} step="0.01" min="0" max="1" value={factor} onChange={e => setFactor(e.target.value)} />
          <Input className="w-24" type="number" required step="any" min="0" max="1" value={factor} onChange={e => setFactor(e.target.value)} /></div>
      </Field>}
      {soft && <p className="text-sm text-muted-foreground">{zh
        ? "迟交只限制整份作业的总分，逐题得分不变。满分 100 分时，迟交最高可得 " + Number((Number(factor)*100).toFixed(2)) + " 分。"
        : "Only the total is capped. Individual scores stay unchanged."}</p>}
    </section>
    <fieldset className="grid gap-3 rounded-xl border bg-card p-6 text-sm">
      <h3 className="font-semibold">{zh ? "学生查看题目时可见的资料" : "Materials on the questions page"}</h3>
      <p className="text-xs text-muted-foreground">{zh ? "题目及题目原件始终可见，请检查文件中是否包含标答。以下选项只影响题目页。" : "Questions and their originals are always visible. Check for embedded answers. These options apply only to the questions page."}</p>
      <label className="flex items-center gap-2"><input type="checkbox" checked={prepared} onChange={e => showPrepared(e.target.checked)} />{zh ? "公开 AI 整理后的评分标准" : "Show prepared rubric"}</label>
      <label className="flex items-center gap-2"><input type="checkbox" checked={rubric} onChange={e => showRubric(e.target.checked)} />{zh ? "公开教师提交的评分标准文字或文件" : "Show original rubric text or files"}</label>
    </fieldset>
    <fieldset aria-labelledby="grading-mode" className="grid gap-3 rounded-xl border bg-card p-6 text-sm">
      <h3 id="grading-mode" className="font-semibold">{zh ? "批改方式" : "Who can start grading"}</h3>
      {[
        confirmationRule(!!soft, !!hard, zh),
        zh ? "学生校对后可立即启动批改，更快查看评分步骤和反馈，便于学习。但其他同学可能在提交前就得知解题思路。" : "Students can get step-by-step feedback sooner, but solution strategies may reach classmates who have not submitted yet.",
      ].map((hint, index) => {
        const self = index === 1;
        return <div key={index}>
          <label className="inline-flex cursor-pointer items-center gap-2">
            <input type="radio" name="grading-mode" className="accent-primary" checked={allow === self}
              aria-describedby={"grading-hint-" + index} onChange={() => setAllow(self)}/>
            {gradingModeLabel(self, zh)}
          </label>
          <p id={"grading-hint-" + index} className="mt-1 pl-[21px] text-xs leading-5 text-muted-foreground">{hint}</p>
        </div>;
      })}
      <FeedbackVisibility zh={zh} />
    </fieldset>
    <label className="flex cursor-pointer flex-wrap items-center gap-4 rounded-xl border border-dashed bg-card p-6 hover:border-primary focus-within:ring-2">
      <FileSpreadsheet size={26} className="text-primary" />
      <span className="min-w-0 flex-1"><span className="block break-all font-semibold">{file?.name ?? (zh ? "导入学生名单" : "Import roster")}</span>
        <span className="mt-1 block text-xs leading-5 text-muted-foreground">{zh ? "Excel (.xlsx) 或 CSV，首行列名为“邮箱”，每行一个学生注册邮箱。名单仅用于统计，名单外持码提交者标注为“旁听”。" : "Excel (.xlsx) or CSV with an Email column. Anyone with the code can join. Students outside the list are marked as guests."}</span></span>
      <input type="file" className="sr-only" accept=".xlsx,.csv" onChange={e => setFile(e.target.files?.[0])} />
      <span className="text-sm font-medium text-primary">{zh ? "选择文件" : "Choose file"}</span>
    </label>
    {file && <Button variant="ghost" className="justify-self-end" onClick={() => setFile(undefined)}>{zh ? "移除名单" : "Remove roster"}</Button>}
    <p className="text-sm leading-6 text-muted-foreground">{zh ? "生成作业码后将锁定题目与评分细则。学生识别作答使用自己的模型和额度。批改使用你指定的模型，计入你的额度。" : "Creating a code locks questions and rubrics. Students pay for recognition. Grading uses your selected models and quota."}</p>
    {preview.isError && <p role="alert" className="text-sm text-danger">{issue}</p>}
    <div className="flex items-center justify-between"><Link className="text-sm text-muted-foreground" to={root + "/submissions/upload"}>{zh ? "返回选择" : "Back"}</Link>
      <Button type="submit" className="h-11 px-6" disabled={!provider || applying || preview.isPending}>{zh ? "核对名单与设置" : "Review roster"}<ArrowRight size={16} /></Button></div>
  </form>;
}
