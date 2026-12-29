import { effortLabels } from "@/components/models/ByokModelSelect";
import { skipToken, useQuery, useQueryClient } from "@tanstack/react-query";
import { collectionDraft, gradingModeLabel } from "@/components/tasks/CollectionSetup";
import { postJSON } from "@/api/client";
import { taskKeys } from "@/api/hooks/keys";
import { useByokConnections } from "@/api/hooks/byok";
import { ByokModelSelect } from "@/components/models/ByokModelSelect";
import { KNOWLEDGE_SOURCE_EXTENSIONS, knowledgeUploadFormatHint, knowledgeUploadMaxBytes, sourceUploadValidationError } from "@/lib/sourceUploadPolicy";
import { userFacingError } from "@/lib/taskActionGuards";
import { ManualReviewLoader } from "@/components/tasks/ManualReviewButton";
import { LOW_CONFIDENCE_THRESHOLD } from "@/lib/confidencePolicy";
import { demoLockedText } from "@/lib/frontierFixtures";
import { taskWorkspacePath } from "@/lib/frontierSession";
import { useFrontierWorkspace } from "@/lib/frontierContext";
import { gradingDraftVersionsMatch, gradingEditorVersion } from "@/lib/editorVersions";
import { useDraftProtection } from "@/hooks/useDraftProtection";
import { useDraftLeave } from "@/hooks/useDraftLeave";
import {
  ArrowLeft,
  BookOpen,
  ChevronDown,
  ChevronRight,
  ExternalLink,
  FilePlus2,
  LoaderCircle,
  Search,
  Settings,
  Settings2,
  Trash2,
  Upload,
} from "lucide-react";
import { useEffect, useMemo, useRef, useState, type CSSProperties, type ReactNode } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { getAPIErrorCode, normalizeAPIError } from "@/api/client";
import {
  useCourseMaterials,
  useDeleteKBDoc,
  useGradingSetup,
  useKBDocs,
  useSaveGradingSetup,
  useUploadKBDoc,
} from "@/api/hooks";
import { NewTaskStepper } from "@/components/new-task/NewTaskStepper";
import { UnsavedChangesDialog } from "@/components/ui/UnsavedChangesDialog";
import { RecoverableActionState } from "@/components/ui/RecoverableActionState";
import { useI18n } from "@/i18n/I18nProvider";
import type { Locale } from "@/i18n/messages";
import { cn } from "@/lib/cn";
import { gradingSetupText, type GradingSetupCopyKey } from "@/lib/gradingSetupCopy";
import {
  isKnowledgeStorageQuotaExceeded,
  knowledgeStorageQuotaCopy,
} from "@/lib/knowledgeStorage";
import { enabledStageProviders, modelDisplayName, sortByProvider } from "@/lib/modelPresentation";
import { classifyRecoverableError, isWorkflowRevisionConflictCode } from "@/lib/taskActionGuards";
import { canTaskBeRegraded, getSafeTaskReturnTo, getTaskGradingSetupHref } from "@/lib/taskFlow";
import type {
  GradingAggregationMethod,
  GradingFeedbackLanguage,
  GradingFeedbackLength,
  GradingFeedbackTone,
  GradingKnowledgeScope,
  GradingSetup,
  GradingSetupExpert,
} from "@/types";

// TaskGradingSetup accepts up to eight selected providers, including the primary.
const MAX_GRADING_MODELS = 8;
const SAMPLE_OPTIONS = [1, 2, 3, 4, 5] as const;

