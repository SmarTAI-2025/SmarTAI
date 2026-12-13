import { enabledStageProviders, modelChoices } from "@/lib/modelPresentation";
import { canSaveSourceToLibrary, IMAGE_SOURCE_EXTENSIONS, librarySourceFormatHint, MAX_SOURCE_UPLOAD_BYTES, sourceUploadExtensions, sourceUploadFormatHint, sourceUploadValidationError } from "@/lib/sourceUploadPolicy";
import { ManualReviewButton } from "@/components/tasks/ManualReviewButton";
import { DemoSourceUpload } from "@/components/tasks/DemoSourceUpload";
import { GenerationLanguageSelect } from "@/components/tasks/GenerationLanguageSelect";
import { useTaskContentLanguage } from "@/hooks/useTaskContentLanguage";
import type { ContentLanguage } from "@/api/contentLanguage";
import { useFrontierWorkspace } from "@/lib/frontierContext";
import { taskInputVersion } from "@/lib/editorVersions";
import {
  AlignLeft,
  ArrowLeft,
  ArrowRight,
  BookOpen,
  FileText,
  KeyRound,
  LoaderCircle,
  Plus,
  Search,
  Trash2,
  UploadCloud,
} from "lucide-react";
import { useEffect, useRef, useState, type CSSProperties, type ChangeEvent, type DragEvent, type ReactNode } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { toast } from "sonner";
import { APIError, getAPIErrorCode, getAPIErrorDetail, normalizeAPIError } from "@/api/client";
import { useWorkflowInput, type ProblemInput } from "@/api/workflowInputs";
import {
  useStageProviders,
  useProblemSourceLibrary,
  useProblemSourcePreflight,
  useQuestionPreparationCapabilities,
  useStartQuestionPreparation,
  useTask,
} from "@/api/hooks";
import { ImageRecognitionRecovery, useImageRecoveryReturn } from "@/components/models/ImageRecognitionRecovery";
import { StageProviderSelect } from "@/components/models/StageProviderSelect";
import { NewTaskStepper } from "@/components/new-task/NewTaskStepper";
import { RecoverableActionState, type RecoveryAction } from "@/components/ui/RecoverableActionState";
import { usePageDraft } from "@/hooks/usePageDraft";
import { useProblemDraftReferences } from "@/hooks/useProblemDraftReferences";
import { createSourceDraft, problemDraftFromInput, problemDraftCodec, sourceSignature, type SourceDraft, type ScorePolicyDraft } from "@/lib/taskPageDrafts";
import { useImeSafeQuery } from "@/hooks/useImeSafeQuery";
import { useI18n } from "@/i18n/I18nProvider";
import { gradingSetupText } from "@/lib/gradingSetupCopy";
import { cn } from "@/lib/cn";
import { parseQuestionRecognitionScope } from "@/lib/questionRecognitionScope";
import { classifyRecoverableError, isWorkflowRevisionConflictCode } from "@/lib/taskActionGuards";
import type {
  PreparationSourceRole,
  ProblemLibraryMaterial,
  ProblemSourceMode,
  ProblemSourceScope,
  ProblemStructureMode,
  QuestionScorePolicyInput,
} from "@/types";

const SOURCE_ROLES: PreparationSourceRole[] = ["problem", "rubric", "reference_answer", "programming_tests"];

type AddProblemsRouteState = Record<string, never>;

type PreparationFailure = {
  error: unknown;
  phase: "source_upload" | "question_preparation";
  sourceId?: string;
  sourceRole?: PreparationSourceRole;
};

export function AddProblemsPage() {
  const frontier = useFrontierWorkspace();
  const { taskId } = useParams();
  return frontier ? <DemoSourceUpload key={taskId} stage="questions" /> : <AddProblemsLoader key={taskId} />;
}

function AddProblemsLoader() {
  const { taskId } = useParams();
  const { locale } = useI18n();
  const contentLanguage = useTaskContentLanguage(taskId);
  const hydrated = useRef(false);
  const taskQuery = useTask(taskId, { refetchOnMount: "always" });
  const inputQuery = useWorkflowInput(taskId, "problems", Boolean(taskQuery.data?.extract_job_id));
  // A successful start enables the saved-input query for the first time. Keep
  // the submitting editor mounted so its success handler can clear and navigate.
  if (!hydrated.current) {
    if (taskQuery.isLoading || (taskQuery.isFetching && !taskQuery.isFetchedAfterMount) || inputQuery.isLoading || (inputQuery.isFetching && !inputQuery.isFetchedAfterMount)) return <div role="status"><LoaderCircle className="animate-spin" /></div>;
    if (inputQuery.isError) return <RecoverableActionState locale={locale} info={classifyRecoverableError(inputQuery.error, { locale })} workflowRecovery={{ retry: { label: locale === "zh-CN" ? "重新读取配置" : "Reload settings", onClick: () => void inputQuery.refetch() }, configurationHref: `/tasks/${taskId}/edit` }} />;
    hydrated.current = true;
  }
  if (contentLanguage.error) return <RecoverableActionState locale={locale} info={classifyRecoverableError(contentLanguage.error, { locale })} primaryAction={{ label: locale === "zh-CN" ? "重试" : "Retry", onClick: contentLanguage.retry }} />;
  if (!contentLanguage.language) return <div role="status"><LoaderCircle className="animate-spin" /></div>;
  return <AddProblemsForm key={taskId} taskQuery={taskQuery} submittedInput={inputQuery.data?.input} initialLanguage={contentLanguage.language} />;
}

