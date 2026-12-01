import { taskWorkspacePath } from "@/lib/frontierSession";
import {
  AlertCircle,
  CheckCircle2,
  Clock3,
  Loader2,
  RefreshCw,
} from "lucide-react";
import { useRef, useState, type ReactNode } from "react";
import { APIError, getAPIErrorCode } from "@/api/client";
import { Navigate, useNavigate, useParams } from "react-router-dom";
import { useManuallyCompleteQuestionPreparation, useRetryQuestionPreparation, useStageProviders, useTask } from "@/api/hooks";
import { SmarTAIMascot } from "@/components/brand/SmarTAIMascot";
import { StageProviderSelect } from "@/components/models/StageProviderSelect";
import { NewTaskStepper } from "@/components/new-task/NewTaskStepper";
import { TaskExecutionControls } from "@/components/tasks/TaskExecutionControls";
import { TaskPausedState } from "@/components/tasks/TaskPausedState";
import { RecognitionActivity, RecognitionRequestStatus } from "@/components/tasks/RecognitionActivity";
import { QuestionPreparationDiagnostics } from "@/components/tasks/QuestionPreparationDiagnostics";
import { Button } from "@/components/ui/Button";
import { RecoverableActionState } from "@/components/ui/RecoverableActionState";
import { useJobRecoveryError } from "@/hooks/useJobRecoveryError";
import { useTaskProgress } from "@/hooks/useTaskProgress";
import { useI18n } from "@/i18n/I18nProvider";
import type { Locale, MessageKey } from "@/i18n/messages";
import { cn } from "@/lib/cn";
import { getTaskDestination, manualReviewDestination } from "@/lib/taskFlow";
import { classifyRecoverableError } from "@/lib/taskActionGuards";
import type { JobProgress, TaskStatus } from "@/types";

const QUESTION_WORKSPACE_STATUSES = new Set<TaskStatus>([
  "problems_ready",
  "parsing_submissions",
  "submissions_paused",
  "submissions_ready",
  "grading_setup",
  "grading",
  "grading_paused",
  "graded",
]);

type RecognitionStepState = "done" | "active" | "pending";

interface RecognitionStep {
  code: string;
  labelKey?: MessageKey;
  state: RecognitionStepState;
}