export function GradingSetupPage() { const { taskId, jobId } = useParams(); return <GradingSetupPageForm key={`${taskId}:${jobId ?? ""}`} />; }
function GradingSetupPageForm() {
  const { taskId } = useParams();
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const collecting = searchParams.get("for") === "collection";
  const client = useQueryClient();
  // Keep the reviewed roster in memory while the teacher configures grading.
  useQuery({ queryKey: collectionDraft(taskId || ""), queryFn: skipToken });
  const { locale } = useI18n();
  const setupQuery = useGradingSetup(taskId);
  const byok = useByokConnections();
  const connections = byok.data?.filter((connection) => connection.enabled !== false);
  const saveSetup = useSaveGradingSetup();
  const appliedServerKeyRef = useRef<string | null>(null);
  const conflictServerKeyRef = useRef<string | null>(null);
  const initialSetupRef = useRef<string | null>(null);
  const leave = useDraftLeave();
  const preserveSyncNoticeRef = useRef(false);
  const [setup, setSetup] = useState<GradingSetup | null>(null);
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [saveFailure, setSaveFailure] = useState<unknown>(null);
  const [showActionHelp, setShowActionHelp] = useState(false);
  const [syncNoticeKey, setSyncNoticeKey] = useState<GradingSetupCopyKey | null>(null);
  const [savingServerKey, setSavingServerKey] = useState<string | null>(null);
  const [editingRow, setEditingRow] = useState<string | null>(null);
  const [addingExpert, setAddingExpert] = useState(false);
  const modelSelectionPending = editingRow !== null || addingExpert;
  const isSaving = saveSetup.isPending || savingServerKey !== null;

  const response = setupQuery.data;
  const isRegrading = canTaskBeRegraded(response?.task_status);
  const returnTo = taskId
    ? getSafeTaskReturnTo(taskId, searchParams.get("returnTo"))
    : null;
  const setupHref = taskId ? getTaskGradingSetupHref(taskId, returnTo ?? undefined) : null;
  const backHref = collecting ? "/tasks/" + taskId + "/submissions/upload?mode=student" : taskId ? returnTo ?? `/tasks/${taskId}/submissions` : "/";
  const pickerExperts = useMemo(() => sortByProvider(enabledStageProviders(response?.available_experts, "llm"))
    .map(({ verification_status: _status, scope: _scope, ...expert }) => expert), [response?.available_experts]);
  const canChooseModel = Boolean(connections?.length || pickerExperts.length);
  const serverSetup = useMemo(() => {
    if (!response) return null;
    return response.grading_setup ?? response.suggested_setup ?? (canChooseModel ? {
      schema_version: 1, selected_provider_ids: [], primary_provider_id: "", aggregation_method: "single",
      expert_weights: {}, multi_sample_n: 1, knowledge_scope: response.knowledge.task_doc_count ? "all_task_docs" : "none",
      feedback_tone: "neutral", feedback_length: "medium", feedback_language: response.default_feedback_language ?? "zh",
      suggest_corrections: true, low_confidence_threshold: LOW_CONFIDENCE_THRESHOLD,
    } satisfies GradingSetup : null);
  }, [response, canChooseModel]);
  const serverKey = gradingEditorVersion(response);

  const serializedSetup = setup ? serializeSetup(setup) : null;
  const isDirty = serializedSetup !== null
    && initialSetupRef.current !== null
    && serializedSetup !== initialSetupRef.current;

  useEffect(() => {
    // The mutation publishes its response before draft cleanup completes.
    // Acknowledge that save before checking for external editor changes.
    if (savingServerKey !== null) return;
    if (!response || !serverKey || (appliedServerKeyRef.current === serverKey && (setup || !serverSetup))) return;

    if (appliedServerKeyRef.current !== null && (isDirty || modelSelectionPending)) {
      if (conflictServerKeyRef.current !== serverKey) {
        conflictServerKeyRef.current = serverKey;
        setSyncNoticeKey((current) => current ?? "serverChangedWhileEditing");
      }
      return;
    }

    appliedServerKeyRef.current = serverKey;
    conflictServerKeyRef.current = null;
    const preserveSyncNotice = preserveSyncNoticeRef.current;
    preserveSyncNoticeRef.current = false;
    const nextSetup = serverSetup ? cloneSetup(serverSetup) : null;
    setSetup(nextSetup);
    initialSetupRef.current = nextSetup ? serializeSetup(nextSetup) : null;
    setActionError(null);
    if (!preserveSyncNotice) setSyncNoticeKey(null);
    setAddingExpert(false);
  }, [isDirty, modelSelectionPending, response, serverKey, serverSetup, savingServerKey, setup]);

  const localDraft = useDraftProtection({ scope: `grading:${taskId}:${response?.task_id ?? ""}`, value: { setup, advancedOpen }, baseline: { setup: serverSetup ? cloneSetup(serverSetup) : null, advancedOpen: false }, version: savingServerKey ?? serverKey, versionsMatch: gradingDraftVersionsMatch, enabled: Boolean(response && setup), busy: isSaving || modelSelectionPending, onRestore: (draft) => { setSetup(draft.setup ? cloneSetup(draft.setup) : null); setAdvancedOpen(draft.advancedOpen); } });

  const expertsById = useMemo(
    () => new Map((response?.available_experts ?? []).map((expert) => [expert.provider_id, expert])),
    [response?.available_experts],
  );
  const selectedExperts = useMemo(
    () => (setup?.selected_provider_ids ?? []).flatMap((providerId) => {
      const expert = expertsById.get(providerId);
      return expert ? [expert] : [];
    }),
    [expertsById, setup?.selected_provider_ids],
  );
  const usesSharedPool = selectedExperts.some((expert) => expert.is_shared);
  const selectedIds = setup?.selected_provider_ids ?? [];
  const rowIds = addingExpert || !selectedIds.length ? [...selectedIds, ""] : selectedIds;
  const modelsValid = selectedIds.length > 0 && selectedExperts.length === selectedIds.length
    && selectedExperts.every(expert => expert.enabled && expert.provider_kind !== "ocr");
  const canAddExpert = !addingExpert && !usesSharedPool && selectedIds.length < MAX_GRADING_MODELS
    && (Boolean(connections?.length) || pickerExperts.some(expert => !expert.is_shared && !selectedIds.includes(expert.provider_id)));
  const validationMessage = setup && response
    ? validateSetup(setup, response.available_experts, response.knowledge.scope_options, locale)
    : gradingSetupText(locale, "invalidForm");
  const saveBlockingIssue = response?.readiness.blocking_issues.find(
    (issue) => issue === "workflow_busy" || issue === "grading_setup_locked",
  );
  const startBlockingIssue = collecting ? saveBlockingIssue : saveBlockingIssue ?? response?.readiness.blocking_issues.find(
    (issue) => issue !== "grading_setup_required"
      && !(isRegrading && issue === "invalid_state"),
  );
  const startBlockingMessage = startBlockingIssue
    ? readinessMessage(startBlockingIssue, locale)
    : null;
  const actionDisabled = !taskId
    || !setup
    || modelSelectionPending || isSaving;

  function updateSetup(updater: (current: GradingSetup) => GradingSetup) {
    setActionError(null);
    setSetup((current) => current ? updater(current) : current);
  }

  // A freshly bound API-key model may not be in the grading catalog yet.
  async function ensureGradingModel(providerId: string) {
    if (expertsById.get(providerId)?.enabled) return;
    const { data } = await setupQuery.refetch({ throwOnError: true });
    if (!data?.available_experts.some(expert => expert.provider_id === providerId && expert.enabled && expert.provider_kind !== "ocr")) {
      throw new Error("byok_model_unavailable");
    }
  }

  function selectModel(previousId: string, providerId: string) {
    updateSetup(current => {
      const ids = current.selected_provider_ids;
      const nextIds = previousId ? ids.map(id => id === previousId ? providerId : id) : [...ids, providerId];
      const weights = current.expert_weights;
      const withWeights = weights && previousId in weights
        ? { ...current, expert_weights: { ...weights, [providerId]: weights[previousId] } }
        : current;
      return applyProviderSelection(withWeights, nextIds, expertsById);
    });
    if (!previousId) setAddingExpert(false);
  }

  function removeExpert(providerId: string) {
    if (!providerId) {
      setAddingExpert(false);
      return;
    }
    updateSetup(current => applyProviderSelection(current, current.selected_provider_ids.filter(id => id !== providerId), expertsById));
  }

  async function handleSubmit() {
    if (isSaving || modelSelectionPending) return;
    setSaveFailure(null);
    if (!taskId || !response || !setup || validationMessage || saveBlockingIssue) {
      setActionError(validationMessage ?? startBlockingMessage ?? gradingSetupText(locale, "invalidForm"));
      setShowActionHelp(true);
      return;
    }

    setActionError(null);
    if (localDraft.conflict) return;
    const draft = collecting ? client.getQueryData<FormData>(collectionDraft(taskId)) : null;
    if (collecting && !draft) {
      setActionError(locale === "zh-CN" ? "请返回学生提交页面重新核对名单和截止时间。" : "Return to student submissions and check the roster again.");
      return;
    }
    if (collecting) {
      const zh = locale === "zh-CN";
      const models = selectedExperts.map(model => {
        const effort = model.reasoning_effort ? effortLabels[model.reasoning_effort][zh ? 0 : 1] : (zh ? "默认" : "Default");
        return (model.display_name || model.model) + (zh ? " · 推理强度 " : " · Reasoning ") + effort;
      });
      const notice = zh
        ? "确认全班使用此批改配置并生成作业码？发码后题目、评分依据、模型、推理强度和反馈设置将锁定，所有批改使用你的额度。"
        : "Use these settings for the class and create a code? Questions, grading basis, models, reasoning and feedback settings will lock. Grading uses your quota.";
      const mode = gradingModeLabel(draft?.get("allow_student_grading") === "true", zh);
      if (!window.confirm(mode + "\n" + models.join("\n") + "\n\n" + notice)) return;
    }
    setSavingServerKey(serverKey);
    try {
      const savedResponse = await saveSetup.mutateAsync({
        taskId,
        expectedWorkflowRevision: response.workflow_revision,
        gradingSetup: cloneSetup(setup),
      });
      if (!localDraft.isCurrent()) return;
      if (draft) {
        draft.set("revision", String(savedResponse.workflow_revision));
        await postJSON("/tasks/" + taskId + "/collection", draft);
        client.removeQueries({queryKey: collectionDraft(taskId)});
        void client.invalidateQueries({ queryKey: taskKeys.all, refetchType: "none" });
      }
      appliedServerKeyRef.current = gradingEditorVersion(savedResponse);
      initialSetupRef.current = serializeSetup(savedResponse.grading_setup ?? setup);
      conflictServerKeyRef.current = null;
      setSyncNoticeKey(null);
      if (!await localDraft.clear({ setup, advancedOpen })) return;
      if (!localDraft.isCurrent()) return;
      leave.discardAndLeave(() => {
        navigate(collecting ? "/tasks/" + taskId + "/submission-code" : "/tasks/" + taskId + "/grading/preflight");
        if (collecting) void client.invalidateQueries({ queryKey: taskKeys.all });
      });
    } catch (error) {
      setSaveFailure(error);
      const normalized = normalizeAPIError(error);
      const code = getAPIErrorCode(normalized) ?? "";
      if (collecting && code === "invalid_deadlines") {
        setActionError(locale === "zh-CN" ? "提交时间已过或顺序有误。请返回上一步调整时间，名单会保留。" : "Return to the previous step to adjust deadlines. Your roster is kept.");
        return;
      }
      if (isWorkflowRevisionConflictCode(code)) {
        preserveSyncNoticeRef.current = true;
        setSyncNoticeKey("staleReloaded");
        await setupQuery.refetch();
        setActionError(null);
        setSyncNoticeKey("staleReloaded");
        return;
      }
      if (["provider_not_enabled", "primary_provider_not_selected", "invalid_provider_count"].includes(code)) {
        await setupQuery.refetch();
      }
      setActionError(localizeSaveError(normalized, locale));
    } finally {
      setSavingServerKey(null);
    }
  }

  return (
    <div className="min-w-0 w-full max-w-[1300px]">
      <h1 className="min-h-9 break-words text-[30px] font-bold leading-9 tracking-[-0.02em] text-foreground">
        {gradingSetupText(locale, "title")}
      </h1>
      <NewTaskStepper currentStep={5} collecting={collecting} />

      <section data-draft-width="1190" className="mx-auto mt-[35px] w-full max-w-[1190px] rounded-[12px] border bg-card px-5 pb-5 pt-5 sm:min-h-[620px] sm:px-10 sm:pb-6 sm:pt-6">
        {!taskId ? (
          <CenteredState
            title={gradingSetupText(locale, "taskMissingTitle")}
            description={gradingSetupText(locale, "taskMissingDescription")}
            action={<Link className="font-semibold text-primary hover:underline" to={taskWorkspacePath(taskId)}>{gradingSetupText(locale, "backToQuestions")}</Link>}
          />
        ) : setupQuery.isLoading ? (
          <div className="flex min-h-[450px] items-center justify-center" aria-busy="true" aria-label={gradingSetupText(locale, "loading")}>
            <LoaderCircle aria-hidden="true" className="h-7 w-7 animate-spin text-primary" />
          </div>
        ) : setupQuery.isError ? (
          <RecoverableActionState info={classifyRecoverableError(setupQuery.error, { locale, taskId })} locale={locale} workflowRecovery={{ retry: { onClick: () => void setupQuery.refetch() }, configurationHref: backHref }} />
        ) : response && !setup ? (
          <ModelRequiredState
            locale={locale}
            setupHref={setupHref ?? `/tasks/${taskId}/grading-setup`}
            backHref={backHref}
            hasReturnTo={Boolean(returnTo)}
          />
        ) : response && setup ? (
          <form className="flex h-full min-h-0 flex-col" onSubmit={(event) => { event.preventDefault(); void handleSubmit(); }}>
            <fieldset
              disabled={Boolean(saveBlockingIssue) || isSaving}
              className={cn("min-h-0 min-w-0 flex-1 border-0 p-0", saveBlockingIssue && "opacity-70")}
            >
              <div className="min-h-0">
                <h2 className="text-[20px] font-bold leading-7 text-foreground">
                  {locale === "zh-CN" ? "模型与资料" : "Models & materials"}
                </h2>
                {isRegrading ? (
                  <p role="status" className="mt-2 rounded-[7px] bg-blue-50 px-3 py-2 text-[12px] leading-5 text-primary dark:bg-blue-950/25">
                    {gradingSetupText(locale, "regradeNotice")}
                  </p>
                ) : null}

                <div id="grading-model-selection" tabIndex={-1} className="mt-3">
                  <Link to={`/settings/byok?returnTo=${encodeURIComponent(setupHref ?? `/tasks/${taskId}/grading-setup`)}`} className="mb-2 inline-flex text-sm font-semibold text-primary underline underline-offset-2">
                    {gradingSetupText(locale, "configureModels")}
                  </Link>
                  {rowIds.map((providerId, index) => {
                    const primary = index === 0;
                    const rowKey = primary ? "grading-byok" : `grading-byok-${index}`;
                    const expert = expertsById.get(providerId);
                    const unavailable = providerId && (!expert?.enabled || expert.provider_kind === "ocr");
                    const locked = editingRow !== null && editingRow !== rowKey;
                    return <fieldset key={rowKey} disabled={locked} className="mb-3 min-w-0">
                      <legend className="mb-1 text-[14px] font-semibold text-foreground">
                        {primary ? gradingSetupText(locale, "primaryModel") : `${gradingSetupText(locale, "expertModel")} ${index}`}
                      </legend>
                      {unavailable && <p className="mb-1 text-xs text-danger">
                        {expert ? modelDisplayName(expert) : gradingSetupText(locale, "invalidModelTitle")}
                      </p>}
                      <ByokModelSelect
                        id={rowKey}
                        locale={locale} connections={connections ?? []}
                        experts={rowIds.length === 1 ? pickerExperts : pickerExperts.filter(candidate => !candidate.is_shared)}
                        excludedProviderIds={selectedIds.filter(id => id !== providerId)}
                        value={providerId}
                        beforeApply={ensureGradingModel}
                        onApplyingChange={pending => setEditingRow(current => pending ? rowKey : current === rowKey ? null : current)}
                        onChange={id => selectModel(providerId, id)}
                      />
                      {!primary && <button type="button" onClick={() => removeExpert(providerId)}
                        className="mt-1 inline-flex items-center gap-1 text-xs font-semibold text-muted-foreground hover:text-danger">
                        <Trash2 aria-hidden="true" className="h-4 w-4" />{gradingSetupText(locale, "removeExpert")}
                      </button>}
                    </fieldset>;
                  })}
                  {usesSharedPool && <p className="text-xs text-muted-foreground">{gradingSetupText(locale, "sharedPoolRestriction")}</p>}
                  {canAddExpert && (
                    <button type="button" disabled={modelSelectionPending || !modelsValid}
                      onClick={() => setAddingExpert(true)}
                      className="inline-flex h-9 items-center rounded-[8px] border bg-card px-3 text-sm font-semibold text-foreground hover:bg-muted disabled:opacity-50">
                      {gradingSetupText(locale, "addExpert")}
                    </button>
                  )}
                  <AggregationSection locale={locale} experts={response.available_experts} setup={setup}
                    onAggregationChange={(aggregationMethod) => updateSetup((current) => ({ ...current, aggregation_method: aggregationMethod, multi_sample_n: 1 }))}
                    onWeightsChange={(expertWeights) => updateSetup((current) => ({ ...current, expert_weights: expertWeights }))}
                  />
                </div>

                <div className="mt-5">
                  <KnowledgeSection
                    locale={locale}
                    taskId={taskId}
                    value={setup.knowledge_scope}
                    onChange={(knowledgeScope) => updateSetup((current) => ({ ...current, knowledge_scope: knowledgeScope }))}
                  />
                </div>

                <div className="my-3 h-px bg-border sm:-mx-5" />

                <div id="grading-strategy-settings" tabIndex={-1}>
                  <StrategySection
                    locale={locale}
                    setup={setup}
                    advancedOpen={advancedOpen}
                    usesSharedPool={usesSharedPool}
                    onAdvancedToggle={() => setAdvancedOpen((current) => !current)}
                    onChange={updateSetup}
                  />
                </div>
              </div>
            </fieldset>

            <div className="shrink-0 space-y-1.5" aria-live="polite">
              {syncNoticeKey ? <p className="mt-2 rounded-[6px] bg-amber-50 px-3 py-1.5 text-[11px] leading-4 text-amber-800 dark:bg-amber-950/20 dark:text-amber-200">{gradingSetupText(locale, syncNoticeKey)}</p> : null}
              {validationMessage ? <p role="alert" className="mt-2 text-[11px] leading-4 text-danger">{validationMessage}</p> : null}
              {startBlockingMessage && startBlockingMessage !== validationMessage ? (
                <p role="status" className="mt-2 rounded-[6px] bg-amber-50 px-3 py-1.5 text-[11px] leading-4 text-amber-800 dark:bg-amber-950/20 dark:text-amber-200">
                  {startBlockingMessage}
                </p>
              ) : null}
              {actionError && actionError !== validationMessage ? <p role="alert" className="mt-2 text-[11px] leading-4 text-danger">{actionError}</p> : null}
        {response?.task_status === "error" || response?.task_status === "grading_paused" ? <ManualReviewLoader taskId={taskId} stage="grading" /> : null}
              {saveFailure ? <RecoverableActionState info={classifyRecoverableError(saveFailure, { locale, taskId, returnTo: setupHref ?? undefined })} locale={locale} compact workflowRecovery={{ retry: { onClick: () => void handleSubmit(), busy: isSaving }, configurationHref: setupHref ?? backHref }} /> : null}
            </div>

            <footer className="mt-4 grid shrink-0 gap-3 border-t pt-4 sm:-mx-5 sm:px-2 lg:grid-cols-[auto_minmax(0,1fr)_270px] lg:items-center">
              <Link to={backHref} className="inline-flex h-11 w-full items-center justify-center gap-1.5 rounded-[8px] border bg-card px-4 text-sm font-semibold text-foreground outline-none hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring lg:w-auto">
                <ArrowLeft aria-hidden="true" className="h-4 w-4" />
                {gradingSetupText(locale, "backToPrevious")}
              </Link>
              <p className="text-center text-[13px] leading-5 text-muted-foreground">
                {collecting ? (locale === "zh-CN" ? "全班使用同一配置，生成作业码后不可修改" : "These settings will be locked for the whole class") : isRegrading
                  ? gradingSetupText(locale, "regradeFooterHint")
                  : (locale === "zh-CN" ? "设置会在进入批改摘要前保存" : "Settings are saved before the grading summary")}
              </p>
              <button type="submit" disabled={actionDisabled} className="inline-flex h-11 w-full items-center justify-center gap-1.5 rounded-[8px] bg-primary px-5 text-sm font-semibold text-primary-foreground outline-none hover:opacity-90 focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 disabled:cursor-not-allowed disabled:opacity-50">
                {isSaving ? <LoaderCircle aria-hidden="true" className="h-4 w-4 animate-spin" /> : null}
                {isSaving
                  ? gradingSetupText(locale, "saving")
                  : collecting ? (locale === "zh-CN" ? "确认配置并生成作业码" : "Confirm and create code") : gradingSetupText(locale, isRegrading ? "saveRegradeAndContinue" : "saveAndContinue")}
                {!isSaving ? <ChevronRight aria-hidden="true" className="h-4 w-4" /> : null}
              </button>
            </footer>
          </form>
        ) : null}
      </section>

      {showActionHelp ? (
        <UnsavedChangesDialog
          title={locale === "zh-CN" ? "还需要处理一项内容" : "One more thing before continuing"}
          description={actionError ?? gradingSetupText(locale, "invalidForm")}
          stayLabel={locale === "zh-CN" ? "关闭" : "Close"}
          leaveLabel={saveBlockingIssue
            ? (locale === "zh-CN" ? "查看当前进度" : "View current progress")
            : (locale === "zh-CN" ? "前往修改" : "Fix settings")}
          onStay={() => setShowActionHelp(false)}
          onLeave={() => {
            setShowActionHelp(false);
            if (saveBlockingIssue) {
              navigate(`/tasks/${taskId}`);
              return;
            }
            if (modelsValid) setAdvancedOpen(true);
            window.requestAnimationFrame(() => {
              const target = document.getElementById(modelsValid ? "grading-strategy-settings" : "grading-model-selection");
              target?.scrollIntoView?.({ behavior: "smooth", block: "center" });
              target?.focus();
            });
          }}
        />
      ) : null}
    </div>
  );
}