function AddProblemsForm({ taskQuery, submittedInput, initialLanguage }: { taskQuery: ReturnType<typeof useTask>; submittedInput?: ProblemInput | null; initialLanguage: ContentLanguage }) {
  const { taskId } = useParams();
  const navigate = useNavigate();
  const { locale, t } = useI18n();
  const capabilitiesQuery = useQuestionPreparationCapabilities(taskId);
  const expertsQuery = useStageProviders();
  const preflight = useProblemSourcePreflight();
  const startPreparation = useStartQuestionPreparation();
  const draft = usePageDraft(`problems:${taskId}`, () => problemDraftFromInput(submittedInput, initialLanguage), problemDraftCodec, taskInputVersion(taskQuery.data, "problems"), undefined, preflight.isPending || startPreparation.isPending);
  const [generationLanguage, setGenerationLanguage] = draft.field("generationLanguage");
  const submitting = useRef(false);
  const [activeRole, setActiveRole] = draft.field("activeRole");
  const [sources, setSources] = draft.field("sources");
  const [scorePolicy, setScorePolicy] = draft.field("scorePolicy");
  const [followThroughStrictness, setFollowThroughStrictness] = draft.field("followThroughStrictness");
  const [recognitionProviderId, setRecognitionProviderId] = draft.field("recognitionProviderId");
  useImageRecoveryReturn(draft.protection.loaded, setRecognitionProviderId);
  const references = useProblemDraftReferences(taskId, sources, (id, patch) => updateSource(id, patch, false));
  const [formError, setFormError] = useState<string | null>(null);
  const [failures, setFailures] = useState<PreparationFailure[]>([]);
  const [busyLabel, setBusyLabel] = useState<string | null>(null);
  const [showStartRequirements, setShowStartRequirements] = useState(false);

  const activeSources = sources.filter((source) => source.role === activeRole);
  const configuredSources = sources.filter(sourceHasValue);
  const enabledExperts = enabledStageProviders(expertsQuery.data, "recognition");
  const enabledModelCount = modelChoices(enabledExperts).length;
  const [applyingModel, setApplyingModel] = useState(false);
  const replacementLocked = Boolean(taskQuery.data?.linked_question_replacement_locked);
  const isBusy = applyingModel || busyLabel !== null || preflight.isPending || startPreparation.isPending;
  const hasExistingProblems = Boolean(taskQuery.data?.problem_file_name || taskQuery.data?.problem_count);
  const hasRecognizedProblems = (taskQuery.data?.problem_count ?? 0) > 0;
  const hasProblemSource = configuredSources.some((source) => source.role === "problem");
  const missingFileNames = sources.filter((source) => source.sourceMode === "upload" && source.fileName && !source.file && !source.storedFileId).map((source) => source.fileName);
  const missingLocalFiles = missingFileNames.length > 0;
  const missingReferences = sources.some((source) => references.status(source.id) === "missing");
  const unavailableReferences = sources.some((source) => references.status(source.id) === "unavailable");
  const taskReturnPath = taskId ? `/tasks/${taskId}/upload/problems` : "/tasks/new";
  const routeState: AddProblemsRouteState = {};

  useEffect(() => {
    if (expertsQuery.isLoading || expertsQuery.isError) return;
    const enabled = enabledStageProviders(expertsQuery.data, "recognition");
    const defaultProvider = taskQuery.data?.question_recognition_provider_id
      ?? enabled.find((expert) => expert.is_default)?.provider_id
      ?? enabled[0]?.provider_id
      ?? "";
    draft.adoptDefault("recognitionProviderId", defaultProvider);
  }, [draft.protection.loaded, expertsQuery.data, expertsQuery.isError, expertsQuery.isLoading, taskQuery.data?.question_recognition_provider_id]);

  const needsByok = (!enabledExperts.some((expert) => expert.provider_id === recognitionProviderId)) && !expertsQuery.isLoading && !expertsQuery.isError;
  const needsProblemSource = !hasProblemSource;
  const startBlocked = needsByok || needsProblemSource;
  const primaryDisabledReason = taskQuery.isError || !taskQuery.data
    ? tx(locale, "任务信息不可用，请刷新后重试。", "Task details are unavailable. Refresh and retry.")
    : missingLocalFiles
    ? tx(locale, `“${missingFileNames.join("、")}” 仅保留了文件名，尚未选中可上传的文件。请重新选择文件，或从课程资料库选择；不再需要的资料可删除。`, `Only the filename is retained for “${missingFileNames.join(", ")}”. Reselect the file or choose it from the course library; remove any source you no longer need.`)
    : references.blocked
    ? missingReferences
      ? tx(locale, "原文件已过期、删除或不可访问，请重新选择文件或资料库条目。", "The original file expired, was deleted, or is inaccessible. Reselect a file or library item.")
      : unavailableReferences
        ? tx(locale, "暂时无法核对文件，尚不能确定是否需要重传。请点击资料卡片中的“重试检查”。", "The file could not be checked, so it is not yet known whether another upload is needed. Use Retry check on the source card.")
        : tx(locale, "正在核对已上传文件，请稍候；暂时无需重新上传。", "Checking the uploaded file. Please wait; no new upload is needed yet.")
    : expertsQuery.isLoading
    ? tx(locale, "正在读取模型配置。", "Loading model configuration.")
    : expertsQuery.isError
      ? tx(locale, "模型配置暂时不可用。", "Model configuration is unavailable.")
      : needsByok && needsProblemSource
        ? tx(locale, "还需要上传题目并启用一个 BYOK 模型。", "Add questions and enable a BYOK model first.")
        : needsByok
        ? tx(locale, "需要先添加并启用一个 BYOK 模型。", "Add and enable a BYOK model first.")
        : needsProblemSource
          ? tx(locale, "至少添加一份题目来源。", "Add at least one question source.")
          : null;

  function updateSource(id: string, patch: Partial<SourceDraft>, clearFailure = true) {
    setSources((current) => current.map((source) => source.id === id ? { ...source, ...patch } : source));
    if (clearFailure) {
      setFormError(null);
      setFailures(current => current.filter(failure => failure.sourceId && failure.sourceId !== id));
    }
  }

  function addSource(role: PreparationSourceRole) {
    setSources((current) => current.some(source => source.role === role)
      ? current : [...current, createSourceDraft(role)]);
    setFormError(null);
    setFailures(current => current.filter(failure => failure.sourceId));
  }

  function removeSource(id: string) {
    setSources((current) => current.filter((source) => source.id !== id));
    setFormError(null);
    setFailures(current => current.filter(failure => failure.sourceId && failure.sourceId !== id));
  }

  function moveRole(direction: -1 | 1) {
    const current = SOURCE_ROLES.indexOf(activeRole);
    const next = Math.max(0, Math.min(SOURCE_ROLES.length - 1, current + direction));
    setActiveRole(SOURCE_ROLES[next]);
  }

  async function handleStart() {
    if (submitting.current || isBusy) return;
    setFormError(null);
    const duplicateRole = SOURCE_ROLES.find(role => sources.filter(source => source.role === role).length > 1);
    if (duplicateRole) {
      setActiveRole(duplicateRole);
      setFormError(tx(locale, `${roleMeta(duplicateRole, locale).shortTitle}最多保留一份来源，请删除多余资料。`,
        `Keep one ${roleMeta(duplicateRole, locale).sourceLabel.toLowerCase()}. Remove the extra sources.`));
      return;
    }
    if (!taskId || !taskQuery.data) {
      const message = tx(locale, "任务信息不可用，请刷新后重试。", "Task details are unavailable. Refresh and retry.");
      setFormError(message);
      window.alert(message);
      return;
    }
    if (primaryDisabledReason) {
      if (startBlocked && !missingLocalFiles && !references.blocked && !taskQuery.isError && !expertsQuery.isLoading && !expertsQuery.isError) setShowStartRequirements(true);
      else window.alert(primaryDisabledReason);
      return;
    }
    for (const source of configuredSources) {
      if (source.role !== "problem" || source.structureMode !== "extract_from_source") continue;
      const { error } = parseQuestionRecognitionScope(source.recognitionPages ?? "", source.recognitionTargets ?? "");
      if (error) {
        setActiveRole("problem");
        setFormError(error === "pages"
          ? tx(locale, "页码请填写 PDF 文件页序号，如 3-5, 8；范围起点不能大于终点。也可留空识别整份文件。", "Use PDF page positions, e.g. 3-5, 8; range endpoints must be ascending. Leave blank to use the whole file.")
          : tx(locale, "题号请用逗号分隔，如 1.1.5, 1.2.3；范围须在同一节内，如 1.1.5-1.1.7，最多 64 题。自然语言请填入补充说明。", "Separate question IDs with commas, e.g. 1.1.5, 1.2.3. Ranges must stay in one section, e.g. 1.1.5-1.1.7; at most 64 IDs. Put prose in the additional instructions."));
        return;
      }
    }
    const resolvedScorePolicy = validateScorePolicy(
      scorePolicy,
      locale,
      capabilitiesQuery.data?.score_policy?.maximum_max_score ?? 10_000,
    );
    if (!resolvedScorePolicy.value) {
      setActiveRole("rubric");
      setFormError(resolvedScorePolicy.error);
      return;
    }
    if (replacementLocked) return;
    const replaceConfirmed = hasExistingProblems
      ? window.confirm(t("addProblemsOverwriteWarning"))
      : false;
    if (hasExistingProblems && !replaceConfirmed) return;
    setFailures([]);
    submitting.current = true;
    try {
      const tokens: string[] = [];
      const failed: PreparationFailure[] = [];
      for (let index = 0; index < configuredSources.length; index += 1) {
        const source = configuredSources[index];
        if (source.prepared?.signature === sourceSignature(source, recognitionProviderId)) {
          tokens.push(source.prepared.operationId);
          continue;
        }
        setBusyLabel(tx(locale, `正在上传资料 ${index + 1}/${configuredSources.length}`, `Uploading source ${index + 1}/${configuredSources.length}`));
        const result = await preflight.mutateAsync({
          taskId,
          role: source.role,
          mode: source.sourceMode,
          file: source.storedFileId ? null : source.file,
          storedFileId: source.storedFileId,
          libraryMaterialId: source.libraryMaterial?.material_id,
          inlineText: source.inlineText,
          structureMode: source.role === "reference_answer" || source.role === "rubric" ? "organized" : source.structureMode,
          extractionHint: source.role === "problem" && source.structureMode === "extract_from_source"
            ? [source.extractionHint, source.recognitionPages?.trim() ? `页码: ${source.recognitionPages.trim()}` : "",
              source.recognitionTargets?.trim() ? `题号: ${parseQuestionRecognitionScope("", source.recognitionTargets).options?.targets?.join(", ")}` : ""].filter(Boolean).join("\n")
            : "",
          recognitionOptions: source.role === "problem" && source.structureMode === "extract_from_source"
            ? parseQuestionRecognitionScope(source.recognitionPages ?? "", source.recognitionTargets ?? "").options
            : undefined,
          saveToLibrary: source.sourceMode === "upload" && source.saveToLibrary && canSaveSourceToLibrary(source.file?.name ?? source.fileName),
          recognitionProviderId,
          replaceConfirmed,
        }).catch(normalizeAPIError);
        if (!draft.protection.isCurrent()) return;
        if (result instanceof APIError) {
          failed.push({ error: result, phase: "source_upload", sourceId: source.id, sourceRole: source.role });
          const storedFileId = getAPIErrorDetail(result)?.stored_file_id;
          if (typeof storedFileId === "string" && storedFileId) updateSource(source.id, { storedFileId }, false);
          if (result.status === 401) break;
          continue;
        }
        const storedFileId = typeof result.source === "object" ? result.source?.stored_file_id ?? source.storedFileId : source.storedFileId;
        updateSource(source.id, { storedFileId, prepared: {
          operationId: result.source_token,
          signature: sourceSignature({ ...source, storedFileId }, recognitionProviderId),
        } }, false);
        tokens.push(result.source_token);
      }
      // Sources prepare independently. Never start with a partial set of materials.
      if (failed.length) {
        setFailures(failed);
        return;
      }
      setBusyLabel(tx(locale, "正在启动统一识别", "Starting unified preparation"));
      const response = await startPreparation.mutateAsync({
        taskId,
        sourceTokens: tokens,
        expectedWorkflowRevision: taskQuery.data.workflow_revision,
        replaceConfirmed,
        scorePolicy: { ...resolvedScorePolicy.value, followThroughStrictness: followThroughStrictness ?? 50 },
        generationLanguage: generationLanguage || initialLanguage,
        recognitionProviderId,
      });
      toast.success(
        ["already_running", "already_done"].includes(response.status)
          ? tx(locale, "已有相同的题目准备任务。", "The same preparation job already exists.")
          : tx(locale, "题目与资料已进入统一识别。", "Question materials are being prepared."),
      );
      if (!draft.protection.isCurrent()) return;
      await draft.clear();
      if (!draft.protection.isCurrent()) return;
      navigate(`/tasks/${taskId}/problems/progress`);
    } catch (error) {
      if (getAPIErrorCode(error) === "question_preparation_source_limit") {
        setFormError(tx(locale, "每类资料最多保留一份来源，请删除多余资料。",
          "Keep one source per material type. Remove the extra sources."));
        return;
      }
      if (isWorkflowRevisionConflictCode(getAPIErrorCode(error))) references.retry();
      setFailures([{ error, phase: "question_preparation" }]);
    } finally {
      submitting.current = false;
      setBusyLabel(null);
    }
  }

  async function refreshTaskState() {
    setBusyLabel(tx(locale, "正在刷新任务状态", "Refreshing task status"));
    try {
      const [taskResult, expertsResult] = await Promise.all([
        taskQuery.refetch(),
        expertsQuery.refetch(),
      ]);
      if (!draft.protection.isCurrent()) return;
      if (taskResult.isError) {
        toast.error(tx(locale, "任务信息不可用，请刷新后重试。", "Task details are unavailable. Refresh and retry."));
        return;
      }
      if (taskResult.data?.status === "extracting_problems") {
        navigate(`/tasks/${taskId}/problems/progress`);
        return;
      }
      if (expertsResult.isError) {
        toast.error(tx(locale, "模型配置暂时不可用。", "Model configuration is unavailable."));
        return;
      }
      setFailures(current => current.filter(failure => failure.sourceId));
      toast.success(tx(locale, "已刷新为最新任务状态。", "Task status refreshed."));
    } finally {
      setBusyLabel(null);
    }
  }

  const roleIndex = SOURCE_ROLES.indexOf(activeRole);
  const nextRole = SOURCE_ROLES[roleIndex + 1];
  const questionReady = configuredSources.some(source => source.role === "problem"
    && !(source.sourceMode === "upload" && !source.file && !source.storedFileId)
    && !["missing", "unavailable", "checking"].includes(references.status(source.id) ?? ""));
  const navButtonClass = "inline-flex min-h-10 items-center justify-center gap-2 rounded-[8px] border px-4 py-2 text-sm font-semibold hover:bg-muted disabled:opacity-45";
  function renderFailure(failure: PreparationFailure) {
    const recoveryInfo = classifyRecoverableError(failure.error, { locale, phase: failure.phase, returnTo: taskReturnPath });
    const recoveryPrimary = getPreparationRecoveryAction({
      info: recoveryInfo,
      failure,
      routeState,
      locale,
      onRetry: () => void handleStart(),
      onRefresh: () => void refreshTaskState(),
      onOpenSource: (role, sourceId, clearLibrary) => {
        setActiveRole(role);
        if (clearLibrary && sourceId) updateSource(sourceId, { libraryMaterial: null });
        window.requestAnimationFrame(() => {
          if (sourceId) document.getElementById(`problem-source-file-${sourceId}`)?.click();
        });
      },
    });
    const title = failure.sourceRole
      ? roleMeta(failure.sourceRole, locale).sourceLabel + (locale === "zh-CN" ? "：" : ": ") + recoveryInfo.title
      : recoveryInfo.title;
    return (
      <div key={failure.sourceId ?? failure.phase}>
        <ImageRecognitionRecovery error={failure.error} expert={enabledExperts.find(e => e.provider_id === recognitionProviderId)} returnTo={taskReturnPath} controller={draft.protection.controller} isCurrent={draft.protection.isCurrent} locale={locale} />
        <RecoverableActionState
          info={{ ...recoveryInfo, title }}
          locale={locale}
          usageContext={{ providerIds: [recognitionProviderId], providers: expertsQuery.data ?? [] }}
          compact
          className="mt-4"
          workflowRecovery={{ retry: { label: tx(locale, "重新识别全部资料", "Prepare All Materials Again"), onClick: () => void handleStart(), busy: isBusy }, configurationHref: taskReturnPath }}
          additionalActions={[...(recoveryPrimary.onClick && recoveryInfo.actionKind !== "retry" ? [{ ...recoveryPrimary, disabled: isBusy }] : []), { label: tx(locale, "关闭提示", "Dismiss"), onClick: () => setFailures(current => current.filter(item => item !== failure)) }]}
        />
      </div>
    );
  }
  return (
    <div className="w-full max-w-[1300px]">
      <h1 className="text-[30px] font-bold leading-9 tracking-[-0.02em] text-foreground">
        {tx(locale, "题目与资料上传", "Add Questions & Supporting Materials")}
      </h1>
      <NewTaskStepper currentStep={1} reachableStep={hasRecognizedProblems ? 2 : 1} returnState={routeState} />
      {replacementLocked && <p className="mt-3 text-sm text-muted-foreground">{tx(locale, "本任务已开始识别作答，不能重新上传题目资料。", "This task has started answer recognition. Its question materials can no longer be replaced.")}</p>}

      <div data-draft-width="940" className="mx-auto mt-6 w-full max-w-[940px]">
        {taskQuery.data?.status === "error" && taskQuery.data.last_failed_job_id === taskQuery.data.extract_job_id && taskQuery.data.last_failed_job_id ? (
          <div role="status" className="mb-5 flex flex-wrap items-center justify-between gap-3 border-l-4 border-primary bg-muted px-4 py-3 text-sm">
            <p>{tx(locale, "上次题目准备未完成，已上传资料仍保留。", "The previous preparation did not finish. Your uploaded materials are preserved.")}</p>
            <Link className="inline-flex items-center gap-2 font-medium text-primary underline" to={`/tasks/${taskId}/problems/progress`}>
              {tx(locale, "返回进度并重试", "Return to progress and retry")}
              <ArrowRight aria-hidden="true" className="h-4 w-4" />
            </Link>
          </div>
        ) : null}
        <section className="overflow-hidden rounded-[10px] border bg-card">
          <div className="flex justify-center border-b px-5 py-3 sm:px-7">
            <div className="min-w-0 text-center">
              <p className="text-[17px] font-bold text-foreground">{roleMeta(activeRole, locale).title}</p>
              <p className="mt-1 text-xs text-muted-foreground">{roleMeta(activeRole, locale).description}</p>
            </div>

          </div>

          <nav className="grid grid-cols-2 border-b sm:grid-cols-4" aria-label={tx(locale, "题目资料类型", "Question material types")}>
            {SOURCE_ROLES.map((role, index) => {
              const count = sources.filter((source) => source.role === role && sourceHasValue(source)).length;
              const active = role === activeRole;
              return (
                <button
                  key={role}
                  type="button"
                  aria-current={active ? "step" : undefined}
                  disabled={isBusy}
                  onClick={() => setActiveRole(role)}
                  className={cn(
                    "min-h-[54px] border-b-2 px-3 text-left transition-colors sm:text-center",
                    active ? "border-primary bg-blue-50/60 text-primary dark:bg-blue-950/20" : "border-transparent text-muted-foreground hover:bg-muted/50 hover:text-foreground",
                  )}
                >
                  <span className="block text-[13px] font-semibold">{index + 1}. {roleMeta(role, locale).shortTitle}</span>
                  <span className="mt-1 block text-[11px]">{role === "problem" ? tx(locale, "必填", "Required") : tx(locale, "可选", "Optional")} · {count}</span>
                </button>
              );
            })}
          </nav>

          <div className="space-y-3 bg-slate-50/60 p-3 dark:bg-slate-950/20 sm:p-4">
            {activeRole === "rubric" ? (
              <>
                <label className="mt-3 block">
                  <span className="flex items-center justify-between gap-4 text-[14px] font-semibold leading-5 text-foreground">
                    <span>{gradingSetupText(locale, "strictness")}</span>
                    <span className="shrink-0 text-primary">{followThroughStrictness ?? 50}</span>
                  </span>
                  <input type="range" min={0} max={100} step={5} value={followThroughStrictness ?? 50}
                    aria-label={gradingSetupText(locale, "strictness")} disabled={isBusy}
                    onChange={(event) => setFollowThroughStrictness(Number(event.target.value))}
                    className="grading-range mt-3 w-full"
                    style={{ "--range-progress": `${followThroughStrictness ?? 50}%` } as CSSProperties} />
                  <span className="mt-1.5 flex justify-between text-[13px] leading-5 text-muted-foreground">
                    <span>{gradingSetupText(locale, "lenient")}</span><span>{gradingSetupText(locale, "standard")}</span><span>{gradingSetupText(locale, "strict")}</span>
                  </span>
                  <span className="mt-2 block text-[13px] leading-5 text-muted-foreground">
                    {tx(locale, `本步方法正确但沿用前一步错值时，扣除本步 ${followThroughStrictness ?? 50}%，保留 ${100 - (followThroughStrictness ?? 50)}%。教师已有规定时，按教师标准给分。`,
                      `For a correct method using an earlier wrong result, deduct ${followThroughStrictness ?? 50}% of the step's points and award ${100 - (followThroughStrictness ?? 50)}%. Any teacher-specified credit takes priority.`)}
                  </span>
                </label>

              <ScorePolicyEditor
                value={scorePolicy}
                disabled={isBusy}
                maximumMaxScore={capabilitiesQuery.data?.score_policy?.maximum_max_score ?? 10_000}
                maxTextLength={capabilitiesQuery.data?.score_policy?.per_question_text_max_characters ?? 12_000}
                locale={locale}
                onChange={(patch) => {
                  setScorePolicy((current) => ({ ...current, ...patch }));
                  setFormError(null);
                  setFailures(current => current.filter(failure => failure.sourceId));
                }}
              />
              </>
            ) : null}
            {activeSources.length ? activeSources.map((source, index) => (
              <SourceEditor
                key={source.id}
                source={source}
                referenceStatus={references.status(source.id)}
                onRetryReference={references.retry}
                number={index + 1}
                taskId={taskId}
                taskReady={taskQuery.isSuccess}
                disabled={isBusy}
                hasTaskCourse={Boolean(taskQuery.data?.course_id)}
                acceptedExtensions={capabilitiesQuery.data?.source_roles[source.role]?.accepted_extensions}
                maxFileBytes={capabilitiesQuery.data?.limits.max_file_bytes ?? MAX_SOURCE_UPLOAD_BYTES}
                locale={locale}
                onUpdate={(patch) => updateSource(source.id, patch)}
                onRemove={() => removeSource(source.id)}
              />
            )) : (
              <div className="rounded-[10px] border border-dashed bg-card px-5 py-12 text-center">
                <p className="text-sm font-semibold text-foreground">{tx(locale, "尚未添加这类资料", "No source added for this type")}</p>
                <p className="mt-1 text-xs text-muted-foreground">{tx(locale, "可以跳过，系统会在统一识别时生成需要的内容。", "You can skip it; required content will be generated during preparation.")}</p>
              </div>
            )}
            {activeSources.length === 0 ? <button
              type="button"
              disabled={isBusy}
              onClick={() => addSource(activeRole)}
              className="inline-flex h-10 items-center gap-2 rounded-[8px] border bg-card px-4 text-sm font-semibold text-foreground hover:bg-muted disabled:opacity-50"
            >
              <Plus aria-hidden="true" className="h-4 w-4" />
              {roleMeta(activeRole, locale).addLabel}
            </button> : null}
          </div>
        </section>

        <StageProviderSelect
          onApplyingChange={setApplyingModel}
          allowByok
          id="question-recognition-provider"
          label={tx(locale, "题目准备模型", "Question preparation model")}
          hint={tx(
            locale,
            "可直接开始识别，无需先做图片测试。图片与扫描件需要模型支持图片输入。",
            "Start recognition without an image test. Images and scans need image input support.",
          )}
          experts={enabledExperts}
          value={recognitionProviderId}
          disabled={busyLabel !== null || preflight.isPending || startPreparation.isPending || expertsQuery.isLoading}
          locale={locale}
          onChange={(providerId) => {
            setRecognitionProviderId(providerId);
            setFormError(null);
            setFailures([]);
          }}
          className="mt-4"
        />

        <section className="mt-4 flex flex-col gap-3 rounded-[10px] border bg-card px-5 py-3 sm:flex-row sm:items-center sm:justify-between sm:px-7">
          <div className="min-w-0">
            <p className="text-sm font-semibold text-foreground">{tx(locale, "一次识别并准备全部题目资料", "Prepare all question materials in one step")}</p>
            <p className="mt-1 text-xs leading-5 text-muted-foreground">
              {enabledModelCount
                ? tx(
                  locale,
                  `已启用 ${enabledModelCount} 个模型；未上传的标答和评分标准会由 AI 生成。`,
                  enabledModelCount === 1
                    ? "1 model is enabled. Missing reference answers and rubrics will be generated."
                    : `${enabledModelCount} models are enabled. Missing reference answers and rubrics will be generated.`,
                )
                : tx(locale, "尚未启用模型；点击主按钮可查看原因并前往 BYOK。", "No model is enabled. Use the main button to open BYOK guidance.")}
            </p>
          </div>
          <GenerationLanguageSelect value={generationLanguage || initialLanguage} onChange={setGenerationLanguage} disabled={isBusy} />
        </section>
        <nav aria-label={tx(locale, "资料步骤操作", "Material step actions")} className="mt-3 flex flex-wrap items-center justify-between gap-2">
          {roleIndex > 0 && <button type="button" disabled={isBusy} className={navButtonClass} onClick={() => moveRole(-1)}>
            <ArrowLeft className="h-4 w-4" />{tx(locale, "上一步", "Previous")}
          </button>}
          <div className="ml-auto flex flex-wrap items-center justify-end gap-2">
            <button type="button" onClick={() => void handleStart()} disabled={isBusy || replacementLocked || !questionReady}
              title={primaryDisabledReason ?? undefined}
              className={cn(navButtonClass, !nextRole && "border-primary bg-primary text-primary-foreground hover:bg-primary/90")}>
              {isBusy && <LoaderCircle aria-hidden="true" className="h-4 w-4 animate-spin" />}
              {busyLabel ?? (hasExistingProblems ? tx(locale, "重新识别全部资料", "Prepare All Materials Again")
                : nextRole ? tx(locale, "直接开始准备题目", "Prepare Questions Now") : tx(locale, "开始准备题目", "Prepare Questions"))}
            </button>
            {nextRole && <button type="button" disabled={isBusy || !questionReady} onClick={() => moveRole(1)}
              className={cn(navButtonClass, "border-primary bg-primary text-primary-foreground hover:bg-primary/90")}>
              {tx(locale, "下一步：", "Next: ")}{roleMeta(nextRole, locale).shortTitle}<ArrowRight className="h-4 w-4" />
            </button>}
          </div>
        </nav>
        <ManualReviewButton taskId={taskId} task={taskQuery.data} stage="questions" />
        {formError ? <p role="alert" className="mt-3 text-sm text-danger">{formError}</p> : null}
        {failures.map(renderFailure)}
      </div>

      <StartRequirementsDialog
        open={showStartRequirements}
        needsByok={needsByok}
        needsProblemSource={needsProblemSource}
        returnTo={taskReturnPath}
        routeState={routeState}
        locale={locale}
        onClose={() => setShowStartRequirements(false)}
        onGoToProblems={() => {
          setActiveRole("problem");
          setShowStartRequirements(false);
        }}
      />
    </div>
  );
}

