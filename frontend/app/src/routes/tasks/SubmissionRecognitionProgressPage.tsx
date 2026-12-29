import { canRetryRecognition, studentUrl, useCollection } from "@/components/tasks/CollectionContext";
import { taskWorkspacePath } from "@/lib/frontierSession";
import {
  AlertCircle,
  CheckCircle2,
  Clock3,
  Loader2,
  RefreshCw,
} from "lucide-react";
import { useRef, useState, type ReactNode } from "react";
import { Navigate, useNavigate, useParams } from "react-router-dom";
import { useManuallyCompleteSubmissionRecognition, useRetrySubmissionRecognition, useTask } from "@/api/hooks/tasks";
import { useStageProviders } from "@/api/hooks";
import { StageProviderSelect } from "@/components/models/StageProviderSelect";
import { getAPIErrorCode } from "@/api/client";
import { hasUnstartedSubmissions, submissionRequiresReupload } from "@/lib/submissionSourceOutcomes";
import { SmarTAIMascot } from "@/components/brand/SmarTAIMascot";
import { NewTaskStepper } from "@/components/new-task/NewTaskStepper";
import { SubmissionSourceOutcomePanel } from "@/components/tasks/SubmissionSourceOutcomePanel";
import { TaskExecutionControls } from "@/components/tasks/TaskExecutionControls";
import { TaskPausedState } from "@/components/tasks/TaskPausedState";
import { RecognitionActivity, RecognitionRequestStatus } from "@/components/tasks/RecognitionActivity";
import { Button } from "@/components/ui/Button";
import { RecoverableActionState } from "@/components/ui/RecoverableActionState";
import { useJobRecoveryError } from "@/hooks/useJobRecoveryError";
import { useTaskProgress } from "@/hooks/useTaskProgress";
import { useI18n } from "@/i18n/I18nProvider";
import type { MessageKey } from "@/i18n/messages";
import { cn } from "@/lib/cn";
import { classifyRecoverableError } from "@/lib/taskActionGuards";
import { isTaskAwaitingGrading, getTaskDestination, manualReviewDestination } from "@/lib/taskFlow";
import { submissionRecognitionIncomplete } from "@/lib/reviewConfirmation";
import type { JobProgress, TaskStatus } from "@/types";

type RecognitionStepState = "done" | "active" | "pending";

interface RecognitionStep {
  key: MessageKey;
  state: RecognitionStepState;
}