function AggregationSection({
  locale, experts, setup, onAggregationChange, onWeightsChange,
}: {
  locale: Locale;
  experts: GradingSetupExpert[];
  setup: GradingSetup;
  onAggregationChange: (method: GradingAggregationMethod) => void;
  onWeightsChange: (weights: Record<string, number>) => void;
}) {
  if (setup.selected_provider_ids.length < 2) return null;
  return (
    <div className="mt-3">
      <p className="text-[14px] font-semibold text-foreground">{gradingSetupText(locale, "aggregationTitle")}</p>
      <div className="mt-2 grid gap-3 sm:grid-cols-2">
        <ChoiceButton
          active={setup.aggregation_method === "weighted_average"}
          title={gradingSetupText(locale, "weightedMethod")}
          description={gradingSetupText(locale, "weightedDescription")}
          onClick={() => onAggregationChange("weighted_average")}
        />
        <ChoiceButton
          active={setup.aggregation_method === "judge_agent"}
          title={gradingSetupText(locale, "judgeMethod")}
          description={gradingSetupText(locale, "judgeDescription")}
          badge={gradingSetupText(locale, "extraCall")}
          badgeTone="warning"
          onClick={() => onAggregationChange("judge_agent")}
        />
      </div>
      <div className="mt-3 rounded-[8px] border bg-background px-4 py-3">
        <p className="text-[13px] font-semibold text-foreground">{gradingSetupText(locale, "weightsDefault")}</p>
        <p className="mt-1 text-[12px] leading-5 text-muted-foreground">{gradingSetupText(locale, "weightsHint")}</p>
        <label className="mt-3 flex items-center gap-2 text-[13px] font-medium text-foreground">
          <input type="checkbox" className="h-4 w-4 accent-primary"
            checked={Object.keys(setup.expert_weights ?? {}).length > 0}
            onChange={(event) => onWeightsChange(event.target.checked ? Object.fromEntries(setup.selected_provider_ids.map(id => [id, 1])) : {})} />
          {gradingSetupText(locale, "customWeights")}
        </label>
        {Object.keys(setup.expert_weights ?? {}).length > 0 ? <div className="mt-2 space-y-2">
          <p className="text-[12px] leading-5 text-muted-foreground">{gradingSetupText(locale, "customWeightsHint")}</p>
          {setup.selected_provider_ids.map(id => {
            const expert = experts.find(item => item.provider_id === id);
            return <label key={id} className="flex min-w-0 items-center justify-between gap-3 text-[13px]">
              <span className="min-w-0 truncate text-foreground">{expert ? modelDisplayName(expert) : (locale === "zh-CN" ? "已失效模型" : "Unavailable model")}</span>
              <input type="number" min="0" step="any" inputMode="decimal"
                aria-label={`${expert ? modelDisplayName(expert) : (locale === "zh-CN" ? "已失效模型" : "Unavailable model")} ${gradingSetupText(locale, "modelWeight")}`}
                value={setup.expert_weights?.[id] || ""}
                onChange={(event) => onWeightsChange({ ...setup.expert_weights, [id]: Number(event.target.value) })}
                className="h-9 w-24 shrink-0 rounded-[8px] border bg-card px-3 text-right text-[13px] outline-none focus:border-primary focus:ring-2 focus:ring-primary/15" />
            </label>;
          })}
        </div> : null}
      </div>
    </div>
  );
}