/** Figma 05 focused progress screen for the problem-recognition job. */
export function ProblemRecognitionProgressPage() {
  const { taskId } = useParams();
  const navigate = useNavigate();
  const { locale, t } = useI18n();
  const taskQuery = useTask(taskId);
  const expertsQuery = useStageProviders();
  const retryPreparation = useRetryQuestionPreparation();
  const manualPreparation = useManuallyCompleteQuestionPreparation();
  const [openingManual, setOpeningManual] = useState(false);
  const progressQuery = useTaskProgress(taskId);
  const [isRefreshing, setIsRefreshing] = useState(false);
  const [acknowledgedJobId, setAcknowledgedJobId] = useState<string | null>(null);
  const [applyingModel, setApplyingModel] = useState(false);
  const [providerChoice, setProviderChoice] = useState<{ taskId: string | undefined; id: string } | null>(null);
  const retrying = useRef(false);
  // The polled snapshot also owns recovery metadata; detail can predate the failure.
  const taskState = progressQuery.data ?? taskQuery.data;
  const [retryFailure, setRetryFailure] = useJobRecoveryError(taskId, taskState?.last_failed_job_id);
  const status = taskState?.status as TaskStatus | undefined;
  const recognitionProviderId = providerChoice && providerChoice.taskId === taskId ? providerChoice.id : taskState?.question_recognition_provider_id ?? "";
  const enabledExperts = (expertsQuery.data ?? []).filter((expert) => expert.enabled);

  if (taskId && status === "draft" && !taskQuery.isFetching && !progressQuery.isFetching) {
    return <Navigate to={`/tasks/${taskId}/upload/problems`} replace />;
  }

  if (taskState && status === "finalized") {
    return <Navigate to={getTaskDestination(taskState)} replace />;
  }

  if (taskId && status && QUESTION_WORKSPACE_STATUSES.has(status) && !openingManual) {
    return <Navigate to={`/tasks/${taskId}/questions`} replace />;
  }

  const refresh = async () => {
    setIsRefreshing(true);
    try {
      await Promise.all([taskQuery.refetch(), progressQuery.refetch()]);
    } finally {
      setIsRefreshing(false);
    }
  };
  const progressFailure = retryFailure
    ?? progressQuery.progress?.error_detail
    ?? [...(progressQuery.progress?.messages ?? [])].reverse().find((event) => event.level === "error")?.message
    ?? taskState?.error
    ?? progressQuery.error
    ?? taskQuery.error;

  const retryModelSelect = (
    <StageProviderSelect allowByok onApplyingChange={setApplyingModel}
      id="question-retry-provider"
      label={locale === "zh-CN" ? "题目准备模型" : "Question preparation model"}
      hint={locale === "zh-CN" ? "可选择继续处理或重试时使用的模型。" : "Choose the model for continuing or retrying question preparation."}
      experts={enabledExperts}
      value={recognitionProviderId}
      disabled={openingManual || retryPreparation.isPending || expertsQuery.isLoading}
      locale={locale}
      onChange={(id) => setProviderChoice({ taskId, id })}
    />
  );
  if (!taskId) {
    return (
      <ProgressPageFrame title={t("problemProgressTitle")}>
        <div className="grid gap-4">
          {retryModelSelect}
          <RecoveryState
            title={t("problemProgressTaskMissing")}
            description={t("problemProgressTaskMissingDescription")}
            primaryLabel={t("problemProgressViewTasks")}
            onPrimary={() => navigate(taskWorkspacePath(taskId, "/history"))}
          />
        </div>
      </ProgressPageFrame>
    );
  }

  if (status === "error" || status === "problems_paused") {
    const paused = status === "problems_paused";
    const recognitionFailure = progressQuery.progress?.recognition_failure;
    const failureWithPages = !retryFailure && recognitionFailure && typeof progressFailure === "string"
      ? new APIError(422, progressFailure, { detail: { ...recognitionFailure, code: progressFailure } })
      : progressFailure;
    const info = classifyRecoverableError(failureWithPages, {
      locale,
      providerFailures: progressQuery.progress?.provider_failures,
      savedStems: progressQuery.progress?.preparation_counts?.stems,
      phase: progressQuery.progress?.current_step ?? progressQuery.progress?.phase ?? "question_preparation",
      taskId,
      jobId: taskState?.last_failed_job_id,
      returnTo: `/tasks/${taskId}/problems/progress`,
    });
    const failedJobId = taskState?.last_failed_job_id;
    const openManualReview = async () => {
      if (!failedJobId || openingManual || manualPreparation.isPending || taskState?.workflow_revision === undefined) return;
      setOpeningManual(true);
      setRetryFailure(null);
      try {
        const result = await manualPreparation.mutateAsync({ taskId, jobId: failedJobId,
          expectedWorkflowRevision: taskState.workflow_revision });
        navigate(manualReviewDestination(taskId, "questions", result.status), { replace: true });
      } catch (error) { setRetryFailure(error); }
      finally { setOpeningManual(false); }
    };
    const submissionUncertain = taskState?.error === "provider_submit_uncertain" || getAPIErrorCode(retryFailure) === "provider_submit_uncertain";
    if (progressFailure === "scan_response_truncated") {
      info.description += locale === "zh-CN"
        ? " 用同一模型重试时，这次被截断的定位请求可能会使用更多输出 token，增加等待时间和模型用量。"
        : " Retrying with the same model may give this truncated page search a larger output allowance, increasing wait time and token usage.";
    }
    if (submissionUncertain) {
      info.description += locale === "zh-CN"
        ? " 重试时会复用已识别资料，并继续未完成的题目。"
        : " Retrying reuses recognized sources and continues incomplete questions.";
      info.actionKind = "retry";
    }
    const canRetryPreparedSources = Boolean(
      !applyingModel && !info.retryUnavailable && failedJobId && recognitionProviderId && taskState,
    );
    const retryPreparedSources = async () => {
      if (applyingModel || info.retryUnavailable || retrying.current || retryPreparation.isPending) return;
      if (!taskId || !failedJobId || !recognitionProviderId || !taskState) return;
      if (submissionUncertain && acknowledgedJobId !== failedJobId) return;
      setRetryFailure(null);
      retrying.current = true;
      try {
        await retryPreparation.mutateAsync({
          taskId,
          jobId: failedJobId,
          recognitionProviderId,
          expectedWorkflowRevision: taskState.workflow_revision,
          ...(paused || submissionUncertain || taskState.error === "operation_cancelled" ? { acknowledgePossibleDuplicateCall: true } : {}),
        });
        setAcknowledgedJobId(null);
        await refresh();
      } catch (error) {
        setRetryFailure(error);
      } finally {
        retrying.current = false;
      }
    };
    return (
      <ProgressPageFrame title={t("problemProgressTitle")} returnState={{ imageRecoveryModel: recognitionProviderId }}>
        <div className="grid grid-cols-1 gap-4">
          {retryModelSelect}
          {!paused && <QuestionGenerationFailureSummary
            progress={progressQuery.progress}
            locale={locale}
          />}
          {submissionUncertain && failedJobId ? (
            <label className="flex items-start gap-3 text-sm">
              <input type="checkbox" className="mt-1" checked={acknowledgedJobId === failedJobId}
                disabled={retryPreparation.isPending}
                onChange={(event) => setAcknowledgedJobId(event.target.checked ? failedJobId : null)} />
              {locale === "zh-CN" ? "我了解可能再次计费，确认重试未完成的题目" : "I understand possible additional charges and confirm retrying incomplete questions"}
            </label>
          ) : null}
          {paused && !retryFailure && !info.retryUnavailable ? <TaskPausedState status="problems_paused"
            onContinue={() => void retryPreparedSources()} onManual={failedJobId ? () => void openManualReview() : undefined}
            busy={isRefreshing || retryPreparation.isPending || manualPreparation.isPending || openingManual}
            manualBusy={openingManual} disabled={!canRetryPreparedSources} /> : <RecoverableActionState
            info={info}
            locale={locale}
            usageContext={{ providerIds: [recognitionProviderId], providers: expertsQuery.data ?? [] }}
            workflowRecovery={{
              retry: { onClick: () => void retryPreparedSources(),
                busy: isRefreshing || retryPreparation.isPending,
                disabled: openingManual || !canRetryPreparedSources || (submissionUncertain && acknowledgedJobId !== failedJobId) },
              configurationHref: `/tasks/${taskId}/upload/problems`,
              configurationState: { imageRecoveryModel: recognitionProviderId },
            }}
            additionalActions={[
              ...(failedJobId && !info.retryUnavailable ? [{
                label: openingManual ? (locale === "zh-CN" ? "正在打开…" : "Opening…") : (locale === "zh-CN" ? "人工继续处理" : "Continue manually"),
                busy: openingManual || manualPreparation.isPending,
                disabled: retryPreparation.isPending || openingManual,
                onClick: openManualReview,
              }] : []),
              { label: t("problemProgressRefresh"), onClick: () => void refresh(), busy: isRefreshing || retryPreparation.isPending, disabled: openingManual },
            ]}
          />}
          <RecognitionActivity progress={progressQuery.progress} locale={locale} incomplete={!paused} />
        </div>
      </ProgressPageFrame>
    );
  }

  const hasReadableState = Boolean(status || taskQuery.data || progressQuery.data);
  if (!hasReadableState && (taskQuery.isError || progressQuery.isError)) {
    const info = classifyRecoverableError(progressQuery.error ?? taskQuery.error, {
      locale,
      phase: "question_preparation_status",
      returnTo: `/tasks/${taskId}/problems/progress`,
    });
    return (
      <ProgressPageFrame title={t("problemProgressTitle")} returnState={{ imageRecoveryModel: recognitionProviderId }}>
        <div className="grid gap-4">
          {retryModelSelect}
          <RecoverableActionState
            info={info}
            locale={locale}
            className="min-h-[430px]"
            workflowRecovery={{ retry: { label: locale === "zh-CN" ? "刷新状态" : "Refresh status", onClick: () => void refresh(), busy: isRefreshing }, configurationHref: `/tasks/${taskId}/upload/problems`, configurationState: { imageRecoveryModel: recognitionProviderId } }}
          />
        </div>
      </ProgressPageFrame>
    );
  }

  if (status !== "extracting_problems") {
    return (
      <ProgressPageFrame title={t("problemProgressTitle")}>
        <LoadingState label={t("problemProgressReading")} />
      </ProgressPageFrame>
    );
  }

  const candidateProgress = progressQuery.progress;
  const activeJobId = progressQuery.data?.active_job_id;
  const progress = (
    candidateProgress?.job_id && activeJobId && candidateProgress.job_id !== activeJobId
      ? null
      : candidateProgress
  );
  const queued = progressQuery.data?.active_operation_status === "pending";
  const hasSavedProgress = (progress?.completed_steps ?? 0) > 0 || (progress?.completed_units ?? 0) > 0;
  const queuedLabel = locale === "zh-CN" ? "等待后台处理" : "Waiting for a worker";
  const queuedDescription = hasSavedProgress ? (locale === "zh-CN" ? "已完成进度已保留，正在等待后台继续处理。" : "Completed progress is saved; waiting for a worker to continue.") : locale === "zh-CN"
    ? "任务已保存，正在等待后台处理名额。识别尚未开始，无需重复提交。"
    : "Your task is saved and waiting for an available worker. Recognition has not started; no need to submit it again.";
  const steps = getRecognitionSteps(progress).map((step) => queued && step.state !== "done" ? { ...step, state: "pending" as const } : step);
  const nestedStep = progress?.current_step && STAGE_LABEL_KEYS[progress.current_step]
    ? { code: progress.current_step, labelKey: STAGE_LABEL_KEYS[progress.current_step], state: "active" as const }
    : null;
  const activeStep = nestedStep ?? steps.find((step) => step.state === "active")
    ?? steps.find((step) => step.code === progress?.current_step)
    ?? steps.at(-1);
  const activeStageLabel = queued ? queuedLabel : activeStep
    ? getStageLabel(activeStep, locale, t)
    : t("problemProgressRecognizingStructure");
  const hasDeterminateProgress = Boolean(
    progress &&
      typeof progress.total_steps === "number" &&
      progress.total_steps > 0 &&
      typeof progress.completed_steps === "number",
  );
  const percent = queued && !hasSavedProgress ? null : hasDeterminateProgress ? progressQuery.percent : null;
  const generationMetrics = progress?.stage_metrics ?? {};
  const generationTotal = generationMetrics.solution_total_questions ?? 0;
  const generationCompleted = Math.min(
    generationTotal,
    generationMetrics.solution_completed_questions ?? 0,
  );
  const questionLabel = (qId: string) => progress?.question_labels?.[qId] ?? (locale === "zh-CN" ? "未编号题目" : "Unnumbered question");
  const activeQuestionLabels = (progress?.active_question_ids ?? []).map(questionLabel);
  const failedQuestionLabels = (progress?.failed_question_ids ?? []).map((qId) => {
    const label = questionLabel(qId);
    const errorCode = progress?.question_error_codes?.[qId];
    return errorCode
      ? `${label}${locale === "zh-CN" ? "（" : " ("}${questionGenerationErrorLabel(errorCode, locale)}${locale === "zh-CN" ? "）" : ")"}`
      : label;
  });

  return (
    <ProgressPageFrame title={t("problemProgressTitle")}>
      <TaskExecutionControls showModelWaits={false} taskId={taskId} state={progressQuery.data} progress={progress}
        onChanged={() => Promise.all([taskQuery.refetch(), progressQuery.refetch()])} />
      <section
        className="flex min-h-[430px] w-full flex-col rounded-[10px] border bg-card px-5 py-7 sm:px-10 sm:py-10"
        aria-live="polite"
        aria-busy="true"
      >
        <div className="flex items-start justify-between gap-4">
          <div>
          <h2 className="text-[22px] font-bold leading-8 tracking-[-0.01em] text-foreground sm:text-2xl">
            <span className="text-muted-foreground">{t("problemProgressActiveStage")}：</span>{" "}
            {activeStageLabel}
          </h2>
          <p className="mt-2 text-sm leading-6 text-muted-foreground">
            {queued ? queuedDescription : t("problemProgressBackgroundDescription")}
          </p>
          </div>
          <SmarTAIMascot variant="thinking" size="md" className="hidden sm:inline-flex" />
        </div>

        <div className="mt-6 flex items-center gap-3">
          <div
            className="relative h-2 flex-1 overflow-hidden rounded-full bg-slate-200 dark:bg-slate-700"
            role="progressbar"
            aria-label={t("problemProgressProgressLabel")}
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={percent ?? undefined}
            aria-valuetext={percent === null ? queued ? queuedLabel : t("problemProgressProcessing") : undefined}
          >
            {percent === null ? (
              <span className="absolute inset-y-0 left-0 w-1/3 animate-pulse rounded-full bg-primary" />
            ) : (
              <span
                className="block h-full rounded-full bg-primary transition-[width] duration-300"
                style={{ width: `${percent}%` }}
              />
            )}
          </div>
          <span className="w-14 shrink-0 text-right text-sm font-semibold text-primary sm:text-lg">
            {percent === null ? queued ? (locale === "zh-CN" ? "排队中" : "Queued") : t("problemProgressProcessing") : `${percent}%`}
          </span>
        </div>

        {generationTotal > 0 ? (
          <div className="mt-4 rounded-lg border border-blue-100 bg-blue-50/60 px-4 py-3 text-sm dark:border-blue-900/50 dark:bg-blue-950/20">
            <p className="font-semibold text-foreground">
              {locale === "zh-CN"
                ? `已完成 ${generationCompleted}/${generationTotal} 道大题`
                : `${generationCompleted}/${generationTotal} major questions completed`}
            </p>
            {!queued && activeQuestionLabels.length > 0 ? (
              <p className="mt-1 text-muted-foreground">
                {locale === "zh-CN" ? "正在处理：" : "In progress: "}
                {activeQuestionLabels.join(locale === "zh-CN" ? "、" : ", ")}
              </p>
            ) : null}
            {failedQuestionLabels.length > 0 ? (
              <p className="mt-1 font-medium text-danger">
                {locale === "zh-CN" ? "未完成：" : "Not completed: "}
                {failedQuestionLabels.join(locale === "zh-CN" ? "、" : ", ")}
              </p>
            ) : null}
          </div>
        ) : null}

        {!queued && <RecognitionRequestStatus progress={progress} locale={locale} stale={progressQuery.isError} />}

        <div className="mt-8 grid min-h-0 flex-1 gap-6 md:grid-cols-[210px_minmax(0,1fr)] md:gap-16">
          <ol className="grid content-start gap-3" aria-label={t("problemProgressStepsLabel")}>
            {steps.map((step) => (
              <RecognitionStepItem
                key={step.code}
                step={step}
                label={getStageLabel(step, locale, t)}
              />
            ))}
          </ol>

          <div className="relative min-h-64 min-w-0 md:min-h-0"><RecognitionActivity progress={progress} locale={locale} fill /></div>
        </div>
      </section>

      <div className="mt-[30px] flex flex-col justify-end gap-3 sm:flex-row">
        <Button
          type="button"
          variant="secondary"
          className="h-10 w-full px-6 sm:w-auto sm:min-w-[130px]"
          onClick={() => navigate(taskWorkspacePath(taskId))}
        >
          {t("problemProgressRunInBackground")}
        </Button>
        <Button
          type="button"
          variant="secondary"
          className="h-10 w-full px-6 sm:w-auto sm:min-w-[150px]"
          onClick={() => navigate(taskWorkspacePath(taskId, "/history"))}
        >
          {t("problemProgressViewTasks")}
        </Button>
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
      <NewTaskStepper currentStep={1} returnState={returnState} returnStateStep={1} />
      <div className="mx-auto mt-[45px] w-full max-w-[800px]">{children}</div>
    </div>
  );
}