/** Figma 05 visual language adapted to the S02 submission-recognition facts. */
export function SubmissionRecognitionProgressPage() {
  const { taskId } = useParams();
  const navigate = useNavigate();
  const { locale, t } = useI18n();
  const taskQuery = useTask(taskId);
  const progressQuery = useTaskProgress(taskId);
  const retryRecognition = useRetrySubmissionRecognition();
  const manualRecognition = useManuallyCompleteSubmissionRecognition();
  const expertsQuery = useStageProviders();
  const [applyingModel, setApplyingModel] = useState(false);
  const [providerChoice, setProviderChoice] = useState<{ taskId: string | undefined; id: string } | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const retrying = useRef(false);
  const [openingManual, setOpeningManual] = useState(false);
  const taskState = progressQuery.data ?? taskQuery.data;
  // Status and file outcomes must come from the same snapshot. The detail cache
  // can still contain processing/failed files after the polled job has finished.
  const incomplete = submissionRecognitionIncomplete(taskState);
  const failedJobId = taskState?.last_failed_job_id ?? (incomplete ? taskState?.parse_job_id : null);
  const [retryError, setRetryError] = useJobRecoveryError(taskId, failedJobId);
  const providerId = providerChoice && providerChoice.taskId === taskId ? providerChoice.id : taskState?.submission_recognition_provider_id ?? "";
  const currentSources = taskState?.submission_sources?.filter(source => !failedJobId || source.job_id === failedJobId);
  const causes = new Set(currentSources?.filter(source => source.status === "failed").map(source => source.reason_code));
  const uncertain = taskState?.error === "provider_submit_uncertain" || causes.has("provider_submit_uncertain")
    || getAPIErrorCode(retryError) === "provider_submit_uncertain";
  const unread = hasUnstartedSubmissions(taskState);
  // Use the retry endpoint's classification of errors that need another upload;
  // mixed batches may still recover other files, including with another model.
  const requiresReupload = taskState?.error === "submission_retry_source_unavailable"
    || ["submission_retry_source_unavailable", "submission_retry_requires_reupload"].includes(getAPIErrorCode(retryError) ?? "")
    || (!unread && submissionRequiresReupload(currentSources));
  async function continueManually() {
    if (!taskId || !failedJobId || !taskState || openingManual || manualRecognition.isPending) return;
    setRetryError(null);
    setOpeningManual(true);
    try {
      const result = await manualRecognition.mutateAsync({ taskId, jobId: failedJobId,
        expectedWorkflowRevision: taskState.workflow_revision });
      navigate(manualReviewDestination(taskId, "submissions", result.status), { replace: true });
    } catch (error) { setRetryError(error); }
    finally { setOpeningManual(false); }
  }
  async function retry() {
    if (applyingModel || requiresReupload || retrying.current || retryRecognition.isPending || !taskId || !taskState || !failedJobId || !providerId) return;
    retrying.current = true; setRetryError(null);
    try {
      await retryRecognition.mutateAsync({ taskId, jobId: failedJobId, recognitionProviderId: providerId,
        expectedWorkflowRevision: taskState.workflow_revision, acknowledgePossibleDuplicateCall: uncertain || taskState.status === "submissions_paused" || taskState.error === "operation_cancelled" });
      await Promise.all([taskQuery.refetch(), progressQuery.refetch()]);
    } catch (error) { setRetryError(error); }
    finally { retrying.current = false; }
  }
  const status = (progressQuery.data?.status ?? taskQuery.data?.status) as TaskStatus | undefined;

  if (taskId && status === "draft") {
    return <Navigate to={`/tasks/${taskId}/upload/problems`} replace />;
  }
  if (taskId && (status === "extracting_problems" || status === "problems_paused")) {
    return <Navigate to={`/tasks/${taskId}/problems/progress`} replace />;
  }
  if (taskId && status === "problems_ready") {
    return <Navigate to={`/tasks/${taskId}/submissions/upload`} replace />;
  }
  if (taskId && (status === "grading" || status === "grading_paused")) {
    return <Navigate to={`/tasks/${taskId}/grading/progress`} replace />;
  }
  if (taskId && status === "graded") {
    return <Navigate to={`/tasks/${taskId}/review`} replace />;
  }
  const otherStageFailed = status === "error" && failedJobId &&
    (failedJobId === taskState?.extract_job_id || failedJobId === taskState?.grading_job_id);
  if (taskState && (status === "finalized" || otherStageFailed)) {
    return <Navigate to={getTaskDestination(taskState)} replace />;
  }
  if (taskId && status && isTaskAwaitingGrading(status) && !incomplete) {
    return <Navigate to={`/tasks/${taskId}/submissions`} replace />;
  }

  const refresh = async () => {
    setRefreshing(true); setRetryError(null);
    try { await Promise.all([taskQuery.refetch(), progressQuery.refetch()]); }
    finally { setRefreshing(false); }
  };
  const progressFailure = retryError ?? taskState?.error ?? progressQuery.progress?.error_detail
    ?? (causes.size > 1 ? "submission_batch_incomplete" : causes.values().next().value)
    ?? progressQuery.error
    ?? taskQuery.error;

  const retryModelSelect = (
    <StageProviderSelect allowByok onApplyingChange={setApplyingModel}
      id="submission-retry-provider"
      label={locale === "zh-CN" ? "作答识别模型" : "Submission recognition model"}
      hint={locale === "zh-CN" ? "可选择继续处理或重试时使用的模型。" : "Choose the model for continuing or retrying submission recognition."}
      experts={expertsQuery.data ?? []}
      value={providerId}
      locale={locale}
      disabled={openingManual || retryRecognition.isPending || expertsQuery.isLoading}
      onChange={(id) => setProviderChoice({ taskId, id })}
      className="mb-4"
    />
  );
  if (!taskId) {
    return (
      <ProgressPageFrame title={t("submissionProgressTitle")}>
        {retryModelSelect}
        <RecoveryState
          title={t("submissionProgressTaskMissing")}
          description={t("submissionProgressTaskMissingDescription")}
          primaryLabel={t("submissionProgressViewTasks")}
          onPrimary={() => navigate(taskWorkspacePath(taskId, "/history"))}
        />
      </ProgressPageFrame>
    );
  }

  if (status === "error" || status === "submissions_paused" || (isTaskAwaitingGrading(status) && incomplete)) {
    const paused = status === "submissions_paused";
    const info = classifyRecoverableError(progressFailure, {
      locale,
      // A memory stop explains the unread files. Keep each attempted
      // file's reason in the panel without replacing the stop notice.
      submissionSources: retryError || (unread && taskState?.error === "submission_memory_busy") ? undefined : currentSources,
      providerFailures: retryError ? undefined : progressQuery.progress?.provider_failures,
      phase: progressQuery.progress?.current_step ?? progressQuery.progress?.phase ?? "submission_recognition",
      jobId: failedJobId,
      taskId,
      returnTo: `/tasks/${taskId}/submissions/progress`,
    });
    return (
      <ProgressPageFrame title={paused ? t("submissionProgressTitle") : locale === "en-US" ? "Submission recognition did not complete" : "作答识别未完成"} returnState={{ imageRecoveryModel: providerId }}>
        <>
          {retryModelSelect}
          {paused && !retryError && !info.retryUnavailable && !requiresReupload ? <TaskPausedState status="submissions_paused" onContinue={() => void retry()}
            onManual={failedJobId ? () => void continueManually() : undefined}
            busy={retryRecognition.isPending || manualRecognition.isPending || openingManual || refreshing} manualBusy={openingManual} disabled={applyingModel || !failedJobId || !providerId} /> : <RecoverableActionState
            info={requiresReupload ? { ...info, retryUnavailable: true } : info}
            locale={locale}
            usageContext={{ providerIds: [providerId], providers: expertsQuery.data ?? [] }}
            className="min-h-[300px]"
            workflowRecovery={{ retry: { onClick: () => void retry(), busy: retryRecognition.isPending || refreshing, disabled: applyingModel || openingManual || !failedJobId || !providerId }, configurationHref: `/tasks/${taskId}/submissions/upload`, configurationState: { imageRecoveryModel: providerId } }}
            additionalActions={[...(failedJobId && !info.retryUnavailable ? [{ label: openingManual ? (locale === "zh-CN" ? "正在打开…" : "Opening…") : (locale === "zh-CN" ? "人工继续处理" : "Continue manually"), onClick: () => void continueManually(), busy: openingManual || manualRecognition.isPending, disabled: retryRecognition.isPending || refreshing }] : []), { label: t("submissionProgressRefresh"), onClick: () => void refresh(), busy: retryRecognition.isPending || refreshing, disabled: openingManual }]}
          />}
          {!paused && <SubmissionSourceOutcomePanel
            requiredOnly
            pendingNotStarted={unread}
            summary={taskState?.submission_source_summary}
            sources={currentSources}
            locale={locale}
            taskId={taskId}
            className="mt-4"
          />}
          <RecognitionActivity progress={progressQuery.progress} locale={locale} incomplete={!paused} />
        </>
      </ProgressPageFrame>
    );
  }

  const hasReadableState = Boolean(status || taskQuery.data || progressQuery.data);
  if (!hasReadableState && (taskQuery.isError || progressQuery.isError)) {
    const info = classifyRecoverableError(progressQuery.error ?? taskQuery.error, {
      locale,
      phase: "submission_recognition_status",
      returnTo: `/tasks/${taskId}/submissions/progress`,
    });
    return (
      <ProgressPageFrame title={t("submissionProgressTitle")} returnState={{ imageRecoveryModel: providerId }}>
        {retryModelSelect}
        <RecoverableActionState
          info={info}
          locale={locale}
          className="min-h-[430px]"
          workflowRecovery={{ retry: { label: locale === "zh-CN" ? "刷新状态" : "Refresh status", onClick: () => void refresh(), busy: refreshing }, configurationHref: `/tasks/${taskId}/submissions/upload`, configurationState: { imageRecoveryModel: providerId } }}
      />
      </ProgressPageFrame>
    );
  }

  if (status !== "parsing_submissions") {
    return (
      <ProgressPageFrame title={t("submissionProgressTitle")}>
        <LoadingState label={t("submissionProgressReading")} />
      </ProgressPageFrame>
    );
  }

  const progress = progressQuery.progress;
  const queued = progressQuery.data?.active_operation_status === "pending";
  return <RecognitionProgress taskId={taskId} queued={queued} progress={progress}
    progressPercent={progressQuery.percent} stale={progressQuery.isError}
    controls={<TaskExecutionControls showModelWaits={false} taskId={taskId} state={progressQuery.data} progress={progress}
        onChanged={() => Promise.all([taskQuery.refetch(), progressQuery.refetch()])} />}
    outcome={<SubmissionSourceOutcomePanel
        requiredOnly
        summary={taskState?.submission_source_summary}
        sources={taskState?.submission_sources}
        locale={locale}
        taskId={taskId}
        className="mt-4"
      />} />;
}