export function KnowledgeSection({ locale, taskId, value, onChange }: {
  locale: Locale;
  taskId: string;
  value: GradingKnowledgeScope;
  onChange: (scope: GradingKnowledgeScope) => void;
}) {
  const frontier = useFrontierWorkspace();
  const docsQuery = useKBDocs(taskId);
  const uploadDocument = useUploadKBDoc();
  const deleteDocument = useDeleteKBDoc();
  const fileInputRef = useRef<HTMLInputElement>(null);
  const libraryPickerRef = useRef<HTMLDivElement>(null);
  const [libraryQueryText, setLibraryQueryText] = useState("");
  const [libraryOpen, setLibraryOpen] = useState(false);
  const [saveToLibrary, setSaveToLibrary] = useState(false);
  const [pendingMaterialId, setPendingMaterialId] = useState<string | null>(null);
  const [knowledgeNotice, setKnowledgeNotice] = useState<string | null>(null);
  const [knowledgeError, setKnowledgeError] = useState<string | null>(null);
  const libraryQuery = useCourseMaterials({
    q: libraryQueryText,
    page: 1,
    page_size: 8,
  });
  const docs = docsQuery.data?.docs ?? [];
  const attachedMaterialIds = new Set(
    docs.flatMap((doc) => doc.library_material_id ? [doc.library_material_id] : []),
  );
  const eligibleMaterials = (libraryQuery.data?.items ?? []).filter(
    (material) => material.category === "textbook"
      || material.category === "lecture"
      || material.category === "other",
  );
  const isBusy = uploadDocument.isPending || deleteDocument.isPending;
  const atLimit = docs.length >= 20;

  useEffect(() => {
    if (!libraryOpen) return;

    function closeOnOutsidePointer(event: PointerEvent) {
      if (!libraryPickerRef.current?.contains(event.target as Node)) {
        setLibraryOpen(false);
      }
    }

    document.addEventListener("pointerdown", closeOnOutsidePointer);
    return () => document.removeEventListener("pointerdown", closeOnOutsidePointer);
  }, [libraryOpen]);

  useEffect(() => {
    if (!docsQuery.isSuccess) return;
    const expectedScope: GradingKnowledgeScope = docs.length > 0 ? "all_task_docs" : "none";
    if (value !== expectedScope) onChange(expectedScope);
  }, [docs.length, docsQuery.isSuccess, value]);

  async function attachLibraryMaterial(materialId: string, filename: string) {
    setKnowledgeError(null);
    setKnowledgeNotice(null);
    setPendingMaterialId(materialId);
    try {
      await uploadDocument.mutateAsync({ taskId, libraryMaterialId: materialId });
      onChange("all_task_docs");
      setLibraryOpen(false);
      setLibraryQueryText("");
      setKnowledgeNotice(
        locale === "zh-CN"
          ? `已将“${filename}”加入本任务。`
          : `Added “${filename}” to this task.`,
      );
    } catch (error) {
      setKnowledgeError(localizeKnowledgeStorageError(error, locale));
    } finally {
      setPendingMaterialId(null);
    }
  }

  async function uploadLocalMaterial(file: File) {
    if (frontier) return;
    setKnowledgeError(null);
    setKnowledgeNotice(null);
    const validationError = sourceUploadValidationError(file, KNOWLEDGE_SOURCE_EXTENSIONS, knowledgeUploadMaxBytes(file.name), locale);
    if (validationError) {
      setKnowledgeError(validationError);
      if (fileInputRef.current) fileInputRef.current.value = "";
      return;
    }
    try {
      await uploadDocument.mutateAsync({ taskId, file, saveToLibrary: !frontier && saveToLibrary });
      onChange("all_task_docs");
      setKnowledgeNotice(
        locale === "zh-CN"
          ? `已将“${file.name}”加入本任务。`
          : `Added “${file.name}” to this task.`,
      );
    } catch (error) {
      setKnowledgeError(localizeKnowledgeStorageError(error, locale));
    } finally {
      if (fileInputRef.current) fileInputRef.current.value = "";
    }
  }

  async function removeDocument(docId: string) {
    setKnowledgeError(null);
    setKnowledgeNotice(null);
    try {
      await deleteDocument.mutateAsync({ taskId, docId });
      if (docs.length <= 1) onChange("none");
    } catch (error) {
      setKnowledgeError(localizeKnowledgeStorageError(error, locale));
    }
  }

  return (
    <section aria-labelledby="grading-knowledge-title">
      <div className="flex flex-col gap-1 sm:flex-row sm:items-start sm:justify-between sm:gap-4">
        <div>
          <h2 id="grading-knowledge-title" className="text-[18px] font-bold leading-6 text-foreground">
            {locale === "zh-CN" ? "补充任务资料" : "Supplemental task materials"}
          </h2>
          <p className="mt-0.5 text-[13px] leading-5 text-muted-foreground">
            {locale === "zh-CN"
              ? "可选教材、讲义或背景资料作为批改上下文，不会替代已审核的题目、标答和评分标准。"
              : "Optionally add textbooks, lecture notes, or other context. These do not replace reviewed questions, reference answers, or rubrics."}
          </p>
        </div>
        {!frontier && <Link
          to="/knowledge-base"
          className="inline-flex shrink-0 items-center gap-1 self-start text-[13px] font-semibold text-primary outline-none hover:underline focus-visible:rounded focus-visible:ring-2 focus-visible:ring-ring"
        >
          {locale === "zh-CN" ? "前往课程资料库" : "Open course library"}
          <ExternalLink aria-hidden="true" className="h-4 w-4" />
        </Link>}
      </div>

      <div className="mt-3 grid gap-3 sm:grid-cols-[minmax(0,1fr)_auto]">
        {!frontier && <div ref={libraryPickerRef} className="relative min-w-0">
          <label className="relative block min-w-0">
            <Search aria-hidden="true" className="pointer-events-none absolute left-3.5 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
            <input
              type="search"
              value={libraryQueryText}
              aria-label={locale === "zh-CN" ? "搜索课程资料库" : "Search course library"}
              aria-expanded={libraryOpen}
              onFocus={() => setLibraryOpen(true)}
              onKeyDown={(event) => {
                if (event.key === "Escape") setLibraryOpen(false);
              }}
              onChange={(event) => {
                setLibraryQueryText(event.target.value);
                setLibraryOpen(true);
              }}
              placeholder={locale === "zh-CN" ? "搜索教材、讲义或背景资料" : "Search textbooks, lecture notes, or context"}
              className="h-11 w-full rounded-[8px] border bg-background pl-10 pr-3 text-[14px] text-foreground outline-none placeholder:text-muted-foreground focus:border-primary focus:ring-2 focus:ring-primary/15"
            />
          </label>

          {libraryOpen ? (
            <div className="absolute left-0 right-0 top-12 z-20 max-h-56 overflow-y-auto rounded-[8px] border bg-card p-1.5 shadow-lg">
              {libraryQuery.isError && (
                <p role="alert" className="p-3 text-sm text-danger">
                  {locale === "zh-CN" ? "未能读取课程资料库。" : "Could not load the course library."}{" "}
                  <button type="button" className="underline" disabled={libraryQuery.isFetching} onClick={() => void libraryQuery.refetch()}>
                    {locale === "zh-CN" ? "重新读取资料库" : "Reload library"}
                  </button>
                </p>
              )}
              {libraryQuery.isLoading ? (
                <div className="flex min-h-20 items-center justify-center"><LoaderCircle aria-hidden="true" className="h-5 w-5 animate-spin text-primary" /></div>
              ) : eligibleMaterials.length > 0 ? (
                <ul className="divide-y">
                  {eligibleMaterials.map((material) => {
                    const attached = attachedMaterialIds.has(material.material_id);
                    const selecting = pendingMaterialId === material.material_id;
                    return (
                      <li key={material.material_id} className="flex min-h-14 items-center gap-3 px-3 py-2">
                        <BookOpen aria-hidden="true" className="h-4 w-4 shrink-0 text-muted-foreground" />
                        <span className="min-w-0 flex-1">
                          <span className="block truncate text-[13px] font-semibold text-foreground">{material.filename}</span>
                          <span className="mt-0.5 block truncate text-[12px] text-muted-foreground">
                            {material.course_name || (locale === "zh-CN" ? "未归属课程" : "No course")} · {material.category}
                          </span>
                        </span>
                        <button
                          type="button"
                          disabled={attached || atLimit || isBusy}
                          onClick={() => void attachLibraryMaterial(material.material_id, material.filename)}
                          className="inline-flex h-9 shrink-0 items-center gap-1.5 rounded-[7px] border bg-card px-3 text-[13px] font-semibold text-primary hover:bg-muted disabled:cursor-not-allowed disabled:text-muted-foreground disabled:opacity-60"
                        >
                          {selecting ? <LoaderCircle aria-hidden="true" className="h-3.5 w-3.5 animate-spin" /> : null}
                          {attached
                            ? (locale === "zh-CN" ? "已选择" : "Selected")
                            : selecting
                              ? (locale === "zh-CN" ? "选择中…" : "Selecting…")
                              : (locale === "zh-CN" ? "选择" : "Select")}
                        </button>
                      </li>
                    );
                  })}
                </ul>
              ) : libraryQuery.isError ? null : (
                <div className="flex min-h-20 flex-col items-center justify-center px-4 text-center">
                  <p className="text-[13px] font-semibold text-foreground">{locale === "zh-CN" ? "没有匹配的资料" : "No matching materials"}</p>
                  <p className="mt-1 text-[12px] text-muted-foreground">{locale === "zh-CN" ? "可换个关键词，或直接上传一份新资料。" : "Try another query or upload a new file."}</p>
                </div>
              )}
            </div>
          ) : null}
        </div>}
        <button
          type="button"
          disabled={frontier || isBusy}
          onClick={() => {
            if (atLimit) {
              window.alert(locale === "zh-CN" ? "本任务最多选择 20 份资料。已加入的资料无需重复上传；请先移除不再需要的资料。" : "This task allows up to 20 documents. Existing documents do not need another upload; remove an unneeded document first.");
              return;
            }
            fileInputRef.current?.click();
          }}
          className="inline-flex h-11 items-center justify-center gap-2 rounded-[8px] border bg-card px-4 text-[14px] font-semibold text-foreground outline-none hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-50"
          title={frontier ? demoLockedText(locale) : atLimit ? (locale === "zh-CN" ? "本任务最多选择 20 份资料" : "Up to 20 task documents") : undefined}
        >
          <Upload aria-hidden="true" className="h-4 w-4" />
          {locale === "zh-CN" ? "上传资料" : "Upload"}
        </button>
        <input
          ref={fileInputRef}
          disabled={frontier}
          type="file"
          accept={KNOWLEDGE_SOURCE_EXTENSIONS.join(",")}
          className="hidden"
          onChange={(event) => {
            const file = event.target.files?.[0];
            if (file) void uploadLocalMaterial(file);
          }}
        />
      </div>

      <p className="mt-2 text-xs text-muted-foreground">{knowledgeUploadFormatHint(locale)}</p>
      <p className="mt-1 text-xs text-muted-foreground">{locale === "zh-CN" ? "图片使用当前默认视觉/OCR 模型后台识别，可能产生模型费用；处理完成前不可检索。可在课程资料库上传时指定其他识别模型。" : "Images use your current default vision/OCR model for background indexing, which may incur model charges. They are searchable after processing. Choose another recognition model when uploading in the course library."}</p>
      <div className="mt-3 flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
        {!frontier && <label className="inline-flex cursor-pointer items-center gap-2 text-[13px] font-medium text-foreground">
          <input type="checkbox" checked={saveToLibrary} onChange={(event) => setSaveToLibrary(event.target.checked)} className="h-4 w-4 rounded border-border accent-primary" />
          {locale === "zh-CN" ? "上传时同时加入课程资料库" : "Also add uploads to course library"}
        </label>}
        {!docsQuery.isError && !docsQuery.isLoading && <span className="text-[13px] text-muted-foreground">
          {locale === "zh-CN" ? `已选择 ${docs.length}/20 份` : `${docs.length}/20 selected`}
        </span>}
      </div>

      {docs.length > 0 ? <p className="mt-2 text-xs text-muted-foreground">{locale === "zh-CN" ? "已加入本任务，无需重复上传。" : "Already added to this task; no need to upload again."}</p> : null}
      <div className={cn("mt-3 overflow-hidden rounded-[8px] border bg-card", !docsQuery.isLoading && docs.length === 0 && "border-dashed")}>
        {docsQuery.isError && (
          <p role="alert" className="p-3 text-sm text-danger">
            {locale === "zh-CN" ? "未能读取任务资料。" : "Could not load the task materials."}{" "}
            <button type="button" className="underline" disabled={docsQuery.isFetching} onClick={() => void docsQuery.refetch()}>
              {locale === "zh-CN" ? "重新读取任务资料" : "Reload task materials"}
            </button>
          </p>
        )}
        {docsQuery.isLoading ? (
          <div className="flex min-h-[58px] items-center justify-center"><LoaderCircle aria-hidden="true" className="h-5 w-5 animate-spin text-primary" /></div>
        ) : docs.length > 0 ? (
          <ul className="divide-y">
            {docs.map((doc) => (
              <li key={doc.doc_id} className="flex min-h-[58px] items-center gap-3 px-4 py-2">
                <FilePlus2 aria-hidden="true" className="h-5 w-5 shrink-0 text-primary" />
                <div className="min-w-0 flex-1">
                  <span className="block truncate text-[13px] font-semibold text-foreground">{doc.filename}</span>
                  <span className="mt-0.5 block text-[12px] text-muted-foreground">
                    {doc.source_kind === "library"
                      ? (locale === "zh-CN" ? "来自课程资料库" : "From course library")
                      : doc.saved_to_library
                        ? (locale === "zh-CN" ? "本任务使用 · 已加入资料库" : "Task upload · saved to library")
                        : (locale === "zh-CN" ? "仅用于本任务" : "This task only")}
                    {` · ${doc.chunk_count} ${locale === "zh-CN" ? "个片段" : "chunks"}`}
                  </span>
                  <KnowledgeIngestionStatus documentId={doc.doc_id} status={doc.status} ingestion={doc.ingestion} zh={locale === "zh-CN"} />
                </div>
                <button
                  type="button"
                  disabled={isBusy}
                  onClick={() => void removeDocument(doc.doc_id)}
                  className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-[7px] text-muted-foreground outline-none hover:bg-muted hover:text-danger focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50"
                  aria-label={locale === "zh-CN" ? `移除 ${doc.filename}` : `Remove ${doc.filename}`}
                >
                  <Trash2 aria-hidden="true" className="h-4 w-4" />
                </button>
              </li>
            ))}
          </ul>
        ) : docsQuery.isError ? null : (
          <div className="flex min-h-12 items-center gap-4 px-5 py-2 text-[14px] leading-5 text-muted-foreground">
            <BookOpen aria-hidden="true" className="h-5 w-5 shrink-0" strokeWidth={1.8} />
            <span className="min-w-0">{locale === "zh-CN" ? "暂未选择补充资料；系统将只使用题目、标答和评分标准。" : "No supplemental materials selected."}</span>
          </div>
        )}
      </div>
      <KnowledgeSearchPanel documentIds={docs.map((doc) => doc.doc_id)}
        revision={JSON.stringify(docs.map(doc => [doc.doc_id, doc.content_version, doc.status]).sort())} />
      {knowledgeNotice ? <p role="status" className="mt-2 text-[13px] leading-5 text-emerald-700 dark:text-emerald-300">{knowledgeNotice}</p> : null}
      {knowledgeError ? <p role="alert" className="mt-2 text-[13px] leading-5 text-danger">{knowledgeError}</p> : null}
    </section>
  );
}

