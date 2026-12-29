import { studentUrl, useCollection } from "@/components/tasks/CollectionContext";
import { enabledStageProviders } from "@/lib/modelPresentation";
import { taskWorkspacePath } from "@/lib/frontierSession";
import { AlertTriangle, CheckCircle2, LoaderCircle } from "lucide-react";
import { useMemo, useState, type ReactNode } from "react";
import { continueTaskRun } from "@/api/tasks";
import { Link, Navigate, useNavigate, useParams } from "react-router-dom";
import { useStartGrading, useTask } from "@/api/hooks/tasks";
import { useStageProviders } from "@/api/hooks/experts";
import { StageProviderSelect } from "@/components/models/StageProviderSelect";
import { SmarTAIMascot } from "@/components/brand/SmarTAIMascot";
import { NewTaskStepper } from "@/components/new-task/NewTaskStepper";
import { TaskExecutionControls } from "@/components/tasks/TaskExecutionControls";
import { TaskPausedState } from "@/components/tasks/TaskPausedState";
import { GradingActivity, ModelProgressRows } from "@/components/tasks/GradingActivity";
import { GradingFailureDiagnostics } from "@/components/tasks/GradingFailureDiagnostics";
import { RecoverableActionState } from "@/components/ui/RecoverableActionState";
import { useTaskProgress } from "@/hooks/useTaskProgress";
import { useGradingIntent } from "@/hooks/useGradingIntent";
import { useI18n } from "@/i18n/I18nProvider";
import type { Locale } from "@/i18n/messages";
import { cn } from "@/lib/cn";
import { gradingProgressText as copy } from "@/lib/gradingProgressCopy";
import { backgroundErrorTitle, classifyRecoverableError } from "@/lib/taskActionGuards";
import {
  getTaskDestination,
  isTaskAwaitingGrading,
  getTaskGradingSetupHref,
  hasTaskCompletedGrading,
  hasTaskReachedStep,
} from "@/lib/taskFlow";
import type { JobProgress, TaskStatus } from "@/types";

