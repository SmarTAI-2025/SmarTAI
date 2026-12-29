import { CollectionSetup } from "@/components/tasks/CollectionSetup";
import { useSearchParams } from "react-router-dom";
import { checkClassZip, CLASS_ZIP_UPLOAD_LIMIT } from "@/lib/classZip";
import { enabledStageProviders } from "@/lib/modelPresentation";
import { userFacingError } from "@/lib/taskActionGuards";
import { hasUnstartedSubmissions, submissionRequiresReupload } from "@/lib/submissionSourceOutcomes";
import { ManualReviewButton } from "@/components/tasks/ManualReviewButton";
import { DemoSourceUpload } from "@/components/tasks/DemoSourceUpload";
import { useFrontierWorkspace } from "@/lib/frontierContext";
import { taskInputVersion } from "@/lib/editorVersions";
import { FileUp, LoaderCircle } from "lucide-react";
import { SubmissionSourceOutcomePanel } from "@/components/tasks/SubmissionSourceOutcomePanel";
import {
  useEffect,
  useRef,
  useState,
  type ChangeEvent,
  type DragEvent,
} from "react";
import { Link, Navigate, useNavigate, useParams } from "react-router-dom";
import { toast } from "sonner";
import { getAPIErrorCode, normalizeAPIError } from "@/api/client";
import { useDraftOwner } from "@/hooks/useDraftProtection";
import { TeacherUploadSession, UnconfirmedUpload, UploadSessionChanged, type UploadPhase } from "@/api/submissionTransfer";
import { useWorkflowInput, type SubmissionInput } from "@/api/workflowInputs";
import { useParseSubmissions, useStageProviders, useTask } from "@/api/hooks";
import { ImageRecognitionRecovery, needsImageRecovery, useImageRecoveryReturn } from "@/components/models/ImageRecognitionRecovery";
import { StageProviderSelect } from "@/components/models/StageProviderSelect";
import { NewTaskStepper } from "@/components/new-task/NewTaskStepper";
import { RecoverableActionState } from "@/components/ui/RecoverableActionState";
import { usePageDraft } from "@/hooks/usePageDraft";
import { submissionDraftFromInput, submissionDraftCodec } from "@/lib/taskPageDrafts";
import { classifyRecoverableError } from "@/lib/taskActionGuards";
import { useI18n } from "@/i18n/I18nProvider";
import type { MessageKey } from "@/i18n/messages";
import { cn } from "@/lib/cn";
import { getTaskDestination, hasTaskReachedStep } from "@/lib/taskFlow";
import type { SubmissionIdentityMode } from "@/types";