export function StudentRecognitionProgress() {
  const { taskId, work, refresh } = useCollection()!;
  const { t, locale } = useI18n();
  const navigate = useNavigate();
  const row = work.rows[0];
  if (["failed", "cancelled", "error"].includes(row.recognition ?? "")) {
    const retry = canRetryRecognition(row);
    const zh = locale === "zh-CN";
    return <ProgressPageFrame title={t("submissionProgressFailedTitle")}>
      <RecoveryState title={t("submissionProgressFailedTitle")}
        description={retry
          ? (zh ? "教师已授权重新识别原件。请先选择模型并确认费用，提交时间不变。" : "Your teacher allowed a retry. Choose a model and confirm the cost. Submission time stays unchanged.")
          : row.locked && !row.original_id
          ? (zh ? "原件已清理，无法重新识别。请联系教师。" : "The original has been removed. Recognition cannot be retried. Contact your teacher.")
          : row.locked ? (zh ? "作答已锁定，请联系教师申请重新识别原件。" : "Your work is locked. Ask your teacher to allow a retry.") : t("submissionProgressFailedDescription")}
        primaryLabel={retry ? (zh ? "重新识别原件" : "Recognize original again") : row.locked ? (zh ? "返回我的作业" : "Back to my work") : t("submissionProgressChooseAgain")}
        onPrimary={() => navigate(row.locked && !retry ? "/student" : studentUrl(taskId, "upload"))}
        secondaryLabel={t("submissionProgressRefresh")} onSecondary={() => void refresh()} />
    </ProgressPageFrame>;
  }
  return <RecognitionProgress taskId={taskId} student progress={work.progress ?? null}
    queued={row.recognition === "pending"} progressPercent={work.progress?.progress_percent ?? null} />;
}