/** C03: factual, resumable grading progress without exposing student identifiers. */
export function GradingProgressPage() {
  const { taskId } = useParams();
  const navigate = useNavigate();
  const { locale } = useI18n();
  const taskQuery = useTask(taskId);
  const progressQuery = useTaskProgress(taskId);
  const [applyingModel, setApplyingModel] = useState(false);
  const [providerChoice, setProviderChoice] = useState<{ taskId: string | undefined; id: string } | null>(null);
  const intent = useGradingIntent();
  const [manualBusy, setManualBusy] = useState(false);
  const [manualError, setManualError] = useState(false);
  const task = taskQuery.data;
  const state = progressQuery.data;
  // Job IDs must come from the same snapshot. A fresh grading failure may
  // arrive before the detail query refreshes its previous failed-job pointer.
  const workflow = state?.grading_job_id !== undefined || state?.last_failed_job_id !== undefined ? state : task ?? state;
  const retryGrading = useStartGrading([taskId, workflow?.grading_job_id]);
  const status = (state?.status ?? task?.status) as TaskStatus | undefined;
  const progress = progressQuery.progress;
  const hasReadableState = Boolean(status || task || state);
  const readFailed = !hasReadableState && (taskQuery.isError || progressQuery.isError);
  const expertsQuery = useStageProviders(!taskId || readFailed || status === "error" || status === "grading_paused");
  const retryProviderId = providerChoice?.taskId === taskId ? providerChoice?.id : undefined;
  const retryExperts = enabledStageProviders(expertsQuery.data, "llm");
  const retryProviderUnavailable = applyingModel || Boolean(retryProviderId && !retryExperts.some((expert) => expert.provider_id === retryProviderId));
  const completedView = hasTaskCompletedGrading(status);

  const queue = useMemo(
    () => {
      const derived = deriveQueue(progress, state?.problem_count ?? task?.problem_count ?? 0, state?.student_count ?? task?.student_count ?? 0);
      return completedView
        ? { ...derived, completed: derived.total, running: 0, queued: 0 }
        : derived;
    },
    [completedView, progress, state?.problem_count, state?.student_count, task?.problem_count, task?.student_count],
  );
  const eta = useMemo(() => progressQuery.isError ? copy(locale, "estimating") : estimateRemaining(progress, queue.total, queue.completed, locale, state?.eta_seconds), [locale, progress, progressQuery.isError, state?.eta_seconds, queue.completed, queue.total]);
  const latestError = progress?.error_detail
    ?? [...(progress?.messages ?? [])].reverse().find((event) => event.level === "error")?.message
    ?? state?.error
    ?? task?.error
    ?? null;

  if (taskId && isTaskAwaitingGrading(status)) {
    return <Navigate replace to={`/tasks/${taskId}/grading/preflight`} />;
  }
  if (taskId && completedView) {
    return <Navigate replace to={`/tasks/${taskId}/review`} />;
  }
  if (taskId && workflow && status && !hasTaskReachedStep(workflow, 5)) {
    return <Navigate replace to={getTaskDestination(workflow)} />;
  }
  if (taskId && status === "error" && workflow?.last_failed_job_id && workflow.last_failed_job_id !== workflow.grading_job_id) {
    return <Navigate replace to={getTaskDestination(workflow)} />;
  }

  const refresh = () => {
    retryGrading.reset();
    void Promise.all([taskQuery.refetch(), progressQuery.refetch()]);
  };

  async function handleRetry() {
    const revision = state?.workflow_revision ?? task?.workflow_revision;
    if (!taskId || revision === undefined || retryProviderUnavailable || manualBusy) return;
    try {
      const response = await intent.execute(revision, (request) => retryGrading.mutateAsync({
        taskId, ...request, retryScope: "failed_only", ...(retryProviderId ? { retryProviderId } : {}),
      }), JSON.stringify([taskId, workflow?.grading_job_id, retryProviderId]));
      if (!response) return;
      if (response.status === "already_done" || (response.status === "already_finished" && ["completed", "partial_failed"].includes(response.run_status ?? ""))) {
        navigate(`/tasks/${taskId}/review`, { replace: true });
        return;
      }
      await Promise.all([taskQuery.refetch(), progressQuery.refetch()]);
    } catch {
      // Error is rendered in the recovery strip without losing task context.
    }
  }

  async function handleManual() {
    if (!taskId || !workflow?.grading_job_id || manualBusy) return;
    setManualBusy(true);
    setManualError(false);
    try {
      await continueTaskRun(taskId, workflow.grading_job_id, state?.workflow_revision ?? workflow.workflow_revision, true);
      await taskQuery.refetch();
      navigate(`/tasks/${taskId}/review`);
    } catch {
      setManualError(true);
      await Promise.all([taskQuery.refetch(), progressQuery.refetch()]);
    } finally { setManualBusy(false); }
  }

  const isFinalizing = status === "grading" && progress?.phase === "done";
  const waitingLabel = state?.active_operation_status === "pending" ? (locale === "zh-CN" ? "排队中" : "Queued") : null;
  const percent = completedView ? 100 : state?.active_operation_status === "pending" ? null : progress ? progressQuery.percent : null;
  const recoveryInfo = status === "error" || (status === "grading_paused" && retryGrading.error)
    ? classifyRecoverableError(retryGrading.error ?? latestError, {
      locale,
      phase: progress?.current_step ?? progress?.phase ?? "grading",
      jobId: workflow?.last_failed_job_id ?? workflow?.grading_job_id,
      taskId,
      returnTo: `/tasks/${taskId}/grading/progress`,
    })
    : null;

  const retryModelSelect = (
    <StageProviderSelect allowByok onApplyingChange={setApplyingModel}
      id="grading-retry-provider"
      label={locale === "zh-CN" ? "重试批改模型" : "Grading retry model"}
      hint={locale === "zh-CN"
        ? "可选一个模型重试缺少有效分数的题次，保留已有分数和教师修改。"
        : "Choose one model to retry responses without a valid score and keep saved scores and teacher edits."}
      experts={retryExperts}
      value={retryProviderId ?? ""}
      placeholder={locale === "zh-CN" ? "使用已保存的批改模型" : "Use saved grading models"}
      allowEmpty
      disabled={retryGrading.isPending || manualBusy || expertsQuery.isLoading}
      locale={locale}
      onChange={(id) => setProviderChoice({ taskId, id })}
      className="mb-4"
    />
  );

  return (
    <GradingFrame title={status === "error" ? copy(locale, "failedTitle") : status === "grading_paused" ? (locale === "zh-CN" ? "批改进度" : "Grading progress") : copy(locale, "title")}>
      <TaskExecutionControls taskId={taskId} state={state} progress={progress}
        onChanged={() => Promise.all([taskQuery.refetch(), progressQuery.refetch()])} />

      {!taskId ? (
        <>
          {retryModelSelect}
          <PageState title={copy(locale, "missingTask")} action={copy(locale, "viewHistory")} href="/history" />
        </>
      ) : readFailed ? (
        <>
          {retryModelSelect}
          <RecoverableActionState info={classifyRecoverableError(progressQuery.error ?? taskQuery.error, { locale, taskId, returnTo: `/tasks/${taskId}/grading/progress` })} locale={locale} workflowRecovery={{ retry: { label: locale === "zh-CN" ? "刷新状态" : "Refresh status", onClick: refresh }, configurationHref: getTaskGradingSetupHref(taskId, `/tasks/${taskId}/grading/progress`) }} />
        </>
      ) : !status ? (
        <PageState title={copy(locale, "reading")} busy />
      ) : (
        <div>
              {manualError ? <p role="alert">{locale === "zh-CN" ? "暂时无法进入复核，请刷新状态后重试。" : "Could not open review. Refresh and try again."}</p> : null}
          {status === "grading_paused" || recoveryInfo ? retryModelSelect : null}
          {(status === "error" || status === "grading_paused") && <GradingFailureDiagnostics progress={progress} task={task} locale={locale} />}
          {status === "grading_paused" && !retryGrading.error ? (
            <TaskPausedState status="grading_paused" onContinue={() => void handleRetry()} onManual={() => void handleManual()} busy={retryGrading.isPending || manualBusy} manualBusy={manualBusy} disabled={retryProviderUnavailable}>
              <p className="text-sm text-muted-foreground">{locale === "zh-CN" ? "已保存 AI 评分" : "Saved AI grades"} {progress?.saved_units ?? queue.completed} / {queue.total} {copy(locale, "unitSuffix")} · {locale === "zh-CN" ? "已汇总" : "Aggregated"} {queue.completed} / {queue.total}</p>
              <GradingStageCounts progress={progress} total={queue.total} locale={locale} />
              <ModelProgressRows models={progress?.model_progress ?? []} locale={locale} stopped />
            </TaskPausedState>
          ) : recoveryInfo ? (
            <RecoverableActionState
              info={recoveryInfo}
              locale={locale}
              usageContext={retryProviderId ? { providerIds: [retryProviderId], providers: retryExperts } : { gradingTaskId: taskId }}
              className="min-h-[300px]"
              workflowRecovery={{ retry: { onClick: () => void handleRetry(), busy: retryGrading.isPending, disabled: manualBusy || retryProviderUnavailable }, configurationHref: getTaskGradingSetupHref(taskId, `/tasks/${taskId}/grading/progress`) }}
              additionalActions={[{ label: copy(locale, "refresh"), onClick: refresh, busy: retryGrading.isPending, disabled: manualBusy }, { label: manualBusy ? (locale === "zh-CN" ? "正在打开…" : "Opening…") : (locale === "zh-CN" ? "人工继续处理" : "Continue manually"), onClick: () => void handleManual(), busy: manualBusy, disabled: retryGrading.isPending }]}
            />
          ) : (
            <>
              <GradingProgress taskId={taskId} progress={progress} queue={queue} completedView={completedView}
                isFinalizing={isFinalizing} waitingLabel={waitingLabel} percent={percent} eta={eta} />
              {latestError ? <section className="mt-4 flex min-h-[74px] items-center rounded-[10px] border bg-transparent px-5 py-4 text-[13px] leading-5 text-muted-foreground sm:px-[30px] sm:text-[14px]">
                  <span className="flex items-start gap-2 text-danger">
                    <AlertTriangle aria-hidden="true" className="mt-0.5 h-4 w-4 shrink-0" />
                    {backgroundErrorTitle(latestError, locale)}
                  </span>
              </section> : null}
            </>
          )}
          {status === "error" && progress?.job_id && <>
            <ModelProgressRows models={progress.model_progress ?? []} locale={locale} stopped />
            <GradingActivity key={progress.job_id} taskId={taskId} progress={progress} locale={locale} stopped />
          </>}
        </div>
      )}
    </GradingFrame>
  );
}