function StrategySection({
  locale,
  setup,
  advancedOpen,
  usesSharedPool,
  onAdvancedToggle,
  onChange,
}: {
  locale: Locale;
  setup: GradingSetup;
  advancedOpen: boolean;
  usesSharedPool: boolean;
  onAdvancedToggle: () => void;
  onChange: (updater: (current: GradingSetup) => GradingSetup) => void;
}) {
  const multipleModels = setup.selected_provider_ids.length > 1;
  const toneKey = setup.feedback_tone === "encouraging"
    ? "toneEncouraging"
    : setup.feedback_tone === "strict"
      ? "toneStrict"
      : "toneNeutral";
  const lengthKey = setup.feedback_length === "short"
    ? "lengthShort"
    : setup.feedback_length === "long"
      ? "lengthLong"
      : "lengthMedium";
  const languageKey = setup.feedback_language === "en" ? "languageEnglish" : "languageChinese";
  const advancedSummary = locale === "zh-CN"
    ? `${gradingSetupText(locale, toneKey)}评语 · ${gradingSetupText(locale, lengthKey)}长度 · ${gradingSetupText(locale, languageKey)} · ${setup.multi_sample_n === 1 ? "单次采样" : `${setup.multi_sample_n} 次采样`} · 任一专家置信度低于 0.60 建议处理`
    : `${gradingSetupText(locale, toneKey)} feedback · ${gradingSetupText(locale, lengthKey)} length · ${gradingSetupText(locale, languageKey)} · ${setup.multi_sample_n} sample${setup.multi_sample_n === 1 ? "" : "s"} · any expert confidence below 0.60: suggested review`;

  return (
    <section aria-labelledby="grading-strategy-title">
      <h2 id="grading-strategy-title" className="text-[20px] font-bold leading-7 text-foreground">{gradingSetupText(locale, "strategyTitle")}</h2>
      <p className="sr-only">{gradingSetupText(locale, "strategyDescription")}</p>




      <div className="mt-2 overflow-hidden rounded-[8px] border bg-card sm:-mx-4">
        <button
          type="button"
          aria-label={gradingSetupText(locale, advancedOpen ? "hideAdvanced" : "showAdvanced")}
          aria-expanded={advancedOpen}
          aria-controls="grading-advanced-settings"
          onClick={onAdvancedToggle}
          className={cn(
            "flex min-h-[56px] w-full items-center justify-between gap-3 px-4 py-2.5 text-left outline-none transition-colors hover:bg-muted/40 focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring",
            advancedOpen && "bg-muted/20",
          )}
        >
          <span className="flex min-w-0 items-center gap-3">
            <Settings aria-hidden="true" className="h-[18px] w-[18px] shrink-0 text-muted-foreground" />
            <span className="min-w-0 md:flex md:items-center md:gap-8">
              <span className="block shrink-0 text-[14px] font-semibold leading-5 text-foreground">{locale === "zh-CN" ? "高级设置" : "Advanced settings"}</span>
              <span className="mt-0.5 block truncate text-[12px] leading-[18px] text-muted-foreground md:mt-0">{advancedSummary}</span>
            </span>
          </span>
          <ChevronRight aria-hidden="true" className={cn("h-5 w-5 shrink-0 text-muted-foreground transition-transform", advancedOpen && "rotate-90")} />
        </button>

        {advancedOpen ? (
          <div id="grading-advanced-settings" className="grid gap-x-5 gap-y-3 border-t bg-muted/20 px-4 py-4 sm:grid-cols-2 sm:px-5">
            <SelectField label={gradingSetupText(locale, "feedbackTone")} value={setup.feedback_tone} onChange={(value) => onChange((current) => ({ ...current, feedback_tone: value as GradingFeedbackTone }))}>
              <option value="encouraging">{gradingSetupText(locale, "toneEncouraging")}</option>
              <option value="neutral">{gradingSetupText(locale, "toneNeutral")}</option>
              <option value="strict">{gradingSetupText(locale, "toneStrict")}</option>
            </SelectField>
            <SelectField label={gradingSetupText(locale, "feedbackLength")} value={setup.feedback_length} onChange={(value) => onChange((current) => ({ ...current, feedback_length: value as GradingFeedbackLength }))}>
              <option value="short">{gradingSetupText(locale, "lengthShort")}</option>
              <option value="medium">{gradingSetupText(locale, "lengthMedium")}</option>
              <option value="long">{gradingSetupText(locale, "lengthLong")}</option>
            </SelectField>
            <SelectField label={gradingSetupText(locale, "feedbackLanguage")} value={setup.feedback_language} onChange={(value) => onChange((current) => ({ ...current, feedback_language: value as GradingFeedbackLanguage }))}>
              <option value="zh">{gradingSetupText(locale, "languageChinese")}</option>
              <option value="en">{gradingSetupText(locale, "languageEnglish")}</option>
            </SelectField>
            <SelectField
              label={gradingSetupText(locale, "multiSample")}
              value={String(setup.multi_sample_n)}
              disabled={usesSharedPool || multipleModels}
              description={gradingSetupText(locale, usesSharedPool ? "multiSampleSharedDescription" : multipleModels ? "multiSampleMultipleDescription" : "multiSampleDescription")}
              onChange={(value) => onChange((current) => ({ ...current, multi_sample_n: Number(value) }))}
            >
              {SAMPLE_OPTIONS.map((count) => <option key={count} value={count}>{count}{gradingSetupText(locale, "multiSampleSuffix")}</option>)}
            </SelectField>
            <div className="rounded-lg border bg-muted/30 px-3 py-3">
              <p className="text-[13px] font-semibold">{gradingSetupText(locale, "lowConfidenceThreshold")}</p>
              <p className="mt-1 text-[12px] leading-[18px] text-muted-foreground">{gradingSetupText(locale, "lowConfidenceDescription")}</p>
            </div>
            <label className="flex min-h-10 cursor-pointer items-center gap-2.5 rounded-[8px] border bg-card px-3 py-2 text-[13px] font-medium leading-5 text-foreground sm:col-span-2">
              <input type="checkbox" checked={setup.suggest_corrections} onChange={(event) => onChange((current) => ({ ...current, suggest_corrections: event.target.checked }))} className="h-4 w-4 shrink-0 rounded border-border accent-primary" />
              {gradingSetupText(locale, "suggestCorrections")}
            </label>
          </div>
        ) : null}
      </div>
    </section>
  );
}