function ScorePolicyEditor({ value, disabled, maximumMaxScore, maxTextLength, locale, onChange }: {
  value: ScorePolicyDraft;
  disabled: boolean;
  maximumMaxScore: number;
  maxTextLength: number;
  locale: string;
  onChange: (patch: Partial<ScorePolicyDraft>) => void;
}) {
  const differentPerQuestion = value.mode === "per_question";
  return (
    <section className="rounded-[10px] border border-blue-200 bg-card p-4 shadow-sm dark:border-blue-900 sm:p-5" aria-labelledby="score-policy-title">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div>
          <h2 id="score-policy-title" className="text-sm font-bold text-foreground">{tx(locale, "设置题目满分", "Set Question Maximum Scores")}</h2>
          <p className="mt-1 text-xs leading-5 text-muted-foreground">
            {tx(locale, "按此处设置的满分批改；评分步骤按百分比分配。", "Grading uses the maximum score set here; rubric steps use percentages.")}
          </p>
        </div>
        <label className="inline-flex shrink-0 cursor-pointer items-center gap-2 text-xs font-semibold text-foreground">
          <input
            type="checkbox"
            checked={differentPerQuestion}
            disabled={disabled}
            onChange={(event) => onChange({
              mode: event.target.checked
                ? "per_question"
                : value.uniformMaxScore === "10" ? "default_10" : "uniform",
            })}
            className="h-4 w-4 rounded border-border accent-primary"
          />
          {tx(locale, "每题满分不同", "Different score per question")}
        </label>
      </div>

      {differentPerQuestion ? (
        <label className="mt-4 block">
          <span className="text-xs font-semibold text-foreground">{tx(locale, "按题号描述每题满分", "Describe maximum scores by question number")}</span>
          <textarea
            aria-label={tx(locale, "每题满分说明", "Per-question maximum score instructions")}
            value={value.perQuestionText}
            disabled={disabled}
            maxLength={maxTextLength}
            onChange={(event) => onChange({ perQuestionText: event.target.value })}
            placeholder={tx(locale, "例如：第 1–3 题每题 5 分，第 4 题 15 分，第 5 题 20 分。", "Example: Questions 1–3 are worth 5 points each; Question 4 is worth 15; Question 5 is worth 20.")}
            className="mt-2 min-h-[88px] w-full resize-y rounded-[7px] border bg-background px-3 py-2 text-sm leading-5 text-foreground outline-none focus:border-primary focus:ring-2 focus:ring-primary/15"
          />
          <span className="mt-1.5 block text-[11px] leading-4 text-muted-foreground">{tx(locale, "识别后会逐题显示结果；未匹配到的题目按 10 分并明确提醒复核。", "After recognition, every result is shown. Unmatched questions default to 10 and are explicitly flagged for review.")}</span>
        </label>
      ) : (
        <div className="mt-4 flex flex-col gap-3 sm:flex-row sm:items-end">
          <label className="block w-full sm:max-w-[220px]">
            <span className="text-xs font-semibold text-foreground">{tx(locale, "每题满分", "Maximum score per question")}</span>
            <div className="relative mt-2">
              <input
                aria-label={tx(locale, "每题满分", "Maximum score per question")}
                type="number"
                inputMode="decimal"
                min="0.01"
                max={maximumMaxScore}
                step="0.5"
                value={value.uniformMaxScore}
                disabled={disabled}
                onChange={(event) => onChange({ mode: "uniform", uniformMaxScore: event.target.value })}
                className="h-10 w-full rounded-[7px] border bg-background px-3 pr-10 text-sm font-semibold text-foreground outline-none focus:border-primary focus:ring-2 focus:ring-primary/15"
              />
              <span className="pointer-events-none absolute right-3 top-2.5 text-xs text-muted-foreground">{tx(locale, "分", "pts")}</span>
            </div>
          </label>
          <div className="flex min-w-0 flex-1 items-center justify-between gap-3 rounded-[7px] bg-slate-50 px-3 py-2 dark:bg-slate-950/20">
            <p className="text-[11px] leading-4 text-muted-foreground">
              {value.mode === "default_10"
                ? tx(locale, "默认采用题号旁标注的分值，未标注的题目按 10 分计。", "By default, each question uses the points shown beside its number, or 10 if none are shown.")
                : tx(locale, "当前数值会应用到全部识别出的题目。", "This value will be applied to every recognized question.")}
            </p>
            {value.mode !== "default_10" ? (
              <button type="button" disabled={disabled} onClick={() => onChange({ mode: "default_10", uniformMaxScore: "10" })} className="shrink-0 text-[11px] font-semibold text-primary hover:underline">
                {tx(locale, "恢复默认", "Use default")}
              </button>
            ) : null}
          </div>
        </div>
      )}
    </section>
  );
}