function GradingFrame({ title, children, student }: { title: string; children: ReactNode; student?: boolean }) {
  return (
    <div className="w-full max-w-[1300px]">
      <h1 className="min-h-9 text-[30px] font-bold leading-9 tracking-[-0.02em] text-foreground">
        {title}
      </h1>
      <NewTaskStepper currentStep={student ? 6 : 5} />
      <div className="mx-auto mt-[25px] w-full max-w-[940px]">
        {children}
      </div>
    </div>
  );
}

export function StudentGradingProgress() {
  const { work, taskId } = useCollection()!;
  const { locale } = useI18n();
  const zh = locale === "zh-CN";
  const row = work.rows[0];
  if (row.confirmed && !row.grading) return <GradingFrame student title={zh ? "等待教师统一批改" : "Waiting for your teacher to start grading"}>
    <PageState title={zh ? "作答已确认提交" : "Submission confirmed"}
      description={(row.can_edit
        ? (zh ? "在批改开始或作答锁定前，你可以返回修改。修改后请重新确认提交。" : "You can still edit until grading begins or your work locks. Confirm again after making changes.")
        : (zh ? "作答已锁定，不能再修改或换文件。" : "Your answers are locked.")) +
        (zh ? "批改完成后，这里会自动显示结果。你也可以稍后从「我的作业」查看。" : "Results will appear here automatically. You can also return later from My work.")}
      action={zh ? "我的作业" : "My work"} href="/student"
      secondaryAction={row.can_edit ? (zh ? "返回修改" : "Edit answers") : (zh ? "查看已提交作答" : "View submitted answers")}
      secondaryHref={studentUrl(taskId, "answers")} />
  </GradingFrame>;
  const progress = work.progress ?? null;
  const queue = deriveQueue(progress, work.questions.length, 1);
  const queued = work.rows[0].grading === "queued";
  const failed = !["queued", "running"].includes(work.rows[0].grading ?? "");
  return <GradingFrame student title={copy(locale, failed ? "failedTitle" : "title")}>
    {failed ? <PageState title={zh ? "暂时没有批改结果" : "Grades are not available"}
      description={zh ? "作答已保存，请联系教师处理。无需重新上传。" : "Your work is saved. Contact your teacher. You do not need to upload again."}
      action={zh ? "查看已提交作答" : "View submitted answers"} href={studentUrl(taskId, "answers")} />
      : <GradingProgress taskId={taskId} student progress={progress} queue={queue}
          waitingLabel={queued ? (zh ? "排队中" : "Queued") : null}
          percent={queued ? null : work.progress?.progress_percent ?? null}
          eta={estimateRemaining(progress, queue.total, queue.completed, locale, work.progress?.eta_seconds)} />}
  </GradingFrame>;
}