function ChoiceButton({ active, title, description, badge, badgeTone = "primary", onClick }: {
  active: boolean;
  title: string;
  description: string;
  badge?: string;
  badgeTone?: "primary" | "warning";
  onClick: () => void;
}) {
  return (
    <button type="button" aria-pressed={active} onClick={onClick} className={cn("min-h-[64px] rounded-[8px] border bg-card px-4 py-2.5 text-left outline-none transition focus-visible:ring-2 focus-visible:ring-ring", active ? "border-primary ring-1 ring-primary" : "hover:border-slate-300")}>
      <span className="flex items-center justify-between gap-2">
        <span className="text-[14px] font-semibold text-foreground">{title}</span>
        {badge ? <span className={cn("shrink-0 text-[12px] font-semibold", badgeTone === "warning" ? "text-warning" : "text-primary")}>{badge}</span> : null}
      </span>
      <span className="mt-1 block text-[13px] leading-5 text-muted-foreground">{description}</span>
    </button>
  );
}

function SelectField({ label, value, disabled = false, description, onChange, children }: {
  label: string;
  value: string;
  disabled?: boolean;
  description?: string;
  onChange: (value: string) => void;
  children: ReactNode;
}) {
  return (
    <label className="min-w-0">
      <span className="block text-[13px] font-semibold leading-5 text-foreground">{label}</span>
      <span className="relative mt-1.5 block">
        <select value={value} disabled={disabled} onChange={(event) => onChange(event.target.value)} className="grading-advanced-control h-10 w-full min-w-0 appearance-none rounded-[8px] border bg-card px-3 pr-10 text-[12px] font-normal leading-[18px] text-foreground shadow-sm outline-none focus:border-primary focus:ring-2 focus:ring-primary/15 disabled:cursor-not-allowed disabled:bg-muted disabled:text-muted-foreground">
          {children}
        </select>
        <ChevronDown aria-hidden="true" className="pointer-events-none absolute right-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
      </span>
      {description ? <span className="mt-1.5 block text-[12px] leading-[18px] text-muted-foreground">{description}</span> : null}
    </label>
  );
}