function RecognitionProgress({ taskId, progress, queued, progressPercent, stale = false, student, controls, outcome }: {
  taskId: string; progress: JobProgress | null; queued: boolean; progressPercent: number | null;
  stale?: boolean; student?: boolean; controls?: ReactNode; outcome?: ReactNode;
}) {
  const { t, locale } = useI18n();
  const navigate = useNavigate();
  const waitingLabel = queued ? (locale === "zh-CN" ? "排队中" : "Queued")
    : t("submissionProgressProcessing");
  const metrics = progress?.stage_metrics ?? {};
  const totalFiles = metric(metrics, "files_total", progress?.total_students ?? 0);
  const processedFiles = metric(metrics, "files_processed", progress?.completed_units ?? 0);
  const matchedIdentities = metric(metrics, "identities_matched");
  const reviewIdentities = metric(metrics, "identities_needing_review");
  const answersSplit = metric(metrics, "answers_split");
  const hasDeterminateProgress = totalFiles > 0 && (!queued || processedFiles > 0);
  const percent = hasDeterminateProgress ? progressPercent : null;

  return (
    <ProgressPageFrame title={t("submissionProgressTitle")}>
      {controls}
      <section
        className="flex min-h-[430px] w-full flex-col rounded-[10px] border bg-card px-5 py-7 sm:px-10 sm:py-10"
        aria-live="polite"
        aria-busy="true"
      >
        <div className="flex items-start justify-between gap-4">
          <div>
          <h2 className="text-[22px] font-bold leading-8 tracking-[-0.01em] text-foreground sm:text-2xl">
            {queued ? (locale === "zh-CN" ? "作答识别已排队" : "Submission recognition is queued")
              : student ? (locale === "zh-CN" ? "正在识别你的作答" : "Recognizing your answers") : t("submissionProgressRecognizing")}
          </h2>
          <p className="mt-2 text-sm leading-6 text-muted-foreground">
            {hasDeterminateProgress
              ? `${t("submissionProgressProcessed")} ${processedFiles} / ${totalFiles} ${t("submissionProgressFiles")} · ${t("submissionProgressBackgroundSuffix")}`
              : t("submissionProgressBackgroundDescription")}
          </p>
          </div>
          <SmarTAIMascot variant="thinking" size="md" className="hidden sm:inline-flex" />
        </div>

        <div className="mt-6 flex items-center gap-3">
          <div
            className="relative h-2 flex-1 overflow-hidden rounded-full bg-slate-200 dark:bg-slate-700"
            role="progressbar"
            aria-label={t("submissionProgressProgressLabel")}
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={percent ?? undefined}
            aria-valuetext={percent === null ? waitingLabel : undefined}
          >
            {percent === null ? (
              queued ? null : <span className="absolute inset-y-0 left-0 w-1/3 animate-pulse rounded-full bg-primary" />
            ) : (
              <span
                className="block h-full rounded-full bg-primary transition-[width] duration-300"
                style={{ width: `${percent}%` }}
              />
            )}
          </div>
          <span className="w-14 shrink-0 text-right text-sm font-semibold text-primary sm:text-lg">
            {percent === null ? waitingLabel : `${percent}%`}
          </span>
        </div>

        {!queued && <RecognitionRequestStatus progress={progress} locale={locale} stale={stale} />}

        <div className="mt-8 grid min-h-0 flex-1 gap-6 md:grid-cols-[210px_minmax(0,1fr)] md:gap-16">
          <ol className="grid content-start gap-3" aria-label={t("submissionProgressStepsLabel")}>
            {getRecognitionSteps(progress, student).map((step) => (
              <RecognitionStepItem key={step.key} step={step} label={t(step.key)} />
            ))}
          </ol>

          <div className="relative min-h-64 min-w-0 md:min-h-0">
            <RecognitionActivity progress={progress} locale={locale} fill summary={<>
              {t("submissionProgressMatched")} {matchedIdentities}
              {" · "}{t("submissionProgressNeedsReview")} {reviewIdentities}
              {" · "}{t("submissionProgressAnswersSplit")} {answersSplit}
            </>} />
          </div>
        </div>
      </section>

      {outcome}
      <div className="mt-[30px] flex flex-col justify-end gap-3 sm:flex-row">
        <Button
          type="button"
          variant="secondary"
          className="h-10 w-full px-6 sm:w-auto sm:min-w-[130px]"
          onClick={() => navigate(student ? "/student" : taskWorkspacePath(taskId))}
        >
          {student ? (locale === "zh-CN" ? "返回我的作业" : "Back to my work") : t("submissionProgressRunInBackground")}
        </Button>
        {!student && <Button
          type="button"
          variant="secondary"
          className="h-10 w-full px-6 sm:w-auto sm:min-w-[150px]"
          onClick={() => navigate(taskWorkspacePath(taskId, "/history"))}
        >
          {t("submissionProgressViewTasks")}
        </Button>}
      </div>
    </ProgressPageFrame>
  );
}