function QuestionGenerationFailureSummary({
  progress,
  locale,
}: {
  progress: JobProgress | null | undefined;
  locale: string;
}) {
  if (progress?.preparation_review?.length) return <QuestionPreparationDiagnostics progress={progress} locale={locale} />;
  const completed = new Set(progress?.completed_question_ids ?? []);
  const uncertain = Object.entries(progress?.question_error_codes ?? {})
    .filter(([, code]) => code === "provider_submit_uncertain")
    .map(([id]) => id);
  const failed = [...new Set([...(progress?.failed_question_ids ?? []), ...uncertain])]
    .filter((id) => !completed.has(id));
  if (failed.length === 0) return null;
  return (
    <section className="rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm dark:border-red-900/50 dark:bg-red-950/20">
      <h3 className="font-semibold text-danger">
        {locale === "zh-CN" ? "以下大题未完成" : "Major questions not completed"}
      </h3>
      {typeof progress?.total_questions === "number" && progress.total_questions > 0 ? (
        <p className="mt-1 text-muted-foreground">
          {locale === "zh-CN"
            ? `已完成 ${completed.size}/${progress.total_questions} 道大题`
            : `${completed.size}/${progress.total_questions} major questions completed`}
        </p>
      ) : null}
      <ul className="mt-1 grid gap-1 text-muted-foreground">
        {failed.map((qId) => {
          const label = progress?.question_labels?.[qId] ?? (locale === "zh-CN" ? "未编号题目" : "Unnumbered question");
          const code = progress?.question_error_codes?.[qId];
          return (
            <li key={qId}>
              {label}{code ? ` · ${questionGenerationErrorLabel(code, locale)}` : ""}
            </li>
          );
        })}
      </ul>
    </section>
  );
}