function SourceEditor({
  source,
  number,
  referenceStatus,
  onRetryReference,
  taskId,
  taskReady,
  disabled,
  hasTaskCourse,
  acceptedExtensions,
  maxFileBytes,
  locale,
  onUpdate,
  onRemove,
}: {
  source: SourceDraft;
  number: number;
  referenceStatus: "ready" | "checking" | "missing" | "unavailable";
  onRetryReference: () => void;
  taskId: string | undefined;
  taskReady: boolean;
  disabled: boolean;
  hasTaskCourse: boolean;
  acceptedExtensions?: string[];
  maxFileBytes?: number;
  locale: string;
  onUpdate: (patch: Partial<SourceDraft>) => void;
  onRemove: () => void;
}) {
  const [dragging, setDragging] = useState(false);
  const [fileError, setFileError] = useState<string | null>(null);
  const librarySearch = useImeSafeQuery({
    value: source.librarySearch,
    onCommit: (value) => onUpdate({ librarySearch: value }),
  });
  const debouncedLibrarySearch = useDebouncedValue(source.librarySearch, 220);
  const libraryQuery = useProblemSourceLibrary(
    taskId,
    source.libraryScope,
    debouncedLibrarySearch,
    taskReady && source.sourceMode === "library",
  );
  const libraryItems: ProblemLibraryMaterial[] = libraryQuery.data?.items ?? [];
  const libraryLoading = libraryQuery.isFetching;
  const advertised = acceptedExtensions?.length
    ? acceptedExtensions.map((extension) => extension.toLowerCase())
    : sourceUploadExtensions(source.role);
  const accepted = [...new Set([...advertised, ...IMAGE_SOURCE_EXTENSIONS])];
  const canSaveToLibrary = !source.fileName || canSaveSourceToLibrary(source.file?.name ?? source.fileName);
  const accept = accepted.join(",");
  const isReference = source.role === "reference_answer";
  const acceptsText = isReference || source.role === "rubric";
  const needsFileReselection = source.sourceMode === "upload" && Boolean(source.fileName) && !source.file && !source.storedFileId;

  function selectFile(file?: File) {
    if (!file || disabled) return;
    const validationError = sourceUploadValidationError(
      file,
      accepted,
      maxFileBytes ?? MAX_SOURCE_UPLOAD_BYTES,
      locale,
    );
    if (validationError) {
      setFileError(validationError);
      return;
    }
    setFileError(null);
    onUpdate({ file, fileName: file.name, storedFileId: null, prepared: null, sourceMode: "upload", libraryMaterial: null });
  }

  function handleDrop(event: DragEvent<HTMLDivElement>) {
    event.preventDefault();
    setDragging(false);
    if (event.dataTransfer.files.length > 1) {
      setFileError(tx(locale, "每次只能选择一个文件，请重新选择。", "Choose one file at a time. Please select again."));
      return;
    }
    selectFile(event.dataTransfer.files?.[0]);
  }

  return (
    <article className="overflow-hidden rounded-[10px] border bg-card">
      <header className="flex items-center justify-between border-b px-4 py-3 sm:px-5">
        <div className="flex min-w-0 items-center gap-2">
          <span className="inline-flex h-7 w-7 items-center justify-center rounded-full bg-blue-50 text-xs font-bold text-primary dark:bg-blue-950/50">{number}</span>
          <p className="truncate text-sm font-semibold text-foreground">{sourceSummary(source, locale)}</p>
        </div>
        <button type="button" disabled={disabled} onClick={onRemove} className="inline-flex h-8 w-8 items-center justify-center rounded-[6px] text-muted-foreground hover:bg-red-50 hover:text-danger disabled:opacity-40" aria-label={tx(locale, "删除这份资料", "Remove this source")}>
          <Trash2 aria-hidden="true" className="h-4 w-4" />
        </button>
      </header>

      <div className="p-3 sm:p-4">
        {referenceStatus === "checking" ? <p role="status" className="mb-3 text-xs text-muted-foreground">{tx(locale, "正在核对已上传文件…", "Checking uploaded files…")}</p> : null}
        {referenceStatus === "missing" ? <p role="alert" className="mb-3 text-xs text-danger">{tx(locale, "原文件已过期、删除或不可用，请重新选择文件或资料库条目。填写的信息仍保留。", "The original file expired, was deleted, or is unavailable. Reselect a file or library item; your form is preserved.")}</p> : null}
        {referenceStatus === "unavailable" ? <p role="alert" className="mb-3 text-xs text-danger">{tx(locale, "暂时无法核对文件，请重试。", "Unable to check the file. Please try again.")} <button type="button" className="underline" onClick={onRetryReference}>{tx(locale, "重试检查", "Retry check")}</button></p> : null}
        {needsFileReselection ? <p role="alert" className="mb-3 text-xs text-warning">{tx(locale, `“${source.fileName}” 仅保留了文件名，请重新选择文件，或从课程资料库选择。`, `Only the filename “${source.fileName}” is retained. Reselect the file or choose it from the course library.`)}</p> : null}
        {source.sourceMode === "upload" && source.storedFileId && referenceStatus === "ready" ? <p role="status" className="mb-3 text-xs text-muted-foreground">{tx(locale, "已上传文件可继续使用。", "Uploaded file is ready to use.")}</p> : null}
        {source.sourceMode === "library" && source.libraryMaterial && referenceStatus === "ready" ? <p role="status" className="mb-3 text-xs text-muted-foreground">{tx(locale, "资料库文件已就绪。", "Library file is ready to use.")}</p> : null}
        <div className={cn("grid gap-2 rounded-[8px] bg-muted/60 p-1", acceptsText ? "grid-cols-3" : "grid-cols-2")}>
          <ModeButton active={source.sourceMode === "upload"} disabled={disabled} onClick={() => onUpdate({ sourceMode: "upload", libraryMaterial: null })} icon={<UploadCloud className="h-4 w-4" />} label={tx(locale, "上传新文件", "Upload File")} />
          {acceptsText ? (
            <ModeButton active={source.sourceMode === "inline_text"} disabled={disabled} onClick={() => onUpdate({ sourceMode: "inline_text", file: null, libraryMaterial: null })} icon={<AlignLeft className="h-4 w-4" />} label={isReference ? tx(locale, "填写标答", "Enter answers") : tx(locale, "自然语言描述", "Describe")} />
          ) : null}
          <ModeButton active={source.sourceMode === "library"} disabled={disabled} onClick={() => onUpdate({ sourceMode: "library", file: null })} icon={<BookOpen className="h-4 w-4" />} label={tx(locale, "课程资料库", "Course Library")} />
        </div>

        {source.role === "problem" && source.sourceMode !== "inline_text" && source.structureMode === "extract_from_source" ? (
          <div className="mt-3 grid grid-cols-2 gap-3">
            <label className="grid gap-1 text-xs font-semibold text-muted-foreground">
              {tx(locale, "页码（选填）", "Pages (optional)")}
              <input placeholder={tx(locale, "PDF 页序号，如 3-5, 8", "PDF positions, e.g. 3-5, 8")} value={source.recognitionPages ?? ""} disabled={disabled} maxLength={160} onChange={(event) => onUpdate({ recognitionPages: event.target.value })} className="h-9 min-w-0 rounded-[7px] border bg-card px-3 text-sm font-normal text-foreground" />
            </label>
            <label className="grid gap-1 text-xs font-semibold text-muted-foreground">
              {tx(locale, "目标题号（选填）", "Question Numbers (optional)")}
              <input placeholder={tx(locale, "如 1.1.5, 1.2.3", "e.g. 1.1.5, 1.2.3")} value={source.recognitionTargets ?? ""} disabled={disabled} maxLength={600} onChange={(event) => onUpdate({ recognitionTargets: event.target.value })} className="h-9 min-w-0 rounded-[7px] border bg-card px-3 text-sm font-normal text-foreground" />
            </label>
            <p className="col-span-2 text-xs leading-5 text-muted-foreground">{tx(locale,
              "留空提取全部习题；填写页码或题号可缩小范围。补充说明中的题号也会用于定位。",
              "Leave blank for all exercises, or enter pages or question IDs to narrow the scope. IDs in additional instructions also guide selection.")}</p>
          </div>
        ) : null}
        {source.sourceMode === "upload" ? (
          <div
            aria-label={tx(locale, `${roleMeta(source.role, locale).sourceLabel}文件上传`, `${roleMeta(source.role, locale).sourceLabel} file upload`)}
            onDragEnter={(event) => { event.preventDefault(); setDragging(true); }}
            onDragOver={(event) => event.preventDefault()}
            onDragLeave={(event) => { if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setDragging(false); }}
            onDrop={handleDrop}
            className={cn("mt-3 flex min-h-[112px] flex-col items-center justify-center rounded-[9px] border border-dashed px-5 text-center transition-colors", dragging ? "border-primary bg-blue-50/60 dark:bg-blue-950/20" : "bg-slate-50/70 dark:bg-slate-950/20")}
          >
            <FileText aria-hidden="true" className="h-6 w-6 text-primary" />
            <p className="mt-1.5 max-w-full truncate text-sm font-semibold text-foreground">{needsFileReselection ? tx(locale, `待重新选择：${source.fileName}`, `Reselect: ${source.fileName}`) : source.file?.name || source.fileName || tx(locale, "拖入或选择文件", "Drop or choose a file")}</p>
            <p className="mt-1 text-xs text-muted-foreground">
              {sourceUploadFormatHint(accepted, maxFileBytes ?? MAX_SOURCE_UPLOAD_BYTES, locale)}
            </p>
            <label className="mt-2 inline-flex h-9 cursor-pointer items-center rounded-[7px] border bg-card px-4 text-xs font-semibold text-foreground hover:bg-muted">
              {source.file || source.storedFileId ? tx(locale, "替换文件", "Replace File") : tx(locale, "选择文件", "Choose File")}
              <input id={`problem-source-file-${source.id}`} type="file" accept={accept} className="sr-only" disabled={disabled} onChange={(event: ChangeEvent<HTMLInputElement>) => { selectFile(event.target.files?.[0]); event.target.value = ""; }} />
            </label>
            {fileError ? <p role="alert" className="mt-2 text-xs font-medium text-danger">{fileError}</p> : null}
          </div>
        ) : source.sourceMode === "inline_text" ? (
          <label className="mt-3 block rounded-[9px] border bg-slate-50/70 p-3 dark:bg-slate-950/20">
            <span className="text-xs font-semibold text-foreground">{isReference ? tx(locale, "按题号填写标答", "Enter reference answers by question number") : tx(locale, "用自然语言描述评分标准", "Describe the grading rubric")}</span>
            <span className="mt-1 block text-[11px] leading-4 text-muted-foreground">
              {isReference ? tx(locale, "请保留原题号。", "Keep the original question numbers.") : tx(locale, "可填写通用规则，也可按题号列出各题的评分标准。", "Enter shared rules or list question-specific rules by number.")}
            </span>
            <textarea
              value={source.inlineText ?? ""}
              disabled={disabled}
              maxLength={12000}
              onChange={(event) => onUpdate({ inlineText: event.target.value })}
              placeholder={isReference ? undefined : tx(locale, "例如：推导过程占 60%，最终结果占 40%；允许等价表达。也可以按题号分别描述。", "Example: Reasoning is 60% and the final answer is 40%. Equivalent expressions are accepted; rules may also be described by question number.")}
              className="mt-2 min-h-[92px] w-full resize-y rounded-[7px] border bg-card px-3 py-2 text-sm font-normal leading-5 text-foreground outline-none focus:border-primary focus:ring-2 focus:ring-primary/15"
            />
          </label>
        ) : (
          <div className="mt-3 rounded-[9px] border p-3">
            <div className="grid gap-3 sm:grid-cols-[150px_minmax(0,1fr)]">
              <select value={source.libraryScope} disabled={disabled} onChange={(event) => onUpdate({ libraryScope: event.target.value as ProblemSourceScope, libraryMaterial: null })} className="h-10 rounded-[7px] border bg-card px-3 text-sm outline-none focus:border-primary">
                <option value="course">{tx(locale, "当前课程", "Current Course")}</option>
                <option value="all">{tx(locale, "全部资料", "All Materials")}</option>
              </select>
              <label className="relative">
                <Search aria-hidden="true" className="pointer-events-none absolute left-3 top-3 h-4 w-4 text-muted-foreground" />
                <input value={librarySearch.draftValue} disabled={disabled} onBlur={librarySearch.handleBlur} onChange={librarySearch.handleChange} onCompositionEnd={librarySearch.handleCompositionEnd} onCompositionStart={librarySearch.handleCompositionStart} placeholder={tx(locale, "搜索资料名称", "Search materials")} className="h-10 w-full rounded-[7px] border bg-card pl-9 pr-3 text-sm outline-none focus:border-primary" />
              </label>
            </div>
            {!hasTaskCourse && source.libraryScope === "course" ? <p className="mt-3 text-xs text-warning">{tx(locale, "当前任务未选择课程，请改选全部资料。", "This task has no course; choose all materials.")}</p> : null}
            <div className="mt-3 max-h-44 overflow-y-auto rounded-[7px] border">
              {libraryQuery.isError && <p role="alert" className="px-4 py-2 text-xs text-danger">
                {tx(locale, "暂时无法读取资料库。", "Unable to load the course library. ")}
                <button type="button" className="underline" disabled={disabled || libraryLoading} onClick={() => void libraryQuery.refetch()}>
                  {tx(locale, "重新读取资料库", "Reload library")}
                </button>
              </p>}
              {libraryLoading ? <p className="px-4 py-6 text-center text-xs text-muted-foreground">{tx(locale, "正在读取资料库…", "Loading library…")}</p> : libraryItems.length ? libraryItems.map((material) => (
                <button key={material.material_id} type="button" disabled={disabled} onClick={() => onUpdate({ libraryMaterial: material })} className={cn("flex w-full items-center justify-between gap-3 border-b px-4 py-3 text-left text-sm last:border-b-0", source.libraryMaterial?.material_id === material.material_id ? "bg-blue-50 text-primary dark:bg-blue-950/20" : "hover:bg-muted/50")}>
                  <span className="truncate font-medium">{material.filename}</span>
                  <span className="shrink-0 text-[11px] text-muted-foreground">{formatFileSize(material.size_bytes)}</span>
                </button>
              )) : !libraryQuery.isError && <p className="px-4 py-6 text-center text-xs text-muted-foreground">{tx(locale, "没有匹配资料", "No matching material")}</p>}
            </div>
          </div>
        )}

        {source.role === "problem" && (
          <div className="mt-3 grid gap-3 border-t pt-3 sm:grid-cols-[220px_minmax(0,1fr)]">
            <div>
              <p className="text-xs font-semibold text-muted-foreground">
                {tx(locale, "文件结构", "File Structure")}
              </p>
              <div className="mt-2 grid grid-cols-2 gap-2">
                <StructureButton active={source.structureMode === "organized"} disabled={disabled} onClick={() => onUpdate({ structureMode: "organized" })}>{tx(locale, "已按题整理", "Organized")}</StructureButton>
                <StructureButton active={source.structureMode === "extract_from_source"} disabled={disabled} onClick={() => onUpdate({ structureMode: "extract_from_source" })}>{tx(locale, "从原文提取", "Extract")}</StructureButton>
              </div>
            </div>
            {source.structureMode === "extract_from_source" ? (
              <label className="grid gap-2 text-xs font-semibold text-muted-foreground">
                {tx(locale, "补充说明（选填）", "Additional instructions (optional)")}
                <textarea value={source.extractionHint} disabled={disabled} maxLength={1200} onChange={(event) => onUpdate({ extractionHint: event.target.value })} placeholder={tx(locale, "例如：第 3 章习题 1–8，保留完整题干和图表", "Example: Chapter 3, exercises 1–8, including complete conditions and diagrams")} className="min-h-[74px] resize-y rounded-[7px] border bg-card px-3 py-2 text-sm font-normal leading-5 text-foreground outline-none focus:border-primary focus:ring-2 focus:ring-primary/15" />
              </label>
            ) : <p className="self-end pb-1 text-xs leading-5 text-muted-foreground">{tx(locale, "系统按明确题号匹配到同一道题。", "Content is matched by explicit question numbers.")}</p>}
          </div>
        )}

        {source.sourceMode === "upload" ? (
          <label className="mt-3 inline-flex items-center gap-2 text-xs text-muted-foreground">
            <input type="checkbox" checked={source.saveToLibrary && canSaveToLibrary} disabled={disabled || !canSaveToLibrary} onChange={(event) => onUpdate({ saveToLibrary: event.target.checked })} className="h-4 w-4 rounded border-border accent-primary" />
            {tx(locale, "同时保存到课程资料库", "Also save to course library")}
            {!canSaveToLibrary || source.saveToLibrary ? <span>{librarySourceFormatHint(locale)}</span> : null}
          </label>
        ) : null}
      </div>
    </article>
  );
}