function ModelRequiredState({ locale, setupHref, backHref, hasReturnTo }: {
  locale: Locale;
  setupHref: string;
  backHref: string;
  hasReturnTo: boolean;
}) {
  return (
    <div className="flex min-h-[450px] flex-col justify-center">
      <div className="rounded-[10px] border border-amber-200 bg-amber-50/70 px-5 py-5 dark:border-amber-900 dark:bg-amber-950/20 sm:flex sm:items-center sm:justify-between sm:gap-5">
        <div className="min-w-0">
          <div className="flex items-center gap-2"><Settings2 aria-hidden="true" className="h-5 w-5 text-warning" /><h2 className="text-[17px] font-bold text-foreground">{gradingSetupText(locale, "noModelsTitle")}</h2></div>
          <p className="mt-2 text-[12px] leading-5 text-muted-foreground">{gradingSetupText(locale, "noModelsDescription")}</p>
        </div>
        <Link to={`/settings/byok?returnTo=${encodeURIComponent(setupHref)}`} className="mt-4 inline-flex h-10 shrink-0 items-center justify-center rounded-[8px] bg-primary px-5 text-sm font-semibold text-primary-foreground outline-none hover:opacity-90 focus-visible:ring-2 focus-visible:ring-ring sm:mt-0">
          {gradingSetupText(locale, "configureModels")}
        </Link>
      </div>
      <Link to={backHref} className="mt-5 inline-flex w-fit items-center gap-1.5 text-sm font-semibold text-muted-foreground hover:text-foreground">
        <ArrowLeft aria-hidden="true" className="h-4 w-4" />{gradingSetupText(locale, hasReturnTo ? "backToPrevious" : "backToQuestions")}
      </Link>
    </div>
  );
}