function GradingProgress({ taskId, progress, queue, completedView, isFinalizing, waitingLabel, percent, eta, student }: {
  taskId: string; progress: JobProgress | null; queue: QueueSummary; completedView?: boolean;
  isFinalizing?: boolean; waitingLabel: string | null; percent: number | null; eta: string; student?: boolean;
}) {
  const { locale } = useI18n();
  return (
    <>
      <section className="relative flex min-h-[220px] flex-col overflow-hidden rounded-[10px] border bg-card px-5 pb-5 pt-7 sm:px-10 sm:pb-5 sm:pt-8" aria-live="polite" aria-busy={completedView ? undefined : true}>
        <SmarTAIMascot variant="grading" size="md" className="absolute right-7 top-4 hidden sm:inline-flex" />
        <h2 className="text-[22px] font-bold leading-8 tracking-[-0.01em] text-foreground sm:pr-32 sm:text-[24px]">
          {completedView
            ? (locale === "en-US" ? "Grading Completed" : "批改已完成")
            : waitingLabel ?? (student ? (locale === "zh-CN" ? "正在批改你的作答" : "Grading your answers") : copy(locale, isFinalizing ? "finalizing" : "gradingAnswers"))}
        </h2>
        <p className="mt-1 text-[13px] leading-5 text-muted-foreground sm:pr-32 sm:text-[14px]">
          {copy(locale, "completedPrefix")} {queue.completed} / {queue.total} {copy(locale, "unitSuffix")}
          <span aria-hidden="true"> · </span>
          {completedView
            ? (locale === "en-US" ? "Historical progress snapshot" : "历史进度快照")
            : waitingLabel ?? `${copy(locale, "etaPrefix")} ${isFinalizing ? copy(locale, "almostDone") : eta}`}
        </p>
        <ModelProgressRows models={progress?.model_progress ?? []} locale={locale} />
        {progress?.saved_units !== undefined ? <p className="mt-1 text-xs text-muted-foreground">{locale === "zh-CN" ? "已保存至少一个模型评分的题次" : "Responses with at least one saved model grade"}: {progress.saved_units} / {queue.total}</p> : null}
        <GradingStageCounts progress={progress} total={queue.total} locale={locale} />

        <p className="mt-4 text-xs text-muted-foreground">{locale === "zh-CN" ? "整体进度（含初评与核验汇总）" : "Overall progress (initial grading, verification and aggregation)"}</p>
        <div className="mt-1 flex items-center gap-3">
          <div
            className="relative h-2 flex-1 overflow-hidden rounded-full bg-slate-200 dark:bg-slate-700"
            role="progressbar"
            aria-label={copy(locale, "title")}
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={percent ?? undefined}
            aria-valuetext={percent === null ? copy(locale, "syncing") : undefined}
          >
            {percent === null ? (
              waitingLabel ? null : <span className="absolute inset-y-0 left-0 w-1/3 animate-pulse rounded-full bg-primary" />
            ) : (
              <span className="block h-full rounded-full bg-primary transition-[width] duration-300" style={{ width: `${percent}%` }} />
            )}
          </div>
          <span className="w-14 shrink-0 text-right text-[18px] font-bold leading-6 text-primary sm:text-[20px]">
            {percent === null ? "—" : `${percent}%`}
          </span>
        </div>

        <div className="mt-auto flex flex-col gap-3 pt-5 sm:flex-row sm:items-center sm:justify-between">
          <span className="inline-flex min-h-7 w-fit items-center rounded-full bg-teal-100 px-3 text-[11px] font-semibold text-teal-700 dark:bg-teal-950/60 dark:text-teal-300 sm:text-[12px]">
            {completedView ? (locale === "en-US" ? "Completed" : "已完成") : copy(locale, "backgroundChip")}
          </span>
          <Link to={completedView ? `/tasks/${taskId}/review` : student ? "/student" : taskWorkspacePath(taskId)} className="inline-flex h-10 w-full items-center justify-center rounded-[8px] border bg-card px-5 text-[13px] font-semibold text-foreground outline-none hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring sm:w-[150px] sm:text-[14px]">
            {completedView ? (locale === "en-US" ? "View Grading Review" : "查看复核批改") : student ? (locale === "zh-CN" ? "返回我的作业" : "Back to my work") : copy(locale, "backWorkspace")}
          </Link>
        </div>
      </section>

      {!student && progress?.job_id && <GradingActivity key={progress.job_id} taskId={taskId} progress={progress} locale={locale} />}

      <QueueTable locale={locale} queue={queue} completed={!!completedView} />
    </>
  );
}