function ProgressPageFrame({ title, children, returnState }: { title: string; children: ReactNode; returnState?: unknown }) {
  return (
    <div className="w-full max-w-[1300px]">
      <h1 className="text-[30px] font-bold leading-9 tracking-[-0.02em] text-foreground">
        {title}
      </h1>
      <NewTaskStepper currentStep={3} returnState={returnState} returnStateStep={3} />
      <div className="mx-auto mt-[45px] w-full max-w-[800px]">{children}</div>
    </div>
  );
}

function RecognitionStepItem({ step, label }: { step: RecognitionStep; label: string }) {
  return (
    <li
      className={cn(
        "flex min-h-7 items-center gap-2 rounded-full px-3 py-1 text-xs font-semibold sm:text-sm",
        step.state === "done"
          ? "bg-emerald-100 text-emerald-700 dark:bg-emerald-950/70 dark:text-emerald-200"
          : step.state === "active"
            ? "bg-blue-100 text-primary dark:bg-blue-950/70 dark:text-blue-200"
            : "bg-slate-100 text-muted-foreground dark:bg-slate-800",
      )}
    >
      {step.state === "done" ? (
        <CheckCircle2 aria-hidden="true" className="h-4 w-4 shrink-0" />
      ) : step.state === "active" ? (
        <Loader2 aria-hidden="true" className="h-4 w-4 shrink-0 animate-spin" />
      ) : (
        <Clock3 aria-hidden="true" className="h-4 w-4 shrink-0" />
      )}
      <span className="min-w-0 break-words">{label}</span>
    </li>
  );
}