function ModeButton({ active, disabled, onClick, icon, label }: { active: boolean; disabled: boolean; onClick: () => void; icon: ReactNode; label: string }) {
  return <button type="button" disabled={disabled} onClick={onClick} className={cn("inline-flex h-9 items-center justify-center gap-2 rounded-[6px] text-xs font-semibold transition", active ? "bg-card text-primary shadow-sm" : "text-muted-foreground hover:text-foreground")}>{icon}{label}</button>;
}

function StructureButton({ active, disabled, onClick, children }: { active: boolean; disabled: boolean; onClick: () => void; children: ReactNode }) {
  return <button type="button" disabled={disabled} onClick={onClick} className={cn("h-9 rounded-[7px] border px-2 text-xs font-semibold transition", active ? "border-primary bg-blue-50 text-primary dark:bg-blue-950/20" : "bg-card text-muted-foreground hover:bg-muted")}>{children}</button>;
}

function StartRequirementsDialog({
  open,
  needsByok,
  needsProblemSource,
  returnTo,
  routeState,
  locale,
  onClose,
  onGoToProblems,
}: {
  open: boolean;
  needsByok: boolean;
  needsProblemSource: boolean;
  returnTo: string;
  routeState: AddProblemsRouteState;
  locale: string;
  onClose: () => void;
  onGoToProblems: () => void;
}) {
  const byokActionRef = useRef<HTMLAnchorElement>(null);
  const problemActionRef = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (!open) return;
    const frame = window.requestAnimationFrame(() => (byokActionRef.current ?? problemActionRef.current)?.focus());
    const onKey = (event: KeyboardEvent) => { if (event.key === "Escape") onClose(); };
    document.addEventListener("keydown", onKey);
    return () => { window.cancelAnimationFrame(frame); document.removeEventListener("keydown", onKey); };
  }, [onClose, open]);
  if (!open) return null;
  const requirementCount = Number(needsProblemSource) + Number(needsByok);
  return (
    <div className="fixed inset-0 z-[90] flex items-center justify-center bg-slate-950/35 p-5" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) onClose(); }}>
      <div role="dialog" aria-modal="true" aria-labelledby="start-requirements-title" className="w-full max-w-[480px] rounded-[10px] border bg-card p-6 shadow-xl">
        <span className="flex h-10 w-10 items-center justify-center rounded-full bg-blue-50 text-primary dark:bg-blue-950/50">
          {needsProblemSource ? <FileText aria-hidden="true" className="h-5 w-5" /> : <KeyRound aria-hidden="true" className="h-5 w-5" />}
        </span>
        <h2 id="start-requirements-title" className="mt-4 text-lg font-bold text-foreground">
          {tx(locale, `开始前还需要完成 ${requirementCount} 项`, `${requirementCount} requirement${requirementCount === 1 ? "" : "s"} remaining`)}
        </h2>
        <div className="mt-4 space-y-3">
          {needsProblemSource ? (
            <div className="rounded-[8px] border bg-slate-50 px-4 py-3 dark:bg-slate-950/30">
              <p className="text-sm font-semibold text-foreground">{tx(locale, "上传题目", "Add Questions")}</p>
              <p className="mt-1 text-xs leading-5 text-muted-foreground">{tx(locale, "至少选择一份题目文件，或从课程资料库选择题目来源。其他三类资料仍可留空。", "Choose at least one question file or a question source from the course library. The other material types may remain empty.")}</p>
            </div>
          ) : null}
          {needsByok ? (
            <div className="rounded-[8px] border bg-slate-50 px-4 py-3 dark:bg-slate-950/30">
              <p className="text-sm font-semibold text-foreground">{tx(locale, "启用 BYOK 模型", "Enable a BYOK Model")}</p>
              <p className="mt-1 text-xs leading-5 text-muted-foreground">{tx(locale, "识别题干、补全标答和生成评分标准需要模型；往返配置时当前草稿会保留。", "Reading question text and generating reference answers and rubrics require a model. Your draft is preserved while you configure BYOK.")}</p>
            </div>
          ) : null}
        </div>
        <div className="mt-6 flex flex-col-reverse gap-2 sm:flex-row sm:flex-wrap sm:justify-end">
          <button type="button" onClick={onClose} className="h-10 rounded-[8px] border px-4 text-sm font-semibold text-foreground hover:bg-muted">{tx(locale, "暂不处理", "Not Now")}</button>
          {needsProblemSource ? <button ref={problemActionRef} type="button" onClick={onGoToProblems} className="inline-flex h-10 items-center justify-center rounded-[8px] border px-4 text-sm font-semibold text-foreground hover:bg-muted">{tx(locale, "上传题目", "Add Questions")}</button> : null}
          {needsByok ? <Link ref={byokActionRef} to={`/settings/byok?returnTo=${encodeURIComponent(returnTo)}`} state={routeState} className="inline-flex h-10 items-center justify-center rounded-[8px] bg-primary px-4 text-sm font-semibold text-primary-foreground hover:opacity-90">{tx(locale, "前往 BYOK", "Open BYOK")}</Link> : null}
        </div>
      </div>
    </div>
  );
}