type QueueSummary = {
  total: number;
  completed: number;
  running: number;
  queued: number;
  errorSignals: number;
};

function GradingStageCounts({ progress, total, locale }: { progress: JobProgress | null; total: number; locale: Locale }) {
  return <div className="mt-1 space-y-1 text-xs text-muted-foreground">
    <p>{copy(locale, "initialCompleted")}: {progress?.fully_saved_units ?? "—"} / {total}</p>
    <p>{copy(locale, "pendingVerification")}: {progress?.pending_finalization_units ?? "—"} / {total}</p>
  </div>;
}

function deriveQueue(progress: JobProgress | null, problemCount: number, studentCount: number): QueueSummary {
  const total = progress && progress.total_students > 0 && progress.total_questions > 0
    ? progress.total_students * progress.total_questions
    : Math.max(0, problemCount) * Math.max(0, studentCount);
  const completed = Math.min(total, Math.max(0, progress?.completed_units ?? 0));
  const activePairs = new Set(
    (progress?.active ?? []).map((unit) => `${unit.student_id}\u0000${unit.q_id}`),
  );
  const running = Math.min(Math.max(0, total - completed), progress?.running_units ?? activePairs.size);
  const queued = Math.max(0, total - completed - running);
  const eventErrors = (progress?.messages ?? []).filter((event) => event.level === "error").length;
  const errorSignals = eventErrors + (progress?.error_detail && eventErrors === 0 ? 1 : 0);
  return { total, completed, running, queued, errorSignals };
}