function LoadingState({ label }: { label: string }) {
  return (
    <section className="flex min-h-[430px] items-center justify-center rounded-[10px] border bg-card px-6 text-center">
      <div>
        <SmarTAIMascot variant="thinking" size="lg" className="mx-auto" />
        <Loader2 aria-hidden="true" className="mx-auto h-7 w-7 animate-spin text-primary" />
        <p className="mt-4 text-sm font-medium text-muted-foreground">{label}</p>
      </div>
    </section>
  );
}

function RecoveryState({
  title,
  description,
  primaryLabel,
  onPrimary,
  secondaryLabel,
  onSecondary,
  busy = false,
}: {
  title: string;
  description: string;
  primaryLabel: string;
  onPrimary: () => void;
  secondaryLabel?: string;
  onSecondary?: () => void;
  busy?: boolean;
}) {
  return (
    <section className="flex min-h-[430px] items-center justify-center rounded-[10px] border bg-card px-6 py-10 text-center">
      <div className="max-w-md">
        <span className="mx-auto inline-flex h-11 w-11 items-center justify-center rounded-full bg-red-50 text-danger dark:bg-red-950/40">
          <AlertCircle aria-hidden="true" className="h-5 w-5" />
        </span>
        <h2 className="mt-4 text-xl font-bold text-foreground">{title}</h2>
        <p className="mt-2 text-sm leading-6 text-muted-foreground">{description}</p>
        <div className="mt-6 flex flex-col justify-center gap-3 sm:flex-row">
          <Button type="button" className="h-10 px-5" onClick={onPrimary} disabled={busy}>
            {busy ? <Loader2 aria-hidden="true" className="h-4 w-4 animate-spin" /> : null}
            {primaryLabel}
          </Button>
          {secondaryLabel && onSecondary ? (
            <Button
              type="button"
              variant="secondary"
              className="h-10 px-5"
              onClick={onSecondary}
              disabled={busy}
            >
              {secondaryLabel === primaryLabel && busy ? (
                <RefreshCw aria-hidden="true" className="h-4 w-4 animate-spin" />
              ) : null}
              {secondaryLabel}
            </Button>
          ) : null}
        </div>
      </div>
    </section>
  );
}

function getRecognitionSteps(progress: JobProgress | null, student = false): RecognitionStep[] {
  const currentStep = progress?.current_step;
  const finished = progress?.phase === "done" || currentStep === "completed";
  const consolidating = currentStep === "consolidating_submission_results";
  const recognizing = currentStep === "recognizing_submissions" || (progress?.completed_units ?? 0) > 0;
  const preparing = ["preparing_submission_files", "recognition_read", "pdf_index", "reading_source", "recognizing_with_ocr", "source_prepared"].includes(currentStep ?? "") || !currentStep;

  return [
    { key: "submissionProgressStepFilesReceived", state: "done" },
    {
      key: "submissionProgressStepPrepareFiles",
      state: finished || consolidating || recognizing ? "done" : preparing && !(student && progress?.phase === "pending") ? "active" : "pending",
    },
    {
      key: "submissionProgressStepIdentityMatching",
      state: student || finished || consolidating ? "done" : recognizing ? "active" : "pending",
    },
    {
      key: "submissionProgressStepAnswerSplitting",
      state: finished || consolidating ? "done" : recognizing ? "active" : "pending",
    },
    {
      key: "submissionProgressStepSaveResults",
      state: finished ? "done" : consolidating ? "active" : "pending",
    },
  ];
}


function metric(metrics: Record<string, number>, key: string, fallback = 0) {
  const value = metrics[key];
  return typeof value === "number" && Number.isFinite(value) && value >= 0
    ? value
    : fallback;
}