function CenteredState({ title, description, action }: { title: string; description: string; action: ReactNode }) {
  return (
    <div className="flex min-h-[450px] flex-col items-center justify-center px-3 text-center">
      <h2 className="text-base font-bold text-foreground">{title}</h2>
      <p className="mt-2 max-w-md text-xs leading-5 text-muted-foreground">{description}</p>
      <div className="mt-5">{action}</div>
    </div>
  );
}

function cloneSetup(setup: GradingSetup): GradingSetup {
  // Older setups stored the primary independently of the selected order.
  const ids = setup.selected_provider_ids;
  const ordered = ids.includes(setup.primary_provider_id)
    ? [setup.primary_provider_id, ...ids.filter(id => id !== setup.primary_provider_id)]
    : [...ids];
  return { ...setup, low_confidence_threshold: LOW_CONFIDENCE_THRESHOLD, selected_provider_ids: ordered,
    ...(setup.expert_weights ? { expert_weights: { ...setup.expert_weights } } : {}) };
}

function serializeSetup(setup: GradingSetup): string {
  return JSON.stringify(cloneSetup(setup));
}

function applyProviderSelection(
  current: GradingSetup,
  providerIds: string[],
  expertsById: ReadonlyMap<string, GradingSetupExpert>,
): GradingSetup {
  const nextIds = [...new Set(providerIds)];
  const aggregationMethod = nextIds.length <= 1
    ? "single"
    : current.aggregation_method === "single"
      ? "weighted_average"
      : current.aggregation_method;
  const usesSharedPool = nextIds.some((providerId) => expertsById.get(providerId)?.is_shared);

  return {
    ...current,
    selected_provider_ids: nextIds,
    primary_provider_id: nextIds[0] ?? "",
    aggregation_method: aggregationMethod,
    expert_weights: nextIds.length > 1 && Object.keys(current.expert_weights ?? {}).length > 0
      ? Object.fromEntries(nextIds.map(id => [id, current.expert_weights?.[id] ?? 1])) : {},
    multi_sample_n: nextIds.length === 1 && !usesSharedPool ? current.multi_sample_n : 1,
  };
}

function validateSetup(
  setup: GradingSetup,
  experts: GradingSetupExpert[],
  scopeOptions: GradingKnowledgeScope[],
  locale: Locale,
): string | null {
  if (setup.selected_provider_ids.length === 0) return gradingSetupText(locale, "providerSelectionRequired");
  if (Object.keys(setup.expert_weights ?? {}).length && (
    Object.keys(setup.expert_weights!).length !== setup.selected_provider_ids.length
    || setup.selected_provider_ids.some(id => !Number.isFinite(setup.expert_weights?.[id]) || setup.expert_weights![id] <= 0)
  )) return gradingSetupText(locale, "invalidWeights");
  const selected = setup.selected_provider_ids.map((providerId) => experts.find((expert) => expert.provider_id === providerId));
  if (selected.some((expert) => !expert?.enabled)) return gradingSetupText(locale, "providerChanged");
  if (selected.some((expert) => expert?.provider_kind === "ocr")) return gradingSetupText(locale, "ocrGradingUnsupported");
  if (!setup.selected_provider_ids.includes(setup.primary_provider_id)) return gradingSetupText(locale, "providerChanged");
  if (selected.some((expert) => expert?.is_shared) && (selected.length > 1 || setup.multi_sample_n !== 1)) return gradingSetupText(locale, "sharedPoolRestriction");
  if (selected.length === 1 && setup.aggregation_method !== "single") return gradingSetupText(locale, "invalidForm");
  if (selected.length > 1 && setup.aggregation_method === "single") return gradingSetupText(locale, "invalidForm");
  if (selected.length > 1 && setup.multi_sample_n !== 1) return gradingSetupText(locale, "invalidForm");
  if (!scopeOptions.includes(setup.knowledge_scope)) return gradingSetupText(locale, "invalidForm");
  if (setup.multi_sample_n < 1 || setup.multi_sample_n > 5) return gradingSetupText(locale, "invalidForm");
  return null;
}

function readinessMessage(code: string, locale: Locale): string {
  const keys = {
    provider_required: "noModelsDescription",
    invalid_state: "workflowNotReady",
    workflow_busy: "workflowBusy",
    grading_setup_locked: "setupLocked",
    ocr_provider_grading_not_supported: "ocrGradingUnsupported",
  } as const;
  return gradingSetupText(locale, keys[code as keyof typeof keys] ?? "workflowNotReady");
}

function localizeSaveError(error: unknown, locale: Locale): string {
  const normalized = normalizeAPIError(error);
  const code = getAPIErrorCode(normalized) ?? "";
  if (code === "grading_notes_require_review" || code === "invalid_teacher_note_scope") return locale === "zh-CN" ? "请先将原批改注意事项中的评分要求移入对应题目的评分标准。" : "Move the scoring requirements from your previous notes into each relevant question’s rubric.";
  if (code === "knowledge_content_not_ready") return locale === "zh-CN" ? "所选资料还没有可检索内容，请等待入库或暂时移除该资料。" : "Selected material is not searchable yet. Wait for ingestion or remove it from this task.";
  if (code === "knowledge_content_version_unavailable") return locale === "zh-CN" ? "资料版本已变化，请刷新后重新开始。" : "Material version unavailable. Refresh before starting again.";
  if (["workflow_busy"].includes(code)) return gradingSetupText(locale, "workflowBusy");
  if (["invalid_state"].includes(code)) return gradingSetupText(locale, "workflowNotReady");
  if (["grading_setup_locked"].includes(code)) return gradingSetupText(locale, "setupLocked");
  if (["provider_not_enabled", "primary_provider_not_selected", "invalid_provider_count", "duplicate_provider_ids"].includes(code)) return gradingSetupText(locale, "providerChanged");
  if (["shared_pool_single_expert_required", "multi_sample_not_applicable"].includes(code)) return gradingSetupText(locale, "sharedPoolRestriction");
  if (isWorkflowRevisionConflictCode(code)) return gradingSetupText(locale, "staleReloaded");
  return gradingSetupText(locale, "saveErrorGeneric");
}

function localizeKnowledgeStorageError(error: unknown, locale: Locale): string {
  if (isKnowledgeStorageQuotaExceeded(error)) {
    return knowledgeStorageQuotaCopy(locale).description;
  }
  return userFacingError(error, locale);
}
import { KnowledgeIngestionStatus } from "@/components/knowledge-base/KnowledgeIngestionStatus";
import { KnowledgeSearchPanel } from "@/components/knowledge-base/KnowledgeSearchPanel";