function estimateRemaining(progress: JobProgress | null, total: number, completed: number, locale: Locale, etaSeconds?: number | null): string {
  if (!progress || total <= 0) return copy(locale, "estimating");
  if (completed >= total) return copy(locale, "almostDone");
  const remaining = (progress.model_progress ?? []).filter((model) => model.succeeded + model.failed < model.total);
  if (remaining.some((model) => model.retrying)) return locale === "zh-CN" ? "等待模型重试" : "Waiting for model retry";
  if (etaSeconds != null) return formatRemaining(etaSeconds, locale);
  return copy(locale, completed <= 0 ? "waitingFirst" : "estimating");
}

function formatRemaining(remainingSeconds: number, locale: Locale) {
  if (remainingSeconds < 60) {
    return copy(locale, "aboutSeconds").replace("{value}", String(Math.max(5, Math.ceil(remainingSeconds / 5) * 5)));
  }
  const minutes = Math.ceil(remainingSeconds / 60);
  if (minutes < 60) return copy(locale, "aboutMinutes").replace("{value}", String(minutes));
  const hours = Math.max(1, Math.ceil(minutes / 60));
  return copy(locale, "aboutHours").replace("{value}", String(hours));
}


function QueueTable({ locale, queue, completed }: { locale: Locale; queue: QueueSummary; completed: boolean }) {
  const rows = [
    { label: "completed" as const, count: queue.completed, state: "ok" as const, detail: completed ? "draftWritten" as const : "processingFinished" as const, tone: "success" as const },
    { label: "running" as const, count: queue.running, state: "grading" as const, detail: "expertsWorking" as const, tone: "primary" as const },
    { label: "queued" as const, count: queue.queued, state: "queuedState" as const, detail: "taskQueue" as const, tone: "neutral" as const },
    { label: "errorSignals" as const, count: queue.errorSignals, state: queue.errorSignals > 0 ? "errorSignals" as const : "none" as const, detail: queue.errorSignals > 0 ? "recentErrors" as const : "noErrors" as const, tone: queue.errorSignals > 0 ? "danger" as const : "success" as const },
  ];
  return (
    <section className="mt-10 overflow-hidden rounded-[8px] bg-card ring-1 ring-inset ring-border" aria-label={copy(locale, "queue")}>
      <div className="hidden h-[42px] grid-cols-[220px_120px_140px_minmax(0,1fr)] items-center bg-slate-50 px-[14px] text-[12px] font-semibold text-muted-foreground dark:bg-slate-900/40 sm:grid">
        <span>{copy(locale, "queue")}</span>
        <span>{copy(locale, "count")}</span>
        <span>{copy(locale, "state")}</span>
        <span>{copy(locale, "description")}</span>
      </div>
      <div className="divide-y">
        {rows.map((row) => (
          <div key={row.label} className="grid min-h-[48px] gap-2 px-4 py-3 text-[13px] sm:grid-cols-[220px_120px_140px_minmax(0,1fr)] sm:items-center sm:gap-0 sm:px-[14px] sm:py-0">
            <span className="font-semibold text-foreground">{copy(locale, row.label)}</span>
            <span className="text-muted-foreground">{row.count}</span>
            <span className={cn(
              "inline-flex min-h-7 w-fit min-w-[84px] items-center justify-center rounded-full px-3 text-[11px] font-semibold sm:text-[12px]",
              row.tone === "success" && "bg-emerald-100 text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300",
              row.tone === "primary" && "bg-blue-100 text-primary dark:bg-blue-950/60",
              row.tone === "neutral" && "bg-slate-100 text-muted-foreground dark:bg-slate-800",
              row.tone === "danger" && "bg-red-100 text-danger dark:bg-red-950/40",
            )}>{copy(locale, row.state)}</span>
            <span className="min-w-0 text-muted-foreground">{copy(locale, row.detail)}</span>
          </div>
        ))}
      </div>
    </section>
  );
}