function questionGenerationErrorLabel(code: string, locale: string) {
  const labels: Record<string, [string, string]> = {
    question_preparation_time_limit_reached: ["已达到有效处理时限", "Active processing limit reached"],
    question_preparation_wall_time_limit_reached: ["已达到总时限", "Total time limit reached"],
    provider_submit_uncertain: ["请求未返回结果", "No result received"],
    provider_timeout: ["模型响应超时", "Model response timed out"],
    provider_rate_limited: ["模型请求受限", "Model request was rate limited"],
    provider_unreachable: ["暂时无法连接模型服务", "Model service is unreachable"],
    provider_unavailable: ["模型服务暂不可用", "Model service is unavailable"],
    provider_response_invalid: ["模型返回内容不完整", "Model response was incomplete"],
    question_materials_not_generated: ["标答和评分标准未生成", "Reference answer and rubric were not generated"],
    question_rubric_review_failed: ["评分标准未通过复核", "Scoring criteria did not pass review"],
    ai_completion_failed: ["答案与评分标准生成未完成", "Answer and rubric generation did not complete"],
  };
  const label = labels[code] ?? ["生成未完成", "Generation did not complete"];
  return locale === "zh-CN" ? label[0] : label[1];
}

function RecognitionStepItem({
  step,
  label,
}: {
  step: RecognitionStep;
  label: string;
}) {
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

const UNIFIED_STAGE_SEQUENCE = [
  "validating_sources",
  "extracting_questions",
  "aligning_uploaded_materials",
  "generating_solutions",
  "aligning_rubrics",
  "preparing_programming_tests",
  "detecting_conflicts",
  "committing_question_packages",
];

const LEGACY_STAGE_SEQUENCE = [
  "source_prepared",
  "calling_recognition",
  "organizing_structure",
  "completed",
];

const STAGE_LABEL_KEYS: Record<string, MessageKey> = {
  validating_sources: "problemProgressStepValidateSources",
  extracting_questions: "problemProgressStepExtractQuestions",
  aligning_uploaded_materials: "problemProgressStepAlignMaterials",
  generating_solutions: "problemProgressStepGenerateSolutions",
  aligning_rubrics: "problemProgressStepAlignRubrics",
  preparing_programming_tests: "problemProgressStepPrepareTests",
  detecting_conflicts: "problemProgressStepDetectConflicts",
  committing_question_packages: "problemProgressStepCommitPackages",
  reading_sources: "problemProgressStepReadSources",
  reading_source: "problemProgressStepReadSources",
  recognizing_structure: "problemProgressStepModelRecognition",
  validating_questions: "problemProgressStepParseStructure",
  recognition_inspect: "problemProgressStepReadSources",
  recognition_document_batch: "problemProgressStepReadSources",
  recognition_document_complete: "problemProgressStepPrepareSource",
  recognition_locate: "problemProgressStepReadSources",
  recognition_read: "problemProgressStepOCR",
  recognition_recheck: "problemProgressStepNormalizeOCR",
  recognition_assess: "problemProgressStepNormalizeOCR",
  recognition_resume: "problemProgressStepPrepareSource",
  recognition_restore: "problemProgressStepPrepareSource",
  recognition_cache_lookup: "problemProgressStepPrepareSource",
  recognition_persist: "problemProgressStepSaveResults",
  detecting_scanned_content: "problemProgressStepDetectScans",
  recognizing_with_ocr: "problemProgressStepOCR",
  normalizing_ocr_output: "problemProgressStepNormalizeOCR",
  source_prepared: "problemProgressStepPrepareSource",
  calling_recognition: "problemProgressStepModelRecognition",
  organizing_structure: "problemProgressStepParseStructure",
  completed: "problemProgressStepSaveResults",
};

function getRecognitionSteps(progress: JobProgress | null): RecognitionStep[] {
  const backendSequence = (progress?.stage_sequence ?? []).filter(Boolean);
  const currentStep = progress?.current_step ?? null;
  const sequence = backendSequence.length
    ? backendSequence
    : currentStep && LEGACY_STAGE_SEQUENCE.includes(currentStep)
      ? LEGACY_STAGE_SEQUENCE
      : UNIFIED_STAGE_SEQUENCE;
  const completed = Math.max(
    0,
    Math.min(sequence.length, progress?.completed_steps ?? 0),
  );
  const currentIndex = currentStep ? sequence.indexOf(currentStep) : -1;
  const fallbackActiveIndex = Math.min(completed, sequence.length - 1);

  return sequence.map((code, index) => ({
    code,
    labelKey: STAGE_LABEL_KEYS[code],
    state: progress?.phase === "done" || index < completed
      ? "done"
      : index === currentIndex || (currentIndex < 0 && index === fallbackActiveIndex)
        ? "active"
        : "pending",
  }));
}

function getStageLabel(
  step: RecognitionStep,
  locale: string,
  t: (key: MessageKey) => string,
) {
  if (step.labelKey) return t(step.labelKey);
  return locale === "zh-CN" ? "正在处理" : "Processing";
}