function sourceHasValue(source: SourceDraft) {
  if (source.sourceMode === "upload") return Boolean(source.file || source.storedFileId);
  if (source.sourceMode === "inline_text") return Boolean(source.inlineText?.trim());
  return Boolean(source.libraryMaterial);
}

function sourceSummary(source: SourceDraft, locale: string) {
  if (source.sourceMode === "upload" && (source.file || source.fileName)) return source.file?.name || source.fileName;
  if (source.sourceMode === "library" && source.libraryMaterial) return source.libraryMaterial.filename;
  if (source.sourceMode === "inline_text" && source.inlineText?.trim()) return source.role === "reference_answer"
    ? tx(locale, "标答文本", "Reference answer text") : tx(locale, "自然语言评分标准", "Natural-language rubric");
  return roleMeta(source.role, locale).sourceLabel;
}

function roleMeta(role: PreparationSourceRole, locale: string) {
  const zh = {
    problem: { title: "题目文件（必填）", shortTitle: "题目", sourceLabel: "题目来源", addLabel: "添加题目", description: "上传一份题目文件，或从课程资料库选择一份。" },
    reference_answer: { title: "标答 / 解答（可选）", shortTitle: "标答", sourceLabel: "标答来源", addLabel: "添加标答", description: "可上传文件、选择资料库文件或直接填写标答。系统按本次作业的题号匹配。" },
    rubric: { title: "评分标准（可选）", shortTitle: "评分标准", sourceLabel: "评分标准来源", addLabel: "添加评分标准", description: "上传一份文件、选择一份资料库文件，或直接描述评分标准。" },
    programming_tests: { title: "编程题测试资料（可选）", shortTitle: "测试样例", sourceLabel: "测试资料来源", addLabel: "添加测试资料", description: "仅编程题使用，最多一个来源。一份资料可包含多道题、多组测试用例。" },
  } as const;
  const en = {
    problem: { title: "Question File (Required)", shortTitle: "Questions", sourceLabel: "Question source", addLabel: "Add Question Source", description: "Upload one question file or choose one from the course library." },
    reference_answer: { title: "Reference Answers / Solutions (Optional)", shortTitle: "Reference Answers", sourceLabel: "Reference answer source", addLabel: "Add Reference Answer Source", description: "Upload a file, choose a library file, or enter answers. Answers are matched to the assigned question numbers." },
    rubric: { title: "Grading Rubric (Optional)", shortTitle: "Rubrics", sourceLabel: "Rubric source", addLabel: "Add Rubric Source", description: "Upload one file, choose one library file, or describe the grading rubric." },
    programming_tests: { title: "Programming Tests (Optional)", shortTitle: "Test Cases", sourceLabel: "Programming test source", addLabel: "Add Programming Tests", description: "For programming questions only. Choose one source containing cases for one or more questions." },
  } as const;
  return locale === "zh-CN" ? zh[role] : en[role];
}