const ARCHIVE_SUFFIXES = [".zip", ".rar", ".7z", ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2"] as const;
export const SUBMISSION_SUFFIXES = [
  ...ARCHIVE_SUFFIXES,
  ".txt", ".md", ".markdown", ".docx", ".pdf", ".jpg", ".jpeg", ".png",
  ".bmp", ".tif", ".tiff", ".webp", ".py", ".c", ".cc", ".cpp",
] as const;
const ANSWER_LIMIT = 20 * 1024 * 1024;
const ROSTER_LIMIT = 5 * 1024 * 1024;
const OTHER_ARCHIVE_LIMIT = 100 * 1024 * 1024;
const ROSTER_SUFFIXES = [".csv", ".tsv", ".txt"] as const;

const IDENTITY_OPTIONS: Array<{ mode: SubmissionIdentityMode; label: MessageKey }> = [
  { mode: "filename", label: "submissionUploadIdentityFilename" },
  { mode: "roster", label: "submissionUploadIdentityRoster" },
  { mode: "manual_review", label: "submissionUploadIdentityManual" },
];

export function AddSubmissionsPage() {
  const frontier = useFrontierWorkspace();
  const { taskId } = useParams();
  return frontier ? <DemoSourceUpload key={taskId} stage="submissions" /> : <AddSubmissionsLoader key={taskId} />;
}

function AddSubmissionsLoader() {
  const { taskId } = useParams();
  const { locale } = useI18n();
  const [params] = useSearchParams();
  const hydrated = useRef(false);
  const taskQuery = useTask(taskId, { refetchOnMount: "always" });
  const inputQuery = useWorkflowInput(taskId, "submissions", Boolean(taskQuery.data?.parse_job_id));
  // Loading the newly submitted input must not unmount the active start handler.
  if (!hydrated.current) {
    if (taskQuery.isLoading || (taskQuery.isFetching && !taskQuery.isFetchedAfterMount) || inputQuery.isLoading || (inputQuery.isFetching && !inputQuery.isFetchedAfterMount)) return <div role="status"><LoaderCircle className="animate-spin" /></div>;
    if (inputQuery.isError) return <RecoverableActionState locale={locale} info={classifyRecoverableError(inputQuery.error, { locale })} workflowRecovery={{ retry: { label: locale === "zh-CN" ? "重新读取配置" : "Reload settings", onClick: () => void inputQuery.refetch() }, configurationHref: `/tasks/${taskId}/edit` }} />;
    hydrated.current = true;
  }
  const task = taskQuery.data;
  if (task && hasTaskReachedStep(task, 3) && (task.collection ||
      (!task.parse_job_id && !task.student_count && !task.grading_job_id && params.get("mode") !== "teacher"))) {
    return <CollectionSetup task={task} student={params.get("mode") === "student"} />;
  }
  return <AddSubmissionsForm key={taskId} taskQuery={taskQuery} submittedInput={inputQuery.data?.input} />;
}

function AddSubmissionsForm({ taskQuery, submittedInput }: { taskQuery: ReturnType<typeof useTask>; submittedInput?: SubmissionInput | null }) {
  const { taskId } = useParams();
  const navigate = useNavigate();
  const { t, locale } = useI18n();
  const expertsQuery = useStageProviders();
  // Let the upload report offline errors immediately. A paused mutation
  // would otherwise send the entire form automatically on reconnect.
  const parseSubmissions = useParseSubmissions("always");

  const rosterInputRef = useRef<HTMLInputElement>(null);
  const submissionChooseRef = useRef<HTMLDivElement>(null);
  const rosterChooseRef = useRef<HTMLButtonElement>(null);
  const byokLinkRef = useRef<HTMLAnchorElement>(null);

  const draft = usePageDraft(`submissions:${taskId}`, () => submissionDraftFromInput(submittedInput), submissionDraftCodec, taskInputVersion(taskQuery.data, "submissions"), undefined, parseSubmissions.isPending);
  const submitting = useRef(false);
  const selectionVersion = useRef(0);
  const checking = useRef(false);
  const [checkingZip, setCheckingZip] = useState(false);
  const owner = useDraftOwner();
  const [session] = useState(() => new TeacherUploadSession(owner));
  const [sessionChanged, setSessionChanged] = useState(false);
  const activeUpload = useRef<AbortController | null>(null);
  const [phase, setPhase] = useState<UploadPhase | null>(null);
  const [pendingReceipt, setPendingReceipt] = useState<{ input: typeof draft.value; error: UnconfirmedUpload } | null>(null);
  const previous = pendingReceipt?.input === draft.value ? pendingReceipt.error : undefined;
  useEffect(() => {
    // Release the previous File objects as soon as the teacher changes inputs.
    if (pendingReceipt && !previous) setPendingReceipt(null);
  }, [pendingReceipt, previous]);
  useEffect(() => () => {
    selectionVersion.current++;
    activeUpload.current?.abort();
  }, []);
  const [selectedFile, setSelectedFile] = draft.field("selectedFile");
  const [rosterFile, setRosterFile] = draft.field("rosterFile");
  const [identityMode, setIdentityMode] = draft.field("identityMode");
  const [recognitionProviderId, setRecognitionProviderId] = draft.field("recognitionProviderId");
  useImageRecoveryReturn(draft.protection.loaded, setRecognitionProviderId);

  const [uploadPercent, setUploadPercent] = useState(0);
  const [formError, setFormError] = useState<string | null>(null);
  const [failure, setFailure] = useState<{ input: typeof draft.value; error: unknown } | null>(null);
  const sameFile = failure && failure.input.selectedFile === selectedFile && failure.input.storedFileId === draft.value.storedFileId;
  const recognitionError = failure && (failure.input === draft.value ||
    (sameFile && failure.input.recognitionProviderId === recognitionProviderId && needsImageRecovery(failure.error)))
    ? failure.error : null;
  const [needsModel, setNeedsModel] = useState(false);
  const [missingUpload, setMissingUpload] = useState<"submission" | "roster" | null>(null);

  const task = taskQuery.data;
  // Request diagnostics belong to the submitted form. An unusable original
  // still requires replacement after a model, identity or roster change.
  const usingOriginal = !selectedFile && (!draft.value.storedFileId || draft.value.storedFileId === submittedInput?.stored_file_id);
  const originalError = !selectedFile && sameFile ? submissionErrorCode(failure.error) : null;
  const requiresReupload = (usingOriginal && !hasUnstartedSubmissions(task) && submissionRequiresReupload(task?.submission_sources))
    || originalError === "submission_retry_requires_reupload";
  const reuploadMessage = userFacingError("submission_retry_requires_reupload", locale);
  const enabledExperts = enabledStageProviders(expertsQuery.data, "recognition");
  const hasExistingSubmissions = Boolean(
    task?.submission_file_name
      || task?.student_count,
  );
  const needsReplacementConfirmation = Boolean(
    task?.submission_file_name || task?.student_count,
  );
  const isRecognitionRunning = task?.status === "parsing_submissions";
  const isWorkflowBusy = task?.status === "extracting_problems" || task?.status === "grading";
  const originalUnavailable = originalError === "submission_retry_source_unavailable"
    || (usingOriginal && task?.error === "submission_retry_source_unavailable");
  const hasStoredFile = Boolean(draft.value.storedFileId) && !originalUnavailable;
  const hasSavedRoster = Boolean(draft.value.savedRosterJobId && draft.value.savedRosterCount);
  const canRetryOriginal = Boolean(
    (task?.status === "error" || task?.status === "submissions_paused")
      && task.last_failed_job_id
      && task.pending_submission_file_name
      && !originalUnavailable
      && submittedInput?.available !== false
      && usingOriginal,
  );
  const needsRosterUpload = identityMode === "roster" && !rosterFile && !hasSavedRoster;
  const showRosterError = needsRosterUpload && (missingUpload === "roster" || Boolean(draft.value.rosterFileName));

  useEffect(() => {
    // Draft restore/reset can change the mode or supply a roster without a click.
    if (!needsRosterUpload) {
      setMissingUpload((current) => current === "roster" ? null : current);
    }
  }, [needsRosterUpload]);

  const retryLabel = localText(locale, "重新识别全部作答", "Recognize All Submissions Again");
  const [applyingModel, setApplyingModel] = useState(false);
  const isPending = applyingModel || parseSubmissions.isPending || phase !== null;
  const progressLabel = phase === "checking" ? localText(locale, "正在核对收件…", "Checking receipt…")
    : phase === "waiting" ? localText(locale, "已发送，等待确认…", "Sent, awaiting reply…")
    : phase === "uploading" ? localText(locale, `正在上传 ${uploadPercent}%`, `Uploading ${uploadPercent}%`)
    : phase === "preparing" ? localText(locale, "准备上传…", "Preparing upload…")
    : localText(locale, "正在提交…", "Submitting…");
  const missingSubmissionMessage = localText(locale,
    draft.value.selectedFileName ? `“${draft.value.selectedFileName}” 当前没有可用文件，请重新选择作答文件。其他设置已保留。` : "尚未选择作答文件，请先选择文件。",
    draft.value.selectedFileName ? `“${draft.value.selectedFileName}” is unavailable. Reselect the submission file; other settings are preserved.` : "No submission file is selected. Choose a file first.");
  const missingRosterMessage = localText(locale,
    draft.value.rosterFileName ? `“${draft.value.rosterFileName}” 当前没有可用名单，请重新选择名单文件。` : "尚未选择学生名单，请先选择名单文件。",
    draft.value.rosterFileName ? `“${draft.value.rosterFileName}” is unavailable. Reselect the roster file.` : "No roster is selected. Choose a roster file first.");
  const receiptMessage = previous?.action === "check"
    ? localText(locale, "暂时无法核对服务器是否收到文件。选择已保留，请稍后核对收件。", "We couldn't check the upload. Your selection is kept. Check again shortly.")
    : previous ? localText(locale, "尚未查到本次收件记录。重新上传前会再核对一次。", "No receipt found yet. We'll check again before uploading.")
    : null;
  const actionError = sessionChanged
    ? localText(locale, "无法确认仍是原账号。请确认登录账号后刷新页面，查看任务状态再决定是否重传。", "We couldn't verify the same account. Check your login and refresh to review the task before uploading again.")
    : formError ?? (phase ? null : receiptMessage) ?? (showRosterError ? missingRosterMessage : null);
  const visibleFileName = selectedFile?.name ?? (
    hasStoredFile ? draft.value.selectedFileName : canRetryOriginal ? task?.pending_submission_file_name ?? null : null
  );

  useEffect(() => {
    if (expertsQuery.isLoading || expertsQuery.isError) return;
    const enabled = enabledStageProviders(expertsQuery.data, "recognition");
    const defaultProvider = task?.submission_recognition_provider_id
      ?? enabled.find((expert) => expert.is_default)?.provider_id
      ?? enabled[0]?.provider_id
      ?? "";
    draft.adoptDefault("recognitionProviderId", defaultProvider);
  }, [draft.protection.loaded, expertsQuery.data, expertsQuery.isError, expertsQuery.isLoading, task?.submission_recognition_provider_id]);

  const rosterSizeError = localText(locale, "名单超过 5 MiB，请精简名单后重新选择。", "The roster exceeds 5 MiB. Reduce its size and select it again.");
  const sourceFileError = identityMode === "roster" && rosterFile && rosterFile.size > ROSTER_LIMIT
    ? rosterSizeError
    : selectedFile
    ? submissionFileError(selectedFile)
    : visibleFileName && !hasSuffix(visibleFileName, SUBMISSION_SUFFIXES)
      ? t("submissionUploadUnsupported")
      : null;
  const uploadDisabledReason = sourceFileError
    ? sourceFileError
    : isRecognitionRunning
    ? null
    : taskQuery.isLoading
      ? t("submissionUploadTaskLoading")
      : taskQuery.isError || !task
        ? t("submissionUploadTaskUnavailable")
        : isWorkflowBusy
          ? task.status === "grading"
            ? t("submissionUploadGradingLocked")
            : t("submissionUploadBusy")
          : requiresReupload
            ? reuploadMessage
          : !enabledExperts.some((expert) => expert.provider_id === recognitionProviderId)
            ? localText(locale, "需要先添加或选择一个已启用模型。", "Add or select an enabled model first.")
          : !selectedFile && !hasStoredFile && !canRetryOriginal
            ? missingSubmissionMessage
            : needsRosterUpload
              ? missingRosterMessage
              : null;

  function submissionFileError(file: File): string | null {
    if (!hasSuffix(file.name, SUBMISSION_SUFFIXES)) {
      return t("submissionUploadUnsupported");
    }
    if (file.size === 0) {
      return localText(locale, "所选作答文件为空（0 字节），请打开文件确认有内容后重新上传。", "The selected submission is empty (0 bytes). Check that it contains content before uploading again.");
    }
    if (file.name.toLowerCase().endsWith(".zip")) {
      return file.size > CLASS_ZIP_UPLOAD_LIMIT ? localText(locale, "ZIP 压缩后超过 150 MiB，请拆分后重新选择。", "The ZIP exceeds 150 MiB compressed. Split it into smaller files.") : null;
    }
    if (!hasSuffix(file.name, ARCHIVE_SUFFIXES)) {
      return file.size > ANSWER_LIMIT ? localText(locale, "单份作答超过 20 MiB，请减小文件后重新选择。", "Each answer file can be up to 20 MiB. Reduce the file size and select it again.") : null;
    }
    if (file.size > OTHER_ARCHIVE_LIMIT) {
      return localText(locale, "所选作答文件超过 100 MiB 上传上限。请拆分或压缩后重新选择。", "The selected submission exceeds the 100 MiB upload limit. Split or compress it before selecting it again.");
    }
    return null;
  }

  async function selectSubmission(file: File | undefined) {
    if (!file || isPending) return;
    const version = ++selectionVersion.current;
    checking.current = false;
    setCheckingZip(false);
    const error = submissionFileError(file);
    if (error) {
      setFormError(error);
      return;
    }
    if (file.name.toLowerCase().endsWith(".zip") && file.size >= 22) {
      checking.current = true;
      setCheckingZip(true);
      let issue;
      try {
        issue = await checkClassZip(file);
      } catch {
        // The server repeats the directory check for formats or files the browser cannot read.
      }
      if (version !== selectionVersion.current) return;
      checking.current = false;
      setCheckingZip(false);
      if (issue) {
        const error = issue === "size" ? localText(locale, "ZIP 内文件合计超过 200 MiB，请拆分后重新选择。", "The files in this ZIP exceed 200 MiB in total. Split it before uploading.")
          : issue === "count" ? localText(locale, "ZIP 内超过 500 个文件，请拆分后重新选择。", "This ZIP contains more than 500 files. Split it before uploading.")
          : localText(locale, "ZIP 文件目录过大，请简化目录或拆分后重新选择。", "This ZIP directory is too large. Simplify it or split the archive.");
        setFormError(error);
        return;
      }
    }
    setSelectedFile(file);
    setFailure(null);
    setUploadPercent(0);
    setFormError(null);
    setNeedsModel(false);
    setMissingUpload(null);
  }

  function selectRoster(file: File | undefined) {
    if (!file || isPending) return;
    if (!hasSuffix(file.name, ROSTER_SUFFIXES)) {
      setFormError(t("submissionUploadErrorRoster"));
      return;
    }
    if (file.size === 0) {
      setFormError(localText(locale, "所选名单文件为空（0 字节），请填写学生名单后重新上传。", "The selected roster is empty (0 bytes). Add student records before uploading again."));
      return;
    }
    if (file.size > ROSTER_LIMIT) {
      setFormError(rosterSizeError);
      return;
    }
    setRosterFile(file);
    setFormError(null);
    setNeedsModel(false);
    setMissingUpload(null);
  }


  function handleRosterInput(event: ChangeEvent<HTMLInputElement>) {
    selectRoster(event.target.files?.[0]);
    event.target.value = "";
  }


  async function handleStart() {
    if (checking.current || submitting.current || isPending || sessionChanged) return;
    setFormError(null);
    setNeedsModel(false);
    setMissingUpload(null);
    if (!taskId) {
      setFormError(t("submissionUploadTaskUnavailable"));
      return;
    }
    if (!previous && isRecognitionRunning && !selectedFile) {
      navigate(`/tasks/${taskId}/submissions/progress`);
      return;
    }
    if (!previous && uploadDisabledReason) {
      // Keep roster validation tied to the current input, not a stale message.
      setFormError(uploadDisabledReason === missingRosterMessage ? null : uploadDisabledReason);
      window.alert(uploadDisabledReason);
      if (!recognitionProviderId) {
        setNeedsModel(true);
        window.requestAnimationFrame(() => focusUploadControl(byokLinkRef.current));
      } else if (requiresReupload || (!selectedFile && !hasStoredFile && !canRetryOriginal)) {
        setMissingUpload("submission");
        focusUploadControl(submissionChooseRef.current);
      } else if (needsRosterUpload) {
        setMissingUpload("roster");
        focusUploadControl(rosterChooseRef.current);
      }
      return;
    }
    const replaceConfirmed = needsReplacementConfirmation && !canRetryOriginal
      ? Boolean(previous) || window.confirm(t("submissionUploadReplaceConfirm"))
      : false;
    if (needsReplacementConfirmation && !canRetryOriginal && !replaceConfirmed) return;
    const submissionUncertain = task?.error === "provider_submit_uncertain" || getAPIErrorCode(recognitionError) === "provider_submit_uncertain";
    // Match the progress page: restarting an explicitly stopped run acknowledges
    // that its unfinished request may be submitted again.
    const acknowledgeRestart = submissionUncertain || task?.status === "submissions_paused" || task?.error === "operation_cancelled";
    submitting.current = true;
    const controller = new AbortController();
    activeUpload.current = controller;
    const current = () => activeUpload.current === controller && !controller.signal.aborted
      && draft.protection.isCurrent();
    setUploadPercent(0);
    setFailure(null);
    try {
      const response = await parseSubmissions.mutateAsync({
        taskId,
        file: selectedFile,
        storedFileId: draft.value.storedFileId,
        reuseInputFromJobId: canRetryOriginal && !hasStoredFile ? task?.last_failed_job_id : null,
        reuseRosterFromJobId: identityMode === "roster" ? draft.value.savedRosterJobId : null,
        expectedWorkflowRevision: task?.workflow_revision,
        ...(acknowledgeRestart ? { acknowledgePossibleDuplicateCall: true } : {}),
        identityMode,
        rosterFile: identityMode === "roster" ? rosterFile : null,
        recognitionProviderId,
        replaceConfirmed: replaceConfirmed || (canRetryOriginal && Boolean(task?.student_count)),
        transfer: {
          signal: controller.signal, previous, session,
          onPhase: next => { if (current()) setPhase(next); },
        },
        onProgress: percent => { if (current()) setUploadPercent(percent); },
      });
      await session.confirm(controller.signal);
      if (!current()) return;
      await draft.clear();
      await session.confirm(controller.signal);
      if (!current()) return;
      if (response.status === "already_done") {
        toast.info(t("submissionUploadViewProgress"));
        navigate(`/tasks/${taskId}/submissions`);
      } else {
        toast.success(t("submissionUploadStarted"));
        navigate(`/tasks/${taskId}/submissions/progress`);
      }
    } catch (error) {
      if (!current()) return;
      if (error instanceof UploadSessionChanged) {
        setSessionChanged(true);
        return;
      }
      if (error instanceof UnconfirmedUpload) {
        setPendingReceipt({ input: draft.value, error });
        return;
      }
      setPendingReceipt(null);
      setFailure({ input: draft.value, error });
      setNeedsModel([
        "no_provider_configured",
        "recognition_provider_not_enabled",
      ].includes(submissionErrorCode(error)));
      setFormError(localizeSubmissionError(error, t, locale));
    } finally {
      activeUpload.current = null;
      setPhase(null);
      submitting.current = false;
    }
  }

  const identityHelp = identityMode === "roster"
    ? t("submissionUploadRosterHelp")
    : identityMode === "manual_review"
      ? t("submissionUploadManualHelp")
      : t("submissionUploadFilenameHelp");

  if (taskQuery.isSuccess && taskId && task && !hasTaskReachedStep(task, 3)) {
    return <Navigate replace to={getTaskDestination(task)} />;
  }

  return (
    <SubmissionUploadLayout title={t("submissionUploadTitle")}>
        {usingOriginal && task?.submission_sources?.some(source => source.status === "failed" || source.status === "processing") ? <SubmissionSourceOutcomePanel sources={task.submission_sources} locale={locale} className="mb-6" /> : null}
        {!selectedFile && !hasStoredFile && draft.value.selectedFileName && !canRetryOriginal ? <p role="alert" className="mb-4 text-sm text-warning">{missingSubmissionMessage}</p> : null}
        {hasStoredFile && !selectedFile ? <p role="status" className="mb-4 text-sm text-muted-foreground">{requiresReupload ? reuploadMessage : localText(locale, "原文件与设置已恢复，可直接重试。", "Your file and settings are restored. You can retry.")}</p> : null}
        <SubmissionFilePicker selectedFile={selectedFile} visibleFileName={visibleFileName} selectSubmission={selectSubmission}
          submissionChooseRef={submissionChooseRef} isPending={isPending} checkingZip={checkingZip}
          missingUpload={missingUpload} missingSubmissionMessage={missingSubmissionMessage}
          canRetryOriginal={canRetryOriginal} hasStoredFile={hasStoredFile} requiresReupload={requiresReupload}
          phase={phase} uploadPercent={uploadPercent} enabledExperts={enabledExperts} recognitionProviderId={recognitionProviderId}
          setApplyingModel={setApplyingModel} modelDisabled={parseSubmissions.isPending || phase !== null || expertsQuery.isLoading}
          setRecognitionProviderId={(id) => {
            if (id !== recognitionProviderId && needsImageRecovery(failure?.error)) setFailure(null);
            setRecognitionProviderId(id);
            setFormError(null);
            setNeedsModel(false);
          }} />

        <section className="mt-10 flex min-h-[145px] flex-col rounded-[10px] border bg-card px-[29px] pb-5 pt-[27px] sm:h-[145px]">
          <h2 className="text-[18px] font-bold leading-[22px] text-foreground">
            {t("submissionUploadIdentityTitle")}
          </h2>
          <div className="mt-[18px] flex flex-wrap gap-3 sm:gap-5" role="radiogroup" aria-label={t("submissionUploadIdentityTitle")}>
            {IDENTITY_OPTIONS.map((option) => (
              <button
                key={option.mode}
                type="button"
                role="radio"
                aria-checked={identityMode === option.mode}
                disabled={isPending}
                onClick={() => {
                  setIdentityMode(option.mode);
                  setFormError(null);
                  setNeedsModel(false);
                }}
                className={cn(
                  "inline-flex h-7 items-center justify-center rounded-full px-3 text-[12px] font-semibold outline-none transition-colors focus-visible:ring-2 focus-visible:ring-ring",
                  option.mode === "filename" ? "min-w-[150px]" : "min-w-[100px]",
                  identityMode === option.mode
                    ? "bg-primary/[0.14] text-primary"
                    : "bg-muted/60 text-muted-foreground hover:text-foreground",
                )}
              >
                {t(option.label)}
              </button>
            ))}
          </div>
          <div className="mt-auto flex min-w-0 flex-col gap-1.5 pt-3 text-[13px] leading-5 text-muted-foreground sm:flex-row sm:items-center sm:justify-between sm:gap-4 sm:pt-2">
            <p className="min-w-0 truncate" title={identityHelp}>
              {identityMode === "filename" && selectedFile
                ? `${t("submissionUploadPreviewPrefix")}${isSubmissionArchive(selectedFile.name)
                  ? t("submissionUploadArchivePreview")
                  : filenameIdentityPreview(selectedFile.name)}`
                : identityHelp}
            </p>
            {identityMode === "roster" ? (
              <div className="flex shrink-0 items-center gap-2">
                <span className="max-w-[180px] truncate text-[12px]" title={rosterFile?.name}>
                  {rosterFile?.name ?? (hasSavedRoster ? `${draft.value.rosterFileName} (${draft.value.savedRosterCount})` : t("submissionUploadRosterFormats"))}
                </span>
                <input
                  ref={rosterInputRef}
                  type="file"
                  className="hidden"
                  accept={ROSTER_SUFFIXES.join(",")}
                  disabled={isPending}
                  onChange={handleRosterInput}
                />
                <button
                  ref={rosterChooseRef}
                  type="button"
                  aria-describedby={showRosterError ? "submission-roster-required" : undefined}
                  className="inline-flex h-7 items-center rounded-[6px] border bg-card px-2.5 text-[12px] font-semibold text-foreground hover:bg-muted"
                  onClick={() => rosterInputRef.current?.click()}
                >
                  {rosterFile || hasSavedRoster ? t("submissionUploadRosterReplace") : t("submissionUploadRosterChoose")}
                </button>
              </div>
            ) : null}
          </div>
          {identityMode === "roster" && (rosterFile || hasSavedRoster) ? <p role="status" className="mt-2 text-xs text-muted-foreground">{localText(locale, "名单已就绪。", "The roster is ready.")}</p> : null}
          {showRosterError ? <p id="submission-roster-required" role="alert" className="mt-2 text-sm text-danger">{missingRosterMessage}</p> : null}
        </section>

        <SubmissionUploadAction
          message={<>
            {actionError ? (
              <p id="submission-upload-action-message" role="alert" className="text-danger">
                {actionError}
                {needsModel && taskId ? (
                  <Link
                    ref={byokLinkRef}
                    to={`/settings/byok?returnTo=${encodeURIComponent(`/tasks/${taskId}/submissions/upload`)}`}
                    className="ml-2 font-semibold text-primary underline underline-offset-2"
                  >
                    {t("submissionUploadConfigureModels")}
                  </Link>
                ) : null}
              </p>
            ) : uploadDisabledReason ? (
              <p id="submission-upload-action-message" className="text-muted-foreground">{uploadDisabledReason}</p>
            ) : hasExistingSubmissions ? (
              <p id="submission-upload-action-message" className="text-muted-foreground">
                {t("submissionUploadExisting")} {" "}
                <Link to="/tasks/new" className="font-semibold text-primary underline-offset-2 hover:underline">
                  {t("submissionUploadCreateSeparateTask")}
                </Link>
              </p>
            ) : null}
          </>}
            disabled={sessionChanged || checkingZip || isPending || (requiresReupload && !previous)}
            title={uploadDisabledReason ?? undefined}
            aria-describedby={actionError || hasExistingSubmissions || uploadDisabledReason ? "submission-upload-action-message" : undefined}
            onClick={() => void handleStart()}
          >
            {isPending || checkingZip ? (
              <><LoaderCircle aria-hidden="true" className="mr-2 h-4 w-4 animate-spin" />{checkingZip ? localText(locale, "正在检查 ZIP…", "Checking ZIP…") : progressLabel}</>
            ) : previous?.action === "check" ? localText(locale, "核对收件", "Check receipt")
              : previous ? localText(locale, "重新上传", "Upload again")
              : isRecognitionRunning && !selectedFile
              ? t("submissionUploadViewProgress")
              : canRetryOriginal
                ? retryLabel
              : hasExistingSubmissions
                ? t("submissionUploadOverwriteStart")
                : t("submissionUploadStart")}
        </SubmissionUploadAction>
        <ImageRecognitionRecovery error={recognitionError ?? (canRetryOriginal ? task?.error : undefined)} expert={enabledExperts.find(e => e.provider_id === recognitionProviderId)} returnTo={`/tasks/${taskId}/submissions/upload`} controller={draft.protection.controller} isCurrent={draft.protection.isCurrent} locale={locale} />
        <ManualReviewButton taskId={taskId} task={taskQuery.data} stage="submissions" />
        {recognitionError ? <RecoverableActionState usageContext={{ providerIds: [recognitionProviderId], providers: expertsQuery.data ?? [] }} info={classifyRecoverableError(recognitionError, { locale, taskId, returnTo: `/tasks/${taskId}/submissions/upload` })} locale={locale} compact className="mt-4" workflowRecovery={{ retry: { label: retryLabel, onClick: () => void handleStart(), busy: isPending }, configurationHref: `/tasks/${taskId}/submissions/upload` }} /> : null}
    </SubmissionUploadLayout>
  );
}

export function SubmissionUploadLayout({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <div className="w-full max-w-[1300px]">
      <h1 className="text-[30px] font-bold leading-9 tracking-[-0.02em] text-foreground">{title}</h1>

      <NewTaskStepper currentStep={3} />
      <div data-draft-width="900" className="mx-auto mt-[45px] w-full max-w-[900px]">
        {children}
      </div>
    </div>
  );
}

export function SubmissionFilePicker({
  selectedFile, visibleFileName = selectedFile?.name, selectSubmission, submissionChooseRef, isPending, originalOnly,
  checkingZip, missingUpload, missingSubmissionMessage, canRetryOriginal, hasStoredFile, requiresReupload,
  phase, uploadPercent, contract, enabledExperts, recognitionProviderId, setRecognitionProviderId, setApplyingModel, modelDisabled,
}: {
  selectedFile?: File | null; visibleFileName?: string | null; selectSubmission: (file?: File) => void; originalOnly?: boolean;
  submissionChooseRef?: React.RefObject<HTMLDivElement | null>; isPending: boolean; checkingZip?: boolean;
  missingUpload?: string | null; missingSubmissionMessage?: string; canRetryOriginal?: boolean;
  hasStoredFile?: boolean; requiresReupload?: boolean; phase?: UploadPhase | null; uploadPercent?: number;
  contract?: React.ReactNode; enabledExperts: React.ComponentProps<typeof StageProviderSelect>["experts"];
  recognitionProviderId: string; setRecognitionProviderId: (id: string) => void;
  setApplyingModel: (pending: boolean) => void; modelDisabled: boolean;
}) {
  const { t, locale } = useI18n();
  const submissionInputRef = useRef<HTMLInputElement>(null);
  const [isDragging, setIsDragging] = useState(false);
  function handleSubmissionInput(event: ChangeEvent<HTMLInputElement>) {
    selectSubmission(event.target.files?.[0]);
    event.target.value = "";
  }
  function handleDrop(event: DragEvent<HTMLDivElement>) {
    event.preventDefault();
    setIsDragging(false);
    selectSubmission(event.dataTransfer.files?.[0]);
  }

  return <>
        {!originalOnly && <div
          ref={submissionChooseRef}
          className={cn(
            "flex h-[230px] cursor-pointer flex-col items-center justify-center rounded-[12px] border bg-card px-6 text-center outline-none transition-colors focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2",
            isDragging ? "border-primary bg-primary/[0.03]" : "border-primary",
            isPending && "cursor-wait opacity-70",
          )}
          role="button"
          tabIndex={0}
          aria-label={t("submissionUploadChoose")}
          aria-describedby={missingUpload === "submission" ? "submission-file-required" : undefined}
          onClick={() => submissionInputRef.current?.click()}
          onKeyDown={(event) => {
            if (event.key === "Enter" || event.key === " ") {
              event.preventDefault();
              submissionInputRef.current?.click();
            }
          }}
          onDragEnter={(event) => {
            event.preventDefault();
            setIsDragging(true);
          }}
          onDragOver={(event) => event.preventDefault()}
          onDragLeave={() => setIsDragging(false)}
          onDrop={handleDrop}
        >
          <input
            ref={submissionInputRef}
            type="file"
            className="hidden"
            accept={SUBMISSION_SUFFIXES.join(",")}
            disabled={isPending}
            onChange={handleSubmissionInput}
          />
          <span className="inline-flex h-14 w-14 items-center justify-center rounded-full bg-primary/[0.14] text-primary">
            <FileUp aria-hidden="true" className="h-6 w-6" />
          </span>
          <p className="mt-[14px] text-[18px] font-semibold leading-[22px] text-foreground">
            {visibleFileName ?? t("submissionUploadDropTitle")}
          </p>
          <p className="mt-2 text-[13px] leading-5 text-muted-foreground">
            {checkingZip ? localText(locale, "正在检查 ZIP 内的文件数量和大小…", "Checking the ZIP file count and size…") : selectedFile
              ? `${formatFileSize(selectedFile.size)} · ${localText(locale, "文件已就绪", "File ready")} · ${t("submissionUploadOcrLimit")}`
              : canRetryOriginal || hasStoredFile
                ? requiresReupload ? localText(locale, "原文件已保留，请修正文件后重新上传。", "The original file is saved. Correct the files and upload again.")
                  : localText(locale, "原文件已保留，无需重新选择。", "The original file is saved. No need to select it again.")
              : t("submissionUploadFormats")}
          </p>
          <span className="mt-[17px] inline-flex h-10 min-w-[130px] items-center justify-center rounded-[8px] border bg-card px-4 text-[14px] font-semibold text-foreground">
            {visibleFileName ? t("submissionUploadReplace") : t("submissionUploadChoose")}
          </span>
          {phase === "uploading" || phase === "waiting" ? (
            <div className="mt-3 h-1 w-[min(300px,70%)] overflow-hidden rounded-full bg-muted" aria-label={`${uploadPercent}%`}>
              <div className="h-full rounded-full bg-primary transition-[width]" style={{ width: `${uploadPercent}%` }} />
            </div>
          ) : null}
        </div>}
        {missingUpload === "submission" ? <p id="submission-file-required" role="alert" className="mt-2 text-sm text-danger">{missingSubmissionMessage}</p> : null}

        <p className="mt-3 rounded-[8px] border border-blue-200 bg-blue-50/60 px-4 py-3 text-[12px] leading-5 text-blue-900 dark:border-blue-900 dark:bg-blue-950/20 dark:text-blue-100">
          {contract ?? t("submissionUploadFileContract")}
        </p>

        <StageProviderSelect
          onApplyingChange={setApplyingModel}
          allowByok
          id="submission-recognition-provider"
          label={localText(locale, "作答识别模型", "Submission recognition model")}
          hint={localText(
            locale,
            "可直接开始识别。图片与扫描件需要模型支持图片输入。",
            "You can start recognition directly. Images and scans need image input support.",
          )}
          experts={enabledExperts}
          value={recognitionProviderId}
          disabled={modelDisabled}
          locale={locale}
          onChange={setRecognitionProviderId}
          className="mt-5"
        />
  </>;
}

export function SubmissionUploadAction({ message, children, ...props }: React.ButtonHTMLAttributes<HTMLButtonElement> & { message: React.ReactNode }) {
  return (
        <div className="mt-[31px] flex min-h-10 flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div className="min-w-0 text-[13px] leading-5">
            {message}
          </div>
          <button
            type="button"
            className="inline-flex h-10 w-full shrink-0 items-center justify-center rounded-[8px] bg-primary px-4 text-[14px] font-semibold leading-[18px] text-primary-foreground outline-none transition hover:opacity-90 focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 disabled:cursor-not-allowed disabled:opacity-50 sm:w-[180px]"
            {...props}
          >
            {children}
          </button>
        </div>
  );
}

function focusUploadControl(control: HTMLElement | null) {
  control?.scrollIntoView?.({ behavior: "smooth", block: "center" });
  control?.focus({ preventScroll: true });
}

function hasSuffix(filename: string, suffixes: readonly string[]) {
  const normalized = filename.toLowerCase();
  return suffixes.some((suffix) => normalized.endsWith(suffix));
}

function filenameIdentityPreview(filename: string) {
  const normalized = filename.replace(/\.(?:tar\.gz|tar\.bz2|[^.]+)$/i, "");
  if (/\.(?:zip|rar|7z|tar|tgz|tbz2)$/i.test(filename)) {
    return normalized;
  }
  const tokens = normalized.split(/[_\-\s]+/).map((token) => token.trim()).filter(Boolean);
  const studentId = tokens.find((token) => /\d{4,}/.test(token));
  const studentName = tokens.find((token) => token !== studentId && /[A-Za-z\u3400-\u9fff]{2,}/.test(token));
  return studentId
    ? `${filename} → ${studentId}${studentName ? ` / ${studentName}` : ""}`
    : `${filename} → ${normalized}`;
}

function isSubmissionArchive(filename: string) {
  return /\.(?:zip|rar|7z|tar|tar\.gz|tgz|tar\.bz2|tbz2)$/i.test(filename);
}

function formatFileSize(bytes: number) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MiB`;
}

function localizeSubmissionError(
  error: unknown,
  t: (key: MessageKey) => string,
  locale: "zh-CN" | "en-US",
) {
  const normalized = normalizeAPIError(error);
  const code = submissionErrorCode(error);
  if (code === "submission_retry_requires_reupload") return userFacingError(error, locale);
  if (code === "submission_source_unsupported") return t("submissionUploadUnsupported");
  if (code.startsWith("source_docx_") || code.startsWith("submission_roster_")) return userFacingError(error, locale);
  // Keep immediate HTTP validation consistent with background file failures.
  // Only known file repairs and processing retries use the shared guidance;
  // unknown HTTP errors retain the safe generic fallback below.
  const recovery = classifyRecoverableError(error, { locale });
  if (recovery.actionKind === "reupload" || [
    "media_inspection_unavailable", "media_inspection_busy", "media_inspection_timeout",
    "pdf_processing_unavailable", "pdf_ocr_render_failed", "submission_archive_processing_unavailable", "submission_upload_server_busy",
  ].includes(code)) return recovery.description;
  if (["no_provider_configured", "recognition_provider_not_enabled"].includes(code)) {
    return t("submissionUploadErrorProvider");
  }
  if (code === "provider_vision_not_supported") {
    return localText(locale, "所选模型不支持这份图片或扫描版 PDF 的视觉输入。原文件已保留，请改选支持视觉的模型后重试。", "The selected model does not support visual input for this image or scanned PDF. The original file is preserved; choose a vision-capable model and retry.");
  }
  if (code === "vision_provider_required") {
    return localText(locale, "这份文件需要视觉识别，请选择一个支持图片输入的模型。", "This file requires visual recognition. Choose a model that supports image input.");
  }
  if (code === "provider_auth_failed") {
    return localText(locale, "所选模型的 API Key 无效或没有调用权限。请在模型与 BYOK 中修正后重试。", "The selected model's API key is invalid or lacks permission. Fix it in Models & BYOK and retry.");
  }
  if (code === "provider_model_not_found") {
    return localText(locale, "所选模型名称不存在或当前账户无权使用。请检查模型名称或改选其他模型。", "The selected model was not found or is unavailable to this account. Check the model name or choose another model.");
  }
  if (code === "provider_rate_limited") {
    return localText(locale, "服务商限制了本次请求，原文件已保留，请稍后重试。", "The provider rate-limited this request. The original file is preserved; try again later.");
  }
  if (code === "provider_timeout") {
    return localText(locale, "所选模型响应超时，原文件已保留，请重试或改选其他模型。", "The selected model timed out. The original file is preserved; retry or choose another model.");
  }
  if (code === "provider_unreachable") {
    return localText(locale, "暂时无法连接所选模型服务，原文件已保留。请检查网络或中转地址后重试。", "The selected model service is unreachable. The original file is preserved; check the network or relay URL and retry.");
  }
  if (code === "provider_request_rejected") {
    return localText(locale, "所选服务商拒绝了请求。请检查模型与接口配置后重试。", "The selected provider rejected the request. Check the model and endpoint configuration, then retry.");
  }
  if (["submission_retry_not_available", "submission_retry_source_unavailable"].includes(code)) {
    return localText(locale, "原文件已不可用于直接重试，请重新选择文件。", "The original file is no longer available for direct retry. Select the file again.");
  }
  if (["workflow_busy", "different_submission_running"].includes(code)) return t("submissionUploadBusy");
  if (["question_review_blocked", "question_manual_completion_required"].includes(code)) {
    return localText(locale, "请返回「审核题目资料」，补齐并确认题目和评分标准后再上传作答。",
      "Return to Review Question Materials. Complete and confirm the questions and rubrics before uploading submissions.");
  }
  if (["invalid_state", "stale_revision", "replacement_confirmation_required"].includes(code)) {
    return t("submissionUploadErrorConflict");
  }
  return normalized.status === 0
    ? userFacingError(error, locale)
    : t("submissionUploadErrorGeneric");
}

function submissionErrorCode(error: unknown) {
  return getAPIErrorCode(error) ?? "";
}

function localText(locale: "zh-CN" | "en-US", zh: string, en: string) {
  return locale === "zh-CN" ? zh : en;
}