function PageState({
  title,
  description,
  busy = false,
  action,
  href,
  onAction,
  secondaryAction,
  secondaryHref,
}: {
  title: string;
  description?: string;
  busy?: boolean;
  action?: string;
  href?: string;
  onAction?: () => void;
  secondaryAction?: string;
  secondaryHref?: string;
}) {
  return (
    <section className="mx-auto mt-[25px] flex min-h-[360px] w-full max-w-[940px] flex-col items-center justify-center rounded-[10px] border bg-card px-6 text-center" aria-busy={busy || undefined}>
      {busy ? <><SmarTAIMascot variant="grading" size="lg" /><LoaderCircle aria-hidden="true" className="mb-4 h-7 w-7 animate-spin text-primary" /></> : <CheckCircle2 aria-hidden="true" className="mb-4 h-7 w-7 text-muted-foreground" />}
      <h2 className="text-base font-semibold text-foreground">{title}</h2>
      {description ? <p className="mt-2 max-w-xl text-sm leading-6 text-muted-foreground">{description}</p> : null}
      <div className="mt-5 flex flex-col gap-2 sm:flex-row">
        {action && href ? <Link to={href} className="inline-flex h-9 items-center justify-center rounded-[7px] bg-primary px-4 text-sm font-semibold text-primary-foreground">{action}</Link> : null}
        {action && onAction ? <button type="button" onClick={onAction} className="h-9 rounded-[7px] bg-primary px-4 text-sm font-semibold text-primary-foreground">{action}</button> : null}
        {secondaryAction && secondaryHref ? <Link to={secondaryHref} className="inline-flex h-9 items-center justify-center rounded-[7px] border bg-card px-4 text-sm font-semibold hover:bg-muted">{secondaryAction}</Link> : null}
      </div>
    </section>
  );
}