function formatFileSize(value?: number | null) {
  if (!value || value <= 0) return "—";
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${Math.round(value / 1024)} KB`;
  return `${(value / (1024 * 1024)).toFixed(1)} MB`;
}

function useDebouncedValue(value: string, delay: number) {
  const [debounced, setDebounced] = useState(value);
  useEffect(() => {
    const timeout = window.setTimeout(() => setDebounced(value), delay);
    return () => window.clearTimeout(timeout);
  }, [delay, value]);
  return debounced;
}

function getPreparationRecoveryAction({
  info,
  failure,
  routeState,
  locale,
  onRetry,
  onRefresh,
  onOpenSource,
}: {
  info: ReturnType<typeof classifyRecoverableError>;
  failure: PreparationFailure;
  routeState: AddProblemsRouteState;
  locale: string;
  onRetry: () => void;
  onRefresh: () => void;
  onOpenSource: (role: PreparationSourceRole, sourceId?: string, clearLibrary?: boolean) => void;
}): RecoveryAction {
  if ([
    "provider_vision_not_supported",
    "provider_model_not_found",
    "provider_request_rejected",
  ].includes(getAPIErrorCode(failure.error) ?? "")) {
    return {
      label: info.actionLabel,
      onClick: () => document.getElementById("question-recognition-provider")?.focus(),
    };
  }
  if (info.actionKind === "byok" && info.actionHref) {
    return { label: info.actionLabel, href: info.actionHref, state: routeState };
  }
  if (info.actionKind === "reupload") {
    return {
      label: info.actionLabel,
      onClick: () => onOpenSource(failure.sourceRole ?? "problem", failure.sourceId),
    };
  }
  if (info.actionKind === "reselect") {
    return {
      label: info.actionLabel,
      onClick: () => onOpenSource(failure.sourceRole ?? "problem", failure.sourceId, true),
    };
  }
  if (info.actionKind === "refresh") {
    return { label: info.actionLabel, onClick: onRefresh };
  }
  return { label: info.actionLabel || tx(locale, "重新尝试", "Try again"), onClick: onRetry };
}

function validateScorePolicy(
  draft: ScorePolicyDraft,
  locale: string,
  maximumMaxScore: number,
): { value: QuestionScorePolicyInput; error: null } | { value: null; error: string } {
  if (draft.mode === "default_10") {
    return { value: { mode: "default_10" }, error: null };
  }
  if (draft.mode === "per_question") {
    const instruction = draft.perQuestionText.trim();
    if (!instruction) {
      return {
        value: null,
        error: tx(locale, "已选择“每题满分不同”，请按题号填写每题满分。", "Describe each maximum score by question number, or turn off “Different score per question”."),
      };
    }
    return {
      value: { mode: "per_question", perQuestionText: instruction },
      error: null,
    };
  }
  const maxScore = Number(draft.uniformMaxScore);
  if (!Number.isFinite(maxScore) || maxScore <= 0 || maxScore > maximumMaxScore) {
    return {
      value: null,
      error: tx(locale, `每题满分必须大于 0 且不超过 ${maximumMaxScore}。`, `The maximum score must be greater than 0 and no more than ${maximumMaxScore}.`),
    };
  }
  return {
    value: { mode: "uniform", uniformMaxScore: maxScore },
    error: null,
  };
}

function tx(locale: string, zh: string, en: string) {
  return locale === "zh-CN" ? zh : en;
}
