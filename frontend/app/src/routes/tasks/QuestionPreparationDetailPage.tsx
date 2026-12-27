import { useReviewTask } from "@/hooks/useReviewTask";
import { sortQuestions } from "@/lib/questionOrder";
import { CaseNumberPicker } from "@/components/tasks/CaseNumberPicker";
import { programmingCaseInput } from "@/lib/programmingCaseInput";
import { questionSaveError, questionSaveErrorCode } from "@/lib/questionSaveError";
import { QuestionPreparationModelSelect, isQuestionModelError } from "@/components/tasks/QuestionPreparationModelSelect";
import { rubricReviewText } from "@/lib/rubricReviewText";
import { APIError, getAPIErrorCode, getAPIErrorDetail } from "@/api/client";
import { getTaskDestination } from "@/lib/taskFlow";
import { ReviewIssueNotes } from "@/components/tasks/ReviewQueue";
import { questionReviewConfirmed, questionReviewResolved, questionReviewIssues, questionReviewNotes, questionReviewBlocked, questionReviewNextBlocked, questionReviewBlockers, recognitionIssueLabel, type ReviewBlocker } from "@/lib/reviewConfirmation";
import { focusReviewLocation, ReviewConfirmButton, ReviewSaveButton, ReviewBlockDialog, ReviewStageActions } from "@/components/tasks/ReviewConfirmation";
import { linkedSaveLocations, questionSaveAnchor, questionSaveLocation, type QuestionSaveField } from "@/lib/questionSaveLocation";
import { useDraftProtection } from "@/hooks/useDraftProtection";
import { objectDraftCodec, type DraftCodec } from "@/lib/pageDraftStore";
import { QUESTION_TYPES, hasQuestionType, questionTypeLabel, testCaseLabel } from "@/lib/reviewLabels";
import { normalizeFilterType } from "@/lib/taskFilterIntent";
import { focusDraftConflict } from "@/hooks/useDraftLeave";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowDown,
  ArrowLeft,
  ArrowUp,
  Check,
  Loader2,
  Pencil,
  Plus,
  Trash2,
  X,
} from "lucide-react";
import { Link, Navigate, useLocation, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { toast } from "sonner";
import { useUpdateQuestionProvider } from "@/api/hooks/tasks";
import { useQuestionReview } from "@/hooks/useQuestionReview";
import { useQuestionStemSaves, type QuestionFieldSave } from "@/hooks/useQuestionStemSaves";
import { TaskQueryBar } from "@/components/tasks/AskQueryBar";
import { useTaskFilterIntent } from "@/hooks/useTaskFilterIntent";
import { resolvePreparationQuery, selectPreparationQuestions } from "@/lib/taskPreparationFilter";
import { NewTaskStepper } from "@/components/new-task/NewTaskStepper";
import { OriginalFilePreviewPanel, OriginalFileSelector } from "@/components/tasks/OriginalFilePreviewPanel";
import { OriginalFilePreviewTrigger } from "@/components/tasks/OriginalFilePreviewTrigger";
import { SourceComparisonWorkspace } from "@/components/tasks/SourceComparisonWorkspace";
import { problemLabel } from "@/components/tasks/resultsModel";
import { EmptyState } from "@/components/ui/EmptyState";
import { MarkdownMath } from "@/components/ui/MarkdownMath";
import { SyntaxHighlightedCode } from "@/components/ui/SyntaxHighlightedCode";
import { UnsavedChangesDialog } from "@/components/ui/UnsavedChangesDialog";
import { useSourcePreview } from "@/hooks/useSourcePreview";
import { useI18n } from "@/i18n/I18nProvider";
import { cn } from "@/lib/cn";
import { isProgrammingProblem } from "@/lib/questionPreparation";
import { parseScoreHundredths, summarizeRubricPoints } from "@/lib/rubricPoints";
import type { ProblemInfo, ProgrammingScoringPolicy, QuestionStemSave, TestCase } from "@/types";

type TextFieldKey = "number" | "type" | "stem" | "reference_answer" | "solution_code";

const EMPTY_TEST_CASES: TestCase[] = [];

function useManualEditor(problem: ProblemInfo, fields: string[]) {
  const { questionId } = useParams();
  const [params] = useSearchParams();
  return params.get("manual") === "1" && questionId === problem.q_id &&
    (problem.preparation_issues ?? []).some(issue => issue.code === "manual_completion_required" &&
      issue.status === "open" && (issue.details?.required_fields as string[] | undefined)?.some(field => fields.includes(field)));
}

export function QuestionPreparationDetailPage() { const { taskId, jobId } = useParams(); return <QuestionPreparationDetailPageForm key={`${taskId}:${jobId ?? ""}`} />; }
function QuestionPreparationDetailPageForm() {
  const { collection, taskId, taskQuery, questionId } = useReviewTask({ refetchOnMount: "always", pollLinkedQuestions: true });
  const stableTaskId = taskId ?? "";
  const [searchParams, setSearchParams] = useSearchParams();
  const location = useLocation();
  const navigate = useNavigate();
  const { locale, t } = useI18n();
  const stemSaves = useQuestionStemSaves(stableTaskId, taskQuery.data?.workflow_revision,
    taskQuery.data?.status === "problems_ready");
  const updateModel = useUpdateQuestionProvider();
  const [modelFailure, setModelFailure] = useState<unknown>();
  const focusModelAfterClose = useRef(false);
  useEffect(() => {
    if (modelFailure || !focusModelAfterClose.current) return;
    focusModelAfterClose.current = false;
    const frame = window.requestAnimationFrame(() => {
      document.getElementById("question-model-control")?.scrollIntoView({ behavior: "smooth", block: "center" });
      document.getElementById("question-preparation-model")?.focus({ preventScroll: true });
    });
    return () => window.cancelAnimationFrame(frame);
  }, [modelFailure]);
  const changingModel = useRef(false);
  const mounted = useRef(false);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const { updateProblem, latestRevision: latestWorkflowRevisionRef, recordRevision, confirming, confirmingProblem, confirm, failure, blocked, clearBlocked } = useQuestionReview(stableTaskId, taskQuery.data?.workflow_revision, locale);
  const [confirmingAll, setConfirmingAll] = useState(false);
  const [applyingModel, setApplyingModel] = useState(false);
  const savingQuestion = applyingModel || updateProblem.isPending || confirming || updateModel.isPending || stemSaves.busy;
  useEffect(() => {
    if (failure && isQuestionModelError(failure.error)) setModelFailure(failure.error);
  }, [failure]);
  const [selectedOriginal, selectOriginal] = useState<string>();
  const sourcePreview = useSourcePreview({
    taskId,
    workflowRevision: taskQuery.data?.workflow_revision,
    sourceKind: "problem",
    sourceId: selectedOriginal,
    displayName: taskQuery.data?.problem_file_name,
    refreshTask: taskQuery.refetch,
  });
  const [activeQuestionId, setActiveQuestionId] = useState(questionId ?? "");
  const [dirtyKeys, setDirtyKeys] = useState<Set<string>>(new Set());
  const [showUnsavedReview, setShowUnsavedReview] = useState(false);
  const [nextBlockers, setNextBlockers] = useState<ReviewBlocker[]>([]);
  const urlQuery = searchParams.get("q") ?? "";
  const query = urlQuery;
  const positionedPathRef = useRef<string | null>(null);

  const problems = useMemo(
    () => sortQuestions(Object.values(taskQuery.data?.problem_data ?? {})),
    [taskQuery.data?.problem_data],
  );
  const smartFilter = useTaskFilterIntent({ taskId, surface: "question_preparation", resolveLocal: (value) => resolvePreparationQuery(problems, value) });
  const filtered = useMemo(() => selectPreparationQuestions(problems, smartFilter.intent, "source"), [problems, smartFilter.intent]);
  const activeQuestionIndex = filtered.findIndex((problem) => problem.q_id === activeQuestionId);
  const previousQuestion = activeQuestionIndex > 0 ? filtered[activeQuestionIndex - 1] : null;
  const nextQuestion = activeQuestionIndex >= 0 && activeQuestionIndex < filtered.length - 1
    ? filtered[activeQuestionIndex + 1]
    : null;
  const linkedLocked = Boolean(taskQuery.data?.linked_questions_locked);
  const readOnly = linkedLocked || Boolean(taskQuery.data && taskQuery.data.status !== "problems_ready");
  const hasDirty = dirtyKeys.size > 0;


  useEffect(() => {
    if (!filtered.length) return;
    const target = filtered.find((problem) => problem.q_id === questionId) ?? filtered[0];
    setActiveQuestionId(target.q_id);
    // Repeat issue navigation must reposition even when its URL is unchanged.
    const pathKey = `${location.key}:${location.pathname}${location.hash}`;
    if (positionedPathRef.current === pathKey) return;
    let secondFrame = 0;
    const firstFrame = window.requestAnimationFrame(() => {
      secondFrame = window.requestAnimationFrame(() => {
        positionedPathRef.current = pathKey;
        const requestedAnchor = decodeURIComponent(location.hash.replace(/^#/, ""));
        if (requestedAnchor.startsWith("question-save-") && focusReviewLocation(requestedAnchor)) return;
        if (requestedAnchor === questionAnchorId(target.q_id) || (target.material_presence && questionId && target !== filtered[0])) scrollQuestionIntoView(target.q_id, "auto");
      });
    });
    return () => {
      window.cancelAnimationFrame(firstFrame);
      if (secondFrame) window.cancelAnimationFrame(secondFrame);
    };
  }, [filtered, location.key, location.hash, location.pathname, questionId]);

  useEffect(() => {
    if (!filtered.length) return;
    let frame = 0;
    const updateActiveQuestion = () => {
      frame = 0;
      let active = filtered[0]?.q_id ?? "";
      const scrollRoot = document.scrollingElement ?? document.documentElement;
      const reachedDocumentEnd = scrollRoot.scrollHeight > window.innerHeight + 1
        && window.scrollY + window.innerHeight >= scrollRoot.scrollHeight - 2;
      if (reachedDocumentEnd) {
        active = filtered[filtered.length - 1]?.q_id ?? active;
      } else {
        for (const problem of filtered) {
          const element = document.getElementById(questionAnchorId(problem.q_id));
          if (!element || element.getBoundingClientRect().top > 112) break;
          active = problem.q_id;
        }
      }
      if (active) setActiveQuestionId(active);
    };
    const scheduleUpdate = () => {
      if (!frame) frame = window.requestAnimationFrame(updateActiveQuestion);
    };
    updateActiveQuestion();
    window.addEventListener("scroll", scheduleUpdate, { passive: true });
    window.addEventListener("resize", scheduleUpdate);
    return () => {
      window.removeEventListener("scroll", scheduleUpdate);
      window.removeEventListener("resize", scheduleUpdate);
      if (frame) window.cancelAnimationFrame(frame);
    };
  }, [filtered]);

  useEffect(() => {
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
      if (isKeyboardNavigationBlocked(event.target)) return;
      if (event.key === "ArrowUp" && previousQuestion) {
        event.preventDefault();
        scrollToQuestion(previousQuestion.q_id);
      } else if (event.key === "ArrowDown" && nextQuestion) {
        event.preventDefault();
        scrollToQuestion(nextQuestion.q_id);
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [nextQuestion?.q_id, previousQuestion?.q_id]);

  const setFieldDirty = useCallback((key: string, dirty: boolean) => {
    setDirtyKeys((current) => {
      const next = new Set(current);
      if (dirty) next.add(key);
      else next.delete(key);
      return next;
    });
  }, []);

  if (!taskId) {
    return <EmptyState title={tx(locale, "缺少任务 ID", "Task ID is missing")} description={tx(locale, "请从题目风险总览重新进入。", "Reopen this page from the risk overview.")} />;
  }
  if (taskId && taskQuery.data && !taskQuery.isFetching && (taskQuery.data.status === "problems_paused"
      || (taskQuery.data.status === "error" && taskQuery.data.last_failed_job_id === taskQuery.data.extract_job_id))) {
    return <Navigate replace to={getTaskDestination(taskQuery.data)} />;
  }
  if (taskQuery.data?.status === "draft") return <Navigate to={`/tasks/${taskId}/upload/problems`} replace />;
  if (taskQuery.data?.status === "extracting_problems") return <Navigate to={`/tasks/${taskId}/problems/progress`} replace />;

  function scrollToQuestion(targetId: string) {
    setActiveQuestionId(targetId);
    scrollQuestionIntoView(targetId, "smooth");
  }

  const overviewHref = collection?.overview ?? `/tasks/${encodeURIComponent(taskId)}/questions${searchParams.size ? `?${searchParams.toString()}` : ""}`;
  const pendingSaves = linkedSaveLocations(taskId, taskQuery.data?.problem_data, stemSaves.pending, locale);
  const patch = updateProblem.variables;
  if (confirmingProblem) {
    pendingSaves.push(questionSaveLocation(taskId, confirmingProblem, "confirm", locale));
  } else if (updateProblem.isPending && patch) {
    const field: QuestionSaveField = (["stem", "type", "number", "reference_answer", "solution_code", "test_cases"] as const).find(key => key in patch) ?? "scoring";
    pendingSaves.push(questionSaveLocation(taskId, taskQuery.data?.problem_data?.[patch.qId] ?? { q_id: patch.qId, number: patch.qId }, field, locale));
  }
  if (applyingModel || updateModel.isPending) pendingSaves.push({
    label: updateModel.isPending ? tx(locale, "正在保存题目准备模型", "Saving the question preparation model")
      : tx(locale, "题目准备模型 · 请完成选择并保存", "Question preparation model · Finish and save your selection"),
    href: "#question-model-control",
  });

  async function chooseModel(providerId: string) {
    if (changingModel.current || latestWorkflowRevisionRef.current === undefined) return;
    changingModel.current = true;
    try {
      const saved = await updateModel.mutateAsync({ taskId: stableTaskId, providerId,
        expectedWorkflowRevision: latestWorkflowRevisionRef.current });
      if (!mounted.current) return;
      recordRevision(saved.workflow_revision);
      setModelFailure(undefined);
    } catch (error) {
      if (mounted.current) setModelFailure(error);
      throw error;
    } finally { changingModel.current = false; }
  }

  async function saveProblem(input: Parameters<typeof updateProblem.mutateAsync>[0]) {
    try { return await updateProblem.mutateAsync(input); }
    catch (error) { if (mounted.current && isQuestionModelError(error)) setModelFailure(error); throw error; }
  }

  async function saveText(problem: ProblemInfo, field: TextFieldKey, value: string) {
    const expectedRevision = latestWorkflowRevisionRef.current;
    const manualEntry = !problem[field] && problem.preparation_issues?.some(issue =>
      issue.code === "manual_completion_required" && issue.status === "open" &&
      Array.isArray(issue.details?.required_fields) && issue.details.required_fields.includes(field));
    const checkType = field === "type" && Boolean(problem.type || problem.reference_answer || problem.criterion);
    if ((checkType || !manualEntry && (field === "stem" || field === "reference_answer" || field === "solution_code"))
        && problem.stem.trim() && expectedRevision !== undefined) {
      const dependentEditors = {
        type: ["stem", "answer", "scoring", "code", "tests"],
        stem: ["type", "answer", "scoring", "code", "tests"],
        reference_answer: ["type", "scoring", "code", "tests"],
        solution_code: ["tests"],
      }[field];
      if (dependentEditors.some(key => dirtyKeys.has(`${problem.q_id}:${key}`))) {
        throw new APIError(409, "The question has other unsaved edits.", { code: "question_stem_has_other_edits" });
      }
      const previousSave = stemSaves.forField(problem.q_id, field);
      const retryOf = previousSave?.status === "error"
        ? previousSave.id : undefined;
      await stemSaves.submit({ qId: problem.q_id, field, value, expectedRevision, retryOf });
      return;
    }
    const response = await saveProblem({
      taskId: stableTaskId,
      qId: problem.q_id,
      expectedWorkflowRevision: latestWorkflowRevisionRef.current,
      [field]: value,
    });
    recordRevision(response.workflow_revision);
  }

  async function saveTests(problem: ProblemInfo, cases: TestCase[], origins?: (number | null)[]) {
    const response = await updateProblem.mutateAsync({
      taskId: stableTaskId,
      qId: problem.q_id,
      expectedWorkflowRevision: latestWorkflowRevisionRef.current,
      test_cases: cases,
      ...(origins && latestWorkflowRevisionRef.current !== undefined ? { test_case_origins: origins } : {}),
    });
    recordRevision(response.workflow_revision);
  }

  async function saveScoring(problem: ProblemInfo, maxScore: number, criterion: string, alternatives?: Record<string, string>, programmingScoring?: ProgrammingScoringPolicy) {
    const response = await saveProblem({
      taskId: stableTaskId,
      qId: problem.q_id,
      expectedWorkflowRevision: latestWorkflowRevisionRef.current,
      ...(maxScore === problem.max_score && alternatives ? {} : { max_score: maxScore }),
      ...(criterion === problem.criterion && alternatives ? {} : { criterion }),
      ...(alternatives ? { alternative_rule_edits: alternatives } : {}),
      ...(programmingScoring ? { programming_scoring: programmingScoring } : {}),
    });
    recordRevision(response.workflow_revision);
  }

  async function confirmReview(selected: ProblemInfo[], all = false) {
    if (hasDirty) {
      setShowUnsavedReview(true);
      return;
    }
    setConfirmingAll(all);
    try {
      if (await confirm(selected)) toast.success(tx(locale, "题目资料已确认。", "Question materials confirmed."));
    } finally { setConfirmingAll(false); }
  }

  return (
    <div className="w-full max-w-[1300px]">
      <div className="flex flex-col gap-2 sm:flex-row sm:items-end sm:justify-between">
        <div>
          <h1 className="text-[30px] font-bold leading-9 tracking-[-0.02em] text-foreground">{collection ? tx(locale, "查看题目资料", "View Question Materials") : tx(locale, "审核题目资料", "Review Question Materials")}</h1>
          <p className="mt-1 text-sm leading-6 text-muted-foreground">{collection?.student
            ? tx(locale, "逐题查看题目和分值。教师公开的评分标准也会显示在这里。", "View each question, its point value, and any scoring criteria your teacher has shared.")
            : tx(locale, "连续浏览每道题的题干、标答和评分标准；只有编程题显示测试样例。", "Review each question, reference answer, and rubric together. Test cases appear only for programming questions.")}</p>
        </div>
        <div className="flex flex-wrap items-center justify-end gap-2">
          <span className="text-xs text-muted-foreground">{taskQuery.data?.name ?? ""}</span>
          <OriginalFilePreviewTrigger
            state={sourcePreview.triggerState}
            unavailableReason={sourcePreview.unavailableReason}
            open={sourcePreview.isOpen}
            onOpen={sourcePreview.openPreview}
            onClose={sourcePreview.closePreview}
            openLabel={sourcePreview.materialSources?.some(f => f.role !== "problem") ? t("sourcePreviewOpen") : t("sourcePreviewOpenProblem")}
            t={t}
          />
        </div>
      </div>
      {taskQuery.data && !readOnly ? <div className="mt-4">
        <QuestionPreparationModelSelect locale={locale} value={taskQuery.data.question_recognition_provider_id}
          onApplyingChange={setApplyingModel} onChange={chooseModel} disabled={updateProblem.isPending || confirming || updateModel.isPending || stemSaves.busy} />
      </div> : null}
      {modelFailure ? <UnsavedChangesDialog
        title={tx(locale, "请检查题目准备模型", "Check the question preparation model")}
        description={questionSaveError(modelFailure, locale)}
        stayLabel={tx(locale, "返回编辑", "Back to editing")}
        leaveLabel={tx(locale, "更换模型", "Change model")}
        onStay={() => setModelFailure(undefined)}
        onLeave={() => {
          focusModelAfterClose.current = true;
          setModelFailure(undefined);
        }}>
        <p className="mt-3 text-sm text-red-700">{tx(locale, "当前修改已保留。选择模型后，再次保存。", "Your edits are kept. Select a model, then save again.")}</p>
      </UnsavedChangesDialog> : null}
      <ReviewBlockDialog locale={locale} issues={nextBlockers.length ? nextBlockers : blocked} onClose={() => { clearBlocked(); setNextBlockers([]); }} />
      <NewTaskStepper currentStep={2} blockedFromStep={questionReviewBlockers(problems, taskId ?? "", locale).length ? 3 : undefined} lockedStepReason={tx(locale, "请先处理关键问题", "Resolve required items first")} onLockedStepActivate={() => setNextBlockers(questionReviewBlockers(problems, taskId ?? "", locale))} />

      <SourceComparisonWorkspace
        open={sourcePreview.isOpen}
        preview={(
          <OriginalFilePreviewPanel
            descriptor={sourcePreview.descriptor}
            displayName={sourcePreview.displayName}
            previewKind={sourcePreview.previewKind}
            loadState={sourcePreview.loadState}
            errorCode={sourcePreview.errorCode}
            previewUrl={sourcePreview.previewUrl}
            previewText={sourcePreview.previewText}
            fileSelector={(sourcePreview.materialSources?.length ?? 0) > 1 ? <OriginalFileSelector choices={(sourcePreview.materialSources ?? []).map(f => ({
              id: `${f.role}:${f.source_id ?? f.file_id}`, name: f.display_name, role: {
                problem: tx(locale, "题干", "Question"), reference_answer: tx(locale, "标答", "Reference answer"),
                rubric: tx(locale, "评分标准", "Rubric"), programming_tests: tx(locale, "测试用例", "Test cases"),
              }[f.role],
            }))} value={sourcePreview.materialChoiceId}
              label={tx(locale, "选择原文件", "Select original file")} onChange={selectOriginal} /> : undefined}
            unavailableReason={sourcePreview.unavailableReason}
            onClose={sourcePreview.closePreview}
            onRetry={sourcePreview.retryPreview}
            t={t}
          />
        )}
        separatorLabel={t("sourcePreviewSplitLabel")}
        className="mt-6"
      >
      <div className="min-w-0">
      <TaskQueryBar className="mt-6" filter={smartFilter} taskId={taskId} locale={locale}
        label={tx(locale, "Ask SmarTAI：题目资料", "Ask SmarTAI: question materials")}
        placeholder={collection?.student ? t("studentQuestionSearch") : tx(locale, "找出缺少标答的题目", "Find questions missing reference answers")} />

      {readOnly ? <p className="mt-4 rounded-[8px] border border-amber-200 bg-amber-50 px-4 py-3 text-xs leading-5 text-amber-800 dark:border-amber-900 dark:bg-amber-950/20 dark:text-amber-200">
        {collection ? tx(locale, "题目资料仅供查看。点击“查看原文件”可对照教师公开的资料。", "Open the original to compare the materials your teacher shared.") : linkedLocked
          ? tx(locale, "关联任务已开始识别作答，题目和评分标准已锁定。", "Answer recognition has started in a linked task. Questions and scoring rules are locked.")
          : tx(locale, "当前任务已进入后续阶段，可浏览和确认复核，不能修改资料正文。", "This task has moved to a later stage. You can review and confirm materials; content editing is unavailable.")}
      </p> : null}
      {failure ? <div role="alert" className="mt-4 rounded-lg border border-red-200 bg-red-50/40 p-4 text-sm">
        <p>{tx(locale, `已确认 ${failure.completed} 道题；请核对第 ${failure.problem.number || "—"} 题。`, `${failure.completed} questions confirmed. Review question ${failure.problem.number || "—"}.`)}</p>
        <p className="mt-1">{questionSaveError(failure.error, locale, "confirm")}</p>
        <button type="button" onClick={() => void taskQuery.refetch()} className="mt-2 mr-4 font-semibold text-primary">{tx(locale, "重新加载", "Reload")}</button>
        <button type="button" onClick={() => {
          if (filtered.some((problem) => problem.q_id === failure.problem.q_id)) scrollToQuestion(failure.problem.q_id);
          else navigate(`/tasks/${taskId}/questions/${encodeURIComponent(failure.problem.q_id)}/content#${questionAnchorId(failure.problem.q_id)}`);
        }} className="mt-2 font-semibold text-primary">{tx(locale, "前往该题", "Go to question")}</button>
      </div> : null}

      {taskQuery.isLoading ? (
        <div className="mt-5 flex min-h-80 items-center justify-center rounded-[10px] border bg-card"><Loader2 aria-hidden="true" className="h-6 w-6 animate-spin text-primary" /></div>
      ) : taskQuery.isError ? (
        <EmptyState title={tx(locale, "无法读取题目", "Questions could not be loaded")} description={tx(locale, "请检查连接后重试。", "Check the connection and retry.")} />
      ) : filtered.length === 0 ? (
        <EmptyState title={tx(locale, "没有匹配的题目", "No matching questions")} description={tx(locale, "清空或调整筛选条件。", "Clear or adjust the filter.")} />
      ) : (
        <div className={cn("mt-5 items-start", sourcePreview.isOpen ? "block" : "grid gap-4 lg:grid-cols-[clamp(180px,16vw,240px)_minmax(0,1fr)]")}>
          <aside className={sourcePreview.isOpen ? "hidden" : "sticky top-[86px] z-20 hidden max-h-[calc(100vh-102px)] overflow-hidden rounded-[10px] border bg-card lg:flex lg:flex-col"} aria-label={tx(locale, "题目导航", "Question navigation")}>
            <div className="shrink-0 border-b px-3 py-3">
              <p className="text-xs font-bold text-foreground">{tx(locale, "题目导航", "Questions")}</p>
              <p className="mt-1 text-[11px] leading-4 text-muted-foreground">{tx(locale, `共 ${filtered.length} 题 · 点击定位`, `${filtered.length} questions · select to locate`)}</p>
            </div>
            <div className="min-h-0 overflow-y-auto p-2 overscroll-contain">
              {filtered.map((problem) => {
                const active = problem.q_id === activeQuestionId;
                const riskCount = openRiskCount(problem);
                const number = problem.number || "—";
                return (
                  <button key={problem.q_id} type="button" aria-current={active ? "true" : undefined} onClick={() => scrollToQuestion(problem.q_id)} className={cn("mb-1 flex min-h-10 w-full items-center justify-between rounded-[7px] px-2.5 text-left text-xs font-semibold transition last:mb-0", active ? "bg-primary text-primary-foreground" : "text-muted-foreground hover:bg-muted hover:text-foreground")}>
                    <span className="truncate" title={tx(locale, `第 ${number} 题`, problemLabel(problem))}>{tx(locale, `第 ${number} 题`, problemLabel(problem))}</span>
                    {riskCount ? <span className={cn("ml-1 inline-flex h-5 min-w-5 items-center justify-center rounded-full px-1 text-[10px]", active ? "bg-white/20 text-white" : "bg-amber-100 text-amber-800")}>{riskCount}</span> : null}
                  </button>
                );
              })}
            </div>
          </aside>

          <div className="min-w-0 space-y-5">
            {filtered.map((problem, index) => (
              <QuestionPackageCard publicView={!!collection}
                key={problem.q_id}
                problem={problem}
                index={index}
                total={filtered.length}
                previous={filtered[index - 1] ?? null}
                next={filtered[index + 1] ?? null}
                readOnly={readOnly}
                saving={savingQuestion}
                confirming={confirmingProblem?.q_id === problem.q_id}
                fieldSave={field => stemSaves.forField(problem.q_id, field)}
                submittingField={stemSaves.submitting?.qId === problem.q_id ? stemSaves.submitting.field : undefined}
                locale={locale}
                onDirtyChange={setFieldDirty}
                onSaveScoring={saveScoring}
                onSaveText={saveText}
                onSaveTests={saveTests}
                onNavigate={scrollToQuestion}
                onConfirm={collection || linkedLocked ? undefined : (item) => void confirmReview([item])}
              />
            ))}

            <ReviewStageActions
              note={tx(locale, `共 ${problems.length} 道题`, `${problems.length} questions`)}
              confirmation={!collection && <ReviewConfirmButton locale={locale} all confirmed={problems.every(questionReviewConfirmed)} resolved={problems.every(problem => questionReviewConfirmed(problem) || questionReviewResolved(problem))} busy={confirmingAll && confirming} disabled={savingQuestion || linkedLocked} onClick={() => void confirmReview(problems.filter(problem => !questionReviewConfirmed(problem) && !questionReviewResolved(problem)), true)} />}
              back={{ href: overviewHref, label: tx(locale, "返回题目资料总览", "Back to Question Material Overview") }}
              next={collection?.next ?? { label: tx(locale, "进入上传作答", "Continue to Upload Submissions"), pending: pendingSaves, onClick: () => {
                if (hasDirty) { setShowUnsavedReview(true); return; }
                const issues = questionReviewBlockers(problems, taskId, locale);
                if (issues.length) setNextBlockers(issues);
                else navigate(`/tasks/${taskId}/submissions/upload`);
              } }}
            />
          </div>
        </div>
      )}
      </div>
      </SourceComparisonWorkspace>

      {showUnsavedReview ? <UnsavedChangesDialog
        title={tx(locale, "请先保存正在修改的内容", "Save the active edits first")}
        description={tx(locale, "复核确认将使用已保存的内容。请保存或取消修改后再确认。", "Review confirmation uses saved content. Save or cancel your edits before confirming.")}
        stayLabel={tx(locale, "关闭", "Close")}
        leaveLabel={tx(locale, "前往未保存的修改", "Go to unsaved edits")}
        onStay={() => setShowUnsavedReview(false)}
        onLeave={() => {
          setShowUnsavedReview(false);
          const key = [...dirtyKeys][0];
          const id = problems.find((problem) => key?.startsWith(`${problem.q_id}:`))?.q_id;
          if (id) scrollToQuestion(id);
        }}
      /> : null}

    </div>
  );
}

export function QuestionPackageCard({ publicView = false, problem, index, total, previous, next, readOnly, saving, confirming, fieldSave, submittingField, locale, onDirtyChange, onSaveScoring, onSaveText, onSaveTests, onNavigate, onConfirm }: {
  publicView?: boolean;
  problem: ProblemInfo;
  index: number;
  total: number;
  previous: ProblemInfo | null;
  next: ProblemInfo | null;
  readOnly: boolean;
  saving: boolean;
  confirming: boolean;
  fieldSave: (field: NonNullable<QuestionStemSave["field"]>) => QuestionFieldSave | undefined;
  submittingField?: QuestionStemSave["field"];
  locale: string;
  onDirtyChange: (key: string, dirty: boolean) => void;
  onSaveScoring: (problem: ProblemInfo, maxScore: number, criterion: string, alternatives?: Record<string, string>, programmingScoring?: ProgrammingScoringPolicy) => Promise<void>;
  onSaveText: (problem: ProblemInfo, field: TextFieldKey, value: string) => Promise<void>;
  onSaveTests: (problem: ProblemInfo, cases: TestCase[], origins?: (number | null)[]) => Promise<void>;
  onNavigate: (qId: string) => void;
  onConfirm?: (problem: ProblemInfo) => void;
}) {
  const programming = isProgrammingProblem(problem);
  const typeSave = fieldSave("type");
  const shownType = typeSave?.status === "pending" || typeSave?.status === "running" || typeSave?.awaitingRefresh
    ? typeSave.type : problem.type;
  const binding = problem.programming_reference_binding;
  const risks = publicView ? [] : questionReviewNotes(problem, locale, code => riskShortLabel(code, locale), { view: "detail" });
  return (
    <article id={questionAnchorId(problem.q_id)} data-question-id={problem.q_id} className="scroll-mt-[86px] overflow-clip rounded-[10px] border bg-card">
      <header id={questionSaveAnchor(problem.q_id, "confirm")} className="flex flex-col gap-3 border-b px-5 py-4 sm:flex-row sm:items-center sm:justify-between sm:px-6">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-xl font-bold text-foreground">{tx(locale, `第 ${problem.number || "—"} 题`, `Question ${problem.number || "—"}`)}</h2>
            {shownType !== undefined && <span className="rounded-full bg-slate-100 px-2.5 py-1 text-xs text-muted-foreground dark:bg-slate-800">{questionTypeLabel(shownType, locale)}</span>}
            <span className={cn("rounded-full px-2.5 py-1 text-xs font-semibold", problem.max_score_review_status === "confirmed" ? "bg-emerald-100 text-emerald-700 dark:bg-emerald-950/35" : "bg-emerald-100 text-emerald-700 dark:bg-emerald-950/35")}>{tx(locale, `满分 ${formatScore(problem.max_score ?? 10)} 分`, `${formatScore(problem.max_score ?? 10)} points max`)}</span>
            {problem.question_structure?.subparts.length ? <span className="rounded-full bg-violet-50 px-2.5 py-1 text-xs font-semibold text-violet-700 dark:bg-violet-950/30 dark:text-violet-300">{tx(locale, `含 ${problem.question_structure.subparts.length} 个小问 · ${problem.question_structure.subparts.map((part) => part.label).join(" ")}`, `${problem.question_structure.subparts.length} subparts · ${problem.question_structure.subparts.map((part) => part.label).join(" ")}`)}</span> : null}
            {risks.length ? <span tabIndex={0} title={risks.map(issue => issue.label).join("；")} className={cn("cursor-help rounded-full px-2.5 py-1 text-xs font-semibold", risks.some(issue => issue.severity === "blocking") ? "bg-red-100 text-red-700" : "bg-amber-100 text-amber-800")}>{tx(locale, `${risks.length} 项待确认`, `${risks.length} to confirm`)}</span> : null}
          </div>
          <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1">
            <p className="text-xs text-muted-foreground">{tx(locale, publicView ? `第 ${index + 1} / ${total} 题` : `筛选结果中的第 ${index + 1} / ${total} 题`, `${index + 1} of ${total}`)}</p>
            <ReviewIssueNotes issues={risks} />
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2 max-sm:[&_button]:px-2 max-sm:[&_button]:text-xs! sm:shrink-0">
          {!publicView && <ReviewConfirmButton title={tx(locale, `第 ${problem.number || "—"} 题`, `Question ${problem.number || "—"}`)} locale={locale} confirmed={questionReviewConfirmed(problem)} resolved={questionReviewResolved(problem)} blocked={questionReviewNextBlocked(problem, { confirming: true })} busy={confirming} disabled={saving || !onConfirm} onClick={() => onConfirm?.(problem)} />}
          <QuestionNavigator previous={previous} next={next} locale={locale} onNavigate={onNavigate} />
        </div>
      </header>


      <div className="space-y-0 divide-y">
        <div className="grid divide-y sm:grid-cols-2 sm:divide-x sm:divide-y-0">
          <EditableTextField fieldKey={`${problem.q_id}:number`} label={tx(locale, "题号", "Question number")} value={problem.number ?? ""} problem={problem} field="number" readOnly={readOnly} saving={saving} locale={locale} onDirtyChange={onDirtyChange} onSave={onSaveText} />
          <EditableTextField fieldKey={`${problem.q_id}:type`} label={tx(locale, "题型", "Question type")} value={normalizeFilterType(problem.type ?? "")} problem={problem} field="type" readOnly={readOnly} saving={saving} stemSave={typeSave} submittingStem={submittingField === "type"} locale={locale} onDirtyChange={onDirtyChange} onSave={onSaveText} />
        </div>
        <EditableTextField fieldKey={`${problem.q_id}:stem`} label={tx(locale, "题目", "Question")} value={problem.stem} problem={problem} field="stem" readOnly={readOnly} saving={saving} stemSave={fieldSave("stem")} submittingStem={submittingField === "stem"} locale={locale} onDirtyChange={onDirtyChange} onSave={onSaveText} />

        <div className={publicView ? "" : "grid divide-y md:grid-cols-2 md:divide-x md:divide-y-0"}>
          {!publicView && <EditableTextField fieldKey={`${problem.q_id}:answer`} label={tx(locale, "标答 / 解题步骤", "Reference Answer / Solution Steps")} value={problem.reference_answer ?? ""} problem={problem} field="reference_answer" stemSave={fieldSave("reference_answer")} submittingStem={submittingField === "reference_answer"} readOnly={readOnly} saving={saving} locale={locale} onDirtyChange={onDirtyChange} onSave={onSaveText} />}
          {(!publicView || problem.criterion) && <EditableScoringField publicView={publicView} fieldKey={`${problem.q_id}:scoring`} problem={problem} readOnly={readOnly} saving={saving} locale={locale} onDirtyChange={onDirtyChange} onSave={onSaveScoring} />}
        </div>

        {programming && !publicView ? (
          <section className="bg-slate-50/45 px-5 py-5 dark:bg-slate-950/15 sm:px-6">
            <h3 className="text-[15px] font-bold text-foreground">{tx(locale, "编程题校验", "Programming Validation")}</h3>
            <p className="mt-1 text-xs leading-5 text-muted-foreground">{tx(locale, "按成熟 OJ 习惯查看公开样例、隐藏测试、输入、期望输出与解释。", "Review examples and hidden tests with explicit input, expected output, and explanation.")}</p>
            <div className="mt-4 overflow-clip rounded-[9px] border bg-card">
              {binding?.field === "generated_code" && binding.generated_code &&
                <section className="space-y-2 border-b px-4 py-4">
                  <h4 className="text-sm font-semibold">{tx(locale, "本版采用的参考代码（AI 补充）", "Active reference code (AI supplement)")}</h4>
                  <SyntaxHighlightedCode code={binding.generated_code} languageHint={problem.stem} locale={locale} />
                </section>}
              {binding?.field === "reference_answer" &&
                <p className="border-b px-4 py-3 text-sm">{tx(locale, "本版使用标答中的参考代码。", "This version uses the code in the reference answer.")}</p>}
              <EditableTextField compact fieldKey={`${problem.q_id}:code`} label={binding?.stale_fields.includes("solution_code") ? tx(locale, "原参考代码（本版停用）", "Previous reference code (inactive)") : tx(locale, "参考代码", "Reference Solution")} value={problem.solution_code ?? ""} problem={problem} field="solution_code" stemSave={fieldSave("solution_code")} submittingStem={submittingField === "solution_code"} readOnly={readOnly} saving={saving} locale={locale} onDirtyChange={onDirtyChange} onSave={onSaveText} />
              <TestCasesPanel fieldKey={`${problem.q_id}:tests`} problem={problem} readOnly={readOnly} saving={saving} locale={locale} onDirtyChange={onDirtyChange} onSave={onSaveTests} />
            </div>
          </section>
        ) : null}
      </div>

      <footer className="flex items-center justify-between border-t px-5 py-3 sm:px-6">
        <span className="text-xs text-muted-foreground">{publicView ? tx(locale, "使用上一题、下一题浏览题目。", "Use Previous and Next to browse questions.") : tx(locale, "浏览态会渲染 LaTeX 或代码；点击修改可编辑源码。", "LaTeX and code are rendered while browsing; click Edit to edit the source.")}</span>
        <QuestionNavigator previous={previous} next={next} locale={locale} onNavigate={onNavigate} compact />
      </footer>
    </article>
  );
}

function EditableScoringField({ publicView, fieldKey, problem, readOnly, saving, locale, onDirtyChange, onSave }: {
  publicView?: boolean;
  fieldKey: string;
  problem: ProblemInfo;
  readOnly: boolean;
  saving: boolean;
  locale: string;
  onDirtyChange: (key: string, dirty: boolean) => void;
  onSave: (problem: ProblemInfo, maxScore: number, criterion: string, alternatives?: Record<string, string>, programmingScoring?: ProgrammingScoringPolicy) => Promise<void>;
}) {
  const programming = isProgrammingProblem(problem);
  const originalScore = String(problem.max_score ?? 10);
  const originalCriterion = (programming ? problem.programming_scoring?.code_criterion : undefined) ?? problem.criterion ?? "";
  const [originalOpen, setOriginalOpen] = useState(false);
  const reviewDraft = rubricReviewText(problem.preparation_issues, locale);
  const pendingRules = programming || problem.rubric_version ? "" : reviewDraft;
  const unparsed = !programming && !problem.rubric_version && !pendingRules && problem.preparation_issues?.some(
    issue => issue.status === "open" && issue.field === "rubric" && issue.details?.reason === "invalid_structured_rubric");
  const originalInputRules = problem.programming_scoring?.input_rules ?? "";
  const originalTestPoints = problem.programming_scoring?.test_points?.toString() ?? "";
  const scoringRules = pendingRules || problem.effective_criterion?.trim()
    || (programming ? problem.criterion?.trim() : "")
    || originalCriterion || reviewDraft;
  const editableCriterion = programming ? originalCriterion || reviewDraft : scoringRules;
  const legacyCriterion = programming && originalCriterion !== problem.criterion ? problem.criterion : null;
  const alternativeGroups = new Map<string, string[]>();
  for (const part of problem.alternative_rules ?? []) {
    if (part.show_in_review === false) continue;
    const text = part.display_text ?? part.text;
    alternativeGroups.set(text, [...(alternativeGroups.get(text) ?? []), ...(part.label ? [part.label] : [])]);
  }
  const legacyRubricNotes = (problem.preparation_issues ?? [])
    .filter(issue => issue.code === "math_rubric_advisory" && issue.status === "open"
      && !["teacher_rule_interpretation", "rubric_low_confidence", "supplemented_primary"].includes(String(issue.details?.reason)))
    .map(issue => issue.details?.message)
    .filter((message): message is string => typeof message === "string" && Boolean(message.trim()));
  const manualEditing = useManualEditor(problem, ["criterion"]);
  const [editRequested, setEditing] = useState(manualEditing && !readOnly);
  const editing = editRequested && !readOnly;
  const [scoreDraft, setScoreDraft] = useState(originalScore);
  const [criterionDraft, setCriterionDraft] = useState(editableCriterion);
  const [testPointsDraft, setTestPointsDraft] = useState(originalTestPoints);
  const [inputRulesDraft, setInputRulesDraft] = useState(originalInputRules);
  const [alternateDrafts, setAlternateDrafts] = useState<Record<string, string>>({});
  const [error, setError] = useState<string | null>(null);
  const dirty = editing && (
    scoreDraft !== originalScore || criterionDraft !== editableCriterion || Object.keys(alternateDrafts).length > 0
    || testPointsDraft !== originalTestPoints || inputRulesDraft !== originalInputRules
  );
  const scoreHundredths = parseScoreHundredths(scoreDraft);
  const scoreValid = scoreHundredths !== null && scoreHundredths > 0 && scoreHundredths <= 1_000_000;
  const testHundredths = testPointsDraft.trim() ? parseScoreHundredths(testPointsDraft) : null;
  const needsStructuredReview = programming || Boolean(problem.rubric_version || problem.rubric_confirmation_required || problem.preparation_issues?.some(
    issue => issue.status === "open" && issue.field === "rubric" && issue.details?.reason === "invalid_structured_rubric",
  ));
  const draftSummary = useMemo(
    () => criterionDraft === editableCriterion && scoreDraft === originalScore && problem.rubric_point_summary
      ? problem.rubric_point_summary
      : needsStructuredReview
        // The saved structured ledger is authoritative. Edited prose is checked
        // with its new compiled ledger on save, never with a partial text sum.
        ? { contract_version: 1 as const, has_explicit_subpart_points: false, items: [],
            major_max_score: scoreDraft, is_valid: true }
        : summarizeRubricPoints(criterionDraft, scoreDraft, problem.question_structure),
    [criterionDraft, editableCriterion, originalScore, problem.question_structure, problem.rubric_point_summary, needsStructuredReview, scoreDraft],
  );
  const canSaveRubric = draftSummary.is_valid || (!programming && draftSummary.issue_code === "rubric_subpart_points_mismatch");
  const draftValues = { scoreDraft, criterionDraft, alternateDrafts,
    ...(programming ? { testPointsDraft, inputRulesDraft } : {}) };
  const localDraft = useDraftProtection({
    scope: `question:${useParams().taskId}:${encodeURIComponent(problem.q_id)}:scoring`,
    value: draftValues,
    baseline: { scoreDraft: originalScore, criterionDraft: editableCriterion, alternateDrafts: {},
      ...(programming ? { testPointsDraft: originalTestPoints, inputRulesDraft: originalInputRules } : {}) },
    version: JSON.stringify([originalScore, editableCriterion, problem.alternative_rules,
      ...(editableCriterion !== originalCriterion ? [originalCriterion] : []),
      ...(programming ? [originalTestPoints, originalInputRules] : [])]),
    enabled: !readOnly, busy: saving,
    onRestore: (draft) => {
      const testPoints = draft.testPointsDraft ?? originalTestPoints;
      const inputRules = draft.inputRulesDraft ?? originalInputRules;
      setScoreDraft(draft.scoreDraft);
      setCriterionDraft(draft.criterionDraft);
      setAlternateDrafts(draft.alternateDrafts ?? {});
      setTestPointsDraft(testPoints);
      setInputRulesDraft(inputRules);
      if (draft.scoreDraft !== originalScore || draft.criterionDraft !== editableCriterion
          || Object.keys(draft.alternateDrafts ?? {}).length > 0
          || testPoints !== originalTestPoints || inputRules !== originalInputRules) {
        setEditing(true);
      }
    },
  });
  const savedSummary = problem.rubric_point_summary
    ?? summarizeRubricPoints(originalCriterion, originalScore, problem.question_structure);

  useEffect(() => {
    if (!editing && !localDraft.savedAt) {
      setScoreDraft(originalScore);
      setAlternateDrafts({});
      setCriterionDraft(editableCriterion);
      setTestPointsDraft(originalTestPoints);
      setInputRulesDraft(originalInputRules);
    }
  }, [editing, editableCriterion, originalScore, originalTestPoints, originalInputRules]);
  const lastCriterion = useRef(editableCriterion);
  useEffect(() => {
    if (lastCriterion.current !== editableCriterion && !localDraft.savedAt
        && criterionDraft === lastCriterion.current) setCriterionDraft(editableCriterion);
    lastCriterion.current = editableCriterion;
  }, [editableCriterion, criterionDraft, localDraft.savedAt]);
  useEffect(() => { onDirtyChange(fieldKey, dirty); return () => onDirtyChange(fieldKey, false); }, [dirty, fieldKey, onDirtyChange]);

  async function save() {
    if (localDraft.conflict) return focusDraftConflict(localDraft.controller().scope);
    if (!scoreValid || !canSaveRubric) {
      setError(scoringValidationMessage(draftSummary, scoreValid, locale));
      return;
    }
    if (programming && (testHundredths === null || testHundredths < 0
        || scoreHundredths === null || testHundredths >= scoreHundredths)) {
      setError(tx(locale, "请填写测试配分。填 0 表示测试不单独计分，测试配分须小于本题满分。", "Enter test points below the maximum. Enter 0 if tests carry no separate points."));
      return;
    }
    setError(null);
    const programmingScoring = programming && testHundredths !== null
      ? { test_points: testHundredths / 100, input_rules: inputRulesDraft }
      : undefined;
    try {
      const criterion = originalCriterion && criterionDraft === editableCriterion ? originalCriterion : criterionDraft;
      if (!await localDraft.runFormal(() => onSave(problem, Number(scoreDraft), criterion,
        Object.keys(alternateDrafts).length ? alternateDrafts : undefined, programmingScoring), draftValues)) return;
      onDirtyChange(fieldKey, false);
      setEditing(false);
    } catch (error) {
      setError(isQuestionModelError(error) ? null : questionSaveError(error, locale));
    }
  }

  const sourceLabel = maxScoreSourceLabel(problem.max_score_source, locale);
  return (
    <section id={questionSaveAnchor(problem.q_id, "scoring")} className="min-w-0 px-5 py-5 sm:px-6">
      <div className="flex items-start justify-between gap-3">
        <div>
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="text-sm font-bold text-foreground">{tx(locale, "本题满分与评分标准", "Maximum Score and Rubric")}</h3>
          </div>
          {!publicView && <p className="mt-1 text-xs leading-5 text-muted-foreground">{sourceLabel} · {programming
            ? tx(locale, "测试配分和代码配分的合计等于本题满分。", "Test points and code points add up to the question maximum.")
            : tx(locale, "各小问满分之和应等于本题满分。扣分项按实际错误和规定的扣分上限结算。", "Subpart maxima add up to the question maximum. Deductions follow the errors found and the stated caps.")}</p>}
        </div>
        {!readOnly ? <button type="button" disabled={saving} aria-label={tx(locale, `修改第 ${problem.number || "—"} 题满分与评分标准`, `Edit score and rubric for question ${problem.number || "—"}`)} onClick={() => { if (editing) localDraft.requestLeave(() => { localDraft.discardEdits(); setEditing(false); setError(null); }); else setEditing(true); }} className="inline-flex h-8 shrink-0 items-center gap-1.5 rounded-[6px] border px-2.5 text-xs font-semibold text-foreground hover:bg-muted disabled:opacity-45">
          {editing ? <X aria-hidden="true" className="h-3.5 w-3.5" /> : <Pencil aria-hidden="true" className="h-3.5 w-3.5" />}
          {editing ? tx(locale, "取消", "Cancel") : tx(locale, "修改", "Edit")}
        </button> : null}
      </div>

      {editing ? (
        <div className="mt-3 space-y-3">
          <label className="block">
            <span className="mb-1.5 block text-xs font-semibold text-foreground">{tx(locale, "本题满分", "Maximum score")}</span>
            <div className="relative w-36">
              <input
                aria-label={tx(locale, `第 ${problem.number || "—"} 题满分`, `Maximum score for question ${problem.number || "—"}`)}
                type="number"
                inputMode="decimal"
                min="0.01"
                max="10000"
                step="0.01"
                aria-invalid={!scoreValid}
                aria-describedby={!scoreValid ? `${fieldKey}-score-error` : undefined}
                value={scoreDraft}
                onChange={(event) => { setScoreDraft(event.target.value); setError(null); }}
                className="h-9 w-full rounded-[7px] border bg-background px-3 pr-9 text-sm font-semibold outline-none focus:border-primary focus:ring-2 focus:ring-primary/15"
              />
              <span className="pointer-events-none absolute right-3 top-2.5 text-[11px] text-muted-foreground">{tx(locale, "分", "pts")}</span>
            </div>
          </label>
          {!scoreValid ? <p id={`${fieldKey}-score-error`} role="alert" className="text-xs text-danger">{scoringValidationMessage(draftSummary, false, locale)}</p> : null}
          {programming ? <label className="block">
            <span className="mb-1.5 block text-xs font-semibold text-foreground">{tx(locale, "测试配分", "Test points")}</span>
            <input
              type="number" inputMode="decimal" min="0" step="0.01"
              value={testPointsDraft}
              onChange={(event) => { setTestPointsDraft(event.target.value); setError(null); }}
              className="h-9 w-36 rounded-[7px] border bg-background px-3 text-sm font-semibold outline-none focus:border-primary focus:ring-2 focus:ring-primary/15"
            />
            <span className="mt-1 block text-xs text-muted-foreground">{tx(locale, "按有效样例的通过比例计分。填 0 表示测试不单独计分。", "Points are prorated by valid cases passed. Enter 0 for no separate test award.")}</span>
          </label> : null}
          <label className="block">
            <span className="mb-1.5 block text-xs font-semibold text-foreground">{programming
              ? tx(locale, "代码评分规则", "Code scoring rubric")
              : tx(locale, "评分标准", "Scoring rubric")}</span>
            <textarea aria-label={tx(locale, `第 ${problem.number || "—"} 题评分标准`, `Rubric for question ${problem.number || "—"}`)} value={criterionDraft} onChange={(event) => { setCriterionDraft(event.target.value); setError(null); }} rows={8} className="w-full resize-y rounded-[8px] border bg-background px-4 py-3 text-sm leading-6 text-foreground outline-none focus:border-primary focus:ring-2 focus:ring-primary/15" />
          </label>
          {programming ? <label className="block">
            <span className="mb-1.5 block text-xs font-semibold text-foreground">{tx(locale, "额外输入限制", "Additional input constraints")}</span>
            <textarea value={inputRulesDraft} onChange={(event) => { setInputRulesDraft(event.target.value); setError(null); }} rows={3}
              className="w-full resize-y rounded-[8px] border bg-background px-4 py-3 text-sm leading-6 text-foreground outline-none focus:border-primary focus:ring-2 focus:ring-primary/15" />
            <span className="mt-1 block text-xs text-muted-foreground">{tx(locale, "如果原评分标准含有题干之外的输入限制，请移到这里。没有可留空。", "Move any input constraints beyond the question text here. Leave blank when there are none.")}</span>
          </label> : null}
          {legacyCriterion ? <details className="text-xs text-muted-foreground">
            <summary className="cursor-pointer font-semibold">{tx(locale, "查看原评分标准", "View the previous rubric")}</summary>
            <p className="mt-1 whitespace-pre-wrap">{legacyCriterion}</p>
          </details> : null}
          <RubricPointStatus summary={draftSummary} locale={locale} />
          {error ? <p role="alert" className="text-xs text-danger">{error}</p> : null}

        </div>
      ) : (
        <div className="mt-3 space-y-3">
          <strong className="block text-lg text-foreground">{formatScore(problem.max_score ?? 10)} {tx(locale, "分", "pts")}</strong>
          <div className="min-h-[92px] rounded-[8px] bg-slate-50 px-4 py-3 text-sm leading-6 dark:bg-slate-950/20">
            {pendingRules && <h4 className="mb-2 font-semibold">{tx(locale, "解析草稿（待核对）", "Parsed draft (needs review)")}</h4>}
            {unparsed ? <p>{tx(locale, "评分项待补全，请核对评分标准。", "Scoring items are incomplete. Review the rubric.")}</p>
              : scoringRules.trim() ? <MarkdownMath>{scoringRules}</MarkdownMath> : <p className="text-sm text-muted-foreground">{tx(locale, "尚未提供评分标准。", "No rubric has been provided.")}</p>}
          </div>
          {!programming && originalCriterion.trim() && (unparsed || originalCriterion.trim() !== scoringRules.trim()) && !problem.ai_completion_provenance?.criterion && (
            <div className="rounded-[8px] border px-4 py-2 text-sm">
              <button type="button" className="font-semibold" aria-expanded={originalOpen} onClick={() => setOriginalOpen(!originalOpen)}>
                {originalOpen ? tx(locale, "收起评分标准原文", "Hide original rubric") : tx(locale, "查看评分标准原文", "View original rubric")}
              </button>
              {originalOpen && <MarkdownMath className="mt-2">{originalCriterion}</MarkdownMath>}
            </div>
          )}
          {!publicView && <RubricPointStatus summary={savedSummary} locale={locale} />}
        </div>
      )}
      {legacyRubricNotes.length > 0 && <aside role="note" className="mt-4 rounded-md bg-amber-50 p-3 text-sm dark:bg-amber-950/30">
        <h4 className="font-semibold">{tx(locale, "评分标准待核对", "Rubric details to review")}</h4>
        {[...new Set(legacyRubricNotes)].map(note => <p key={note} className="mt-1 whitespace-pre-line">{note}</p>)}
      </aside>}
      {Boolean(problem.alternative_rules?.some(part => part.show_in_review !== false)) && <div className="mt-4 space-y-2 border-t pt-3">
        <h4 className="text-sm font-semibold">{tx(locale, "其他解法评分标准", "Scoring alternative methods")}</h4>
        {editing ? problem.alternative_rules?.filter(part => part.show_in_review !== false).map(part => <div key={part.id} className="text-sm leading-6">
          {part.label && <span className="mr-2 font-medium">{part.label}</span>}
          <textarea value={alternateDrafts[part.id] ?? part.text}
            aria-label={tx(locale, `其他解法评分标准 ${part.label ?? ""}`, `Alternative methods ${part.label ?? ""}`)}
            className="w-full rounded-md border bg-background p-2" maxLength={4000}
            onChange={event => {
              const next = { ...alternateDrafts };
              if (event.target.value === part.text) delete next[part.id];
              else next[part.id] = event.target.value;
              setAlternateDrafts(next);
            }} />
        </div>) : [...alternativeGroups].map(([text, labels]) => <p key={text} className="text-sm leading-6">
          {labels.length > 0 && <span className="mr-2 font-medium">{labels.join("、")}{labels.length > 1 ? tx(locale, " 各小问：", " — each part: ") : ""}</span>}{text}
        </p>)}
      </div>}
      {editing && (dirty || localDraft.formalPending) && <div className="pointer-events-none sticky bottom-3 z-10 mt-3 flex justify-end [&>button]:pointer-events-auto">
        <ReviewSaveButton locale={locale} dirty={dirty} pending={localDraft.formalPending} disabled={saving || !scoreValid || !canSaveRubric} onClick={() => void save()} />
      </div>}
    </section>
  );
}

function RubricPointStatus({ summary, locale }: { summary: ProblemInfo["rubric_point_summary"]; locale: string }) {
  if (!summary?.has_explicit_subpart_points) {
    return <p className="text-xs text-muted-foreground">{tx(locale, "未写明小问绝对分值时，可继续使用百分比或自由文本评分标准。", "Percentage or free-text rubrics remain valid when no explicit subpart points are stated.")}</p>;
  }
  const label = tx(
    locale,
    `分项合计 ${summary.total_points ?? "0"}/${summary.major_max_score}`,
    `Subpart total ${summary.total_points ?? "0"}/${summary.major_max_score}`,
  );
  return <p role={summary.is_valid ? undefined : "alert"} className={cn("text-xs font-semibold", summary.is_valid ? "text-emerald-700 dark:text-emerald-300" : "text-danger")}>{label}{summary.issue_code ? ` · ${rubricIssueLabel(summary.issue_code, locale)}` : ""}</p>;
}

function rubricIssueLabel(issueCode: NonNullable<NonNullable<ProblemInfo["rubric_point_summary"]>["issue_code"]>, locale: string) {
  if (issueCode === "rubric_subpart_points_duplicate") return tx(locale, "存在重复小问分项", "A subpart allocation is repeated");
  if (issueCode === "rubric_subpart_points_incomplete") return tx(locale, "仍有小问未分配", "A subpart allocation is missing");
  return tx(locale, "可先保存，请在下一步前调整至与满分一致。", "You can save now. Match the total to the maximum before continuing.");
}

function scoringValidationMessage(summary: NonNullable<ProblemInfo["rubric_point_summary"]>, scoreValid: boolean, locale: string) {
  if (!scoreValid) return tx(locale, "满分必须是 0.01–10000 之间、最多两位小数的数值。", "The maximum must be 0.01–10000 with at most two decimal places.");
  if (summary.issue_code) return rubricIssueLabel(summary.issue_code, locale);
  return tx(locale, "请检查本题满分与评分标准。", "Check the maximum score and rubric.");
}

function EditableTextField({ fieldKey, label, value, problem, field, readOnly, saving, stemSave, submittingStem, locale, compact = false, onDirtyChange, onSave }: {
  fieldKey: string;
  label: string;
  value: string;
  problem: ProblemInfo;
  field: TextFieldKey;
  readOnly: boolean;
  saving: boolean;
  stemSave?: QuestionFieldSave;
  submittingStem?: boolean;
  locale: string;
  compact?: boolean;
  onDirtyChange: (key: string, dirty: boolean) => void;
  onSave: (problem: ProblemInfo, field: TextFieldKey, value: string) => Promise<void>;
}) {
  const [editRequested, setEditing] = useState(false);
  const editing = editRequested && !readOnly;
  const manualEditing = useManualEditor(problem, [field]);
  useEffect(() => { if (manualEditing && !readOnly) setEditing(true); }, [manualEditing, readOnly]);
  const [draft, setDraft] = useState(value);
  const savedType = useRef<string | null>(null);
  const submittedStem = useRef<string | null>(null);
  if (field === "type" && (savedType.current === value || stemSave?.status === "error")) savedType.current = null;
  const [error, setError] = useState<string | null>(null);
  const dirty = editing && draft !== value;
  const localDraft = useDraftProtection({ scope: `question:${useParams().taskId}:${encodeURIComponent(problem.q_id)}:${field}`, value: { draft }, baseline: { draft: value }, version: value, enabled: !readOnly, busy: saving, onRestore: (restored) => { setDraft(restored.draft); if (restored.draft !== value) setEditing(true); } });
  const updatingStem = submittingStem || stemSave?.status === "pending" || stemSave?.status === "running";
  const awaitingRefresh = stemSave?.awaitingRefresh;
  const showingPreview = updatingStem || awaitingRefresh;
  const displayValue = showingPreview
    ? (submittingStem ? submittedStem.current : stemSave?.[stemSave.field ?? "stem"])
    : value;
  const failedStem = stemSave?.status === "error" ? stemSave[stemSave.field ?? "stem"] : undefined;
  const lastValue = useRef(value);
  useEffect(() => {
    if (field === "reference_answer" && value !== lastValue.current && !localDraft.savedAt
        && draft === lastValue.current) setDraft(value);
    lastValue.current = value;
  }, [draft, field, localDraft.savedAt, value]);
  useEffect(() => {
    // A previous receipt can remain visible while the teacher starts a new edit.
    if (stemSave?.status !== "done" || value !== submittedStem.current) return;
    submittedStem.current = null;
    if (value === draft) {
      setError(null);
      setEditing(false);
    }
  }, [stemSave?.status, value, draft]);

  // Adjust a clean type editor before effects compare its new server version.
  // Pending saves and actual local edits/drafts retain their existing protection.
  if (field === "type" && !editing && !localDraft.savedAt && !localDraft.conflict
      && savedType.current === null && draft !== value) setDraft(value);
  useEffect(() => {
    if (field !== "type" && !editing && !localDraft.savedAt) setDraft(value);
  }, [editing, value]);
  useEffect(() => { onDirtyChange(fieldKey, dirty); return () => onDirtyChange(fieldKey, false); }, [dirty, fieldKey, onDirtyChange]);

  async function save() {
    if (localDraft.conflict) return focusDraftConflict(localDraft.controller().scope);
    submittedStem.current = draft;
    setError(null);
    try {
      if (!await localDraft.runFormal(() => onSave(problem, field, draft), { draft })) return;
      if (field === "type") savedType.current = draft;
      onDirtyChange(fieldKey, false);
      setEditing(false);
    } catch (error) {
      setError(isQuestionModelError(error) ? null : questionSaveError(error, locale));
    }
  }

  return (
    <section id={questionSaveAnchor(problem.q_id, field)} className={cn("min-w-0 px-5 py-5 sm:px-6", compact && "px-4 py-4 sm:px-5")}>
      <div className="flex items-center justify-between gap-3">
        <h3 className="text-sm font-bold text-foreground">{label}</h3>
        {!readOnly ? <button type="button" disabled={saving} aria-label={`${label} · ${editing ? tx(locale, "取消修改", "Cancel edit") : tx(locale, "修改", "Edit")}`} onClick={() => { if (editing) localDraft.requestLeave(() => { localDraft.discardEdits(); setEditing(false); setError(null); }); else setEditing(true); }} className="inline-flex h-8 items-center gap-1.5 rounded-[6px] border px-2.5 text-xs font-semibold text-foreground hover:bg-muted disabled:opacity-45">
          {editing ? <X aria-hidden="true" className="h-3.5 w-3.5" /> : <Pencil aria-hidden="true" className="h-3.5 w-3.5" />}
          {editing ? tx(locale, "取消", "Cancel") : tx(locale, "修改", "Edit")}
        </button> : null}
      </div>
      {showingPreview ? <p role="status" className="mt-3 text-sm text-primary">
        {submittingStem ? tx(locale, "正在提交修改…", "Submitting changes…")
          : awaitingRefresh ? tx(locale, "修改已保存，正在读取新版资料…", "Changes saved. Loading the updated materials…")
          : field === "stem" ? tx(locale, "新题目已提交，正在更新标答和评分标准…", "Revised question submitted. Updating the reference answer and scoring rubric…")
          : field === "type" ? tx(locale, "新题型已提交，正在检查标答和评分标准，按需更新…", "Question type submitted. Checking the reference answer and rubric and updating them where needed…")
          : tx(locale, "修改已提交，正在核对关联材料…", "Changes submitted. Checking related materials…")}
      </p> : null}
      {failedStem !== undefined && !updatingStem && !editing && !readOnly ? <div role="alert" className="mt-3 text-sm text-danger">
        <p>{tx(locale, "更新失败，当前显示上次保存的版本。", "Update failed. The last saved version is shown.")} {questionSaveErrorCode(stemSave?.error_code, locale)}</p>
        <button type="button" disabled={saving} className="mt-1 rounded text-primary underline disabled:opacity-45" onClick={() => {
          setDraft(failedStem);
          setError(null);
          setEditing(true);
        }}>{tx(locale, "继续修改", "Resume editing")}</button>
      </div> : null}
      {editing ? (
        <div className="mt-3">
          {field === "type" ? <select value={hasQuestionType(draft) ? normalizeFilterType(draft) : ""} onChange={event => setDraft(event.target.value)} aria-label={label} className="h-[50px] w-full rounded-[8px] border bg-background px-4 text-sm outline-none focus:border-primary focus:ring-2 focus:ring-primary/15">
            <option value="" disabled>{tx(locale, "请选择", "Please select")}</option>
            {QUESTION_TYPES.map(type => <option key={type} value={type}>{questionTypeLabel(type, locale)}</option>)}
          </select> : <textarea value={draft} onChange={(event) => setDraft(event.target.value)} aria-label={label} rows={field === "number" ? 1 : field === "stem" ? 7 : compact ? 6 : 8} className={cn("w-full resize-y rounded-[8px] border bg-background px-4 py-3 text-sm leading-6 text-foreground outline-none focus:border-primary focus:ring-2 focus:ring-primary/15", field === "solution_code" && "font-mono text-xs")} />}
          <div className="mt-3 flex items-center justify-between gap-3">
            <p className={cn("text-xs", error && !updatingStem ? "text-danger" : "text-muted-foreground")}>{error && !updatingStem
              ? error
              : field === "solution_code"
                ? tx(locale, "可直接编辑源码；保存后恢复语法高亮。", "Edit the source code directly; syntax highlighting returns after saving.")
                : field === "type" ? "" : tx(locale, "支持 Markdown 和 LaTeX。", "Markdown and LaTeX are supported.")}</p>
            <ReviewSaveButton locale={locale} dirty={dirty} pending={localDraft.formalPending} disabled={saving || (field === "type" && !hasQuestionType(draft))} onClick={() => void save()} />
          </div>
        </div>
      ) : (
        <div className={cn("mt-3 min-h-[92px] rounded-[8px] bg-slate-50 px-4 py-3 text-sm leading-6 dark:bg-slate-950/20", compact && "min-h-[72px]", (field === "number" || field === "type") && "min-h-[50px]")}>
          {displayValue == null && showingPreview ? null : field === "type" ? questionTypeLabel(displayValue ?? undefined, locale) : displayValue?.trim() ? (field === "solution_code"
            ? <SyntaxHighlightedCode code={displayValue} languageHint={`${problem.type}\n${problem.stem}`} locale={locale} />
            : <MarkdownMath>{displayValue}</MarkdownMath>) : <p className="text-sm text-muted-foreground">{field === "reference_answer" ? tx(locale, "未提供标答（可选）。", "No reference answer provided (optional).") : tx(locale, "尚未提供。", "Not provided.")}</p>}
        </div>
      )}
    </section>
  );
}


function testCaseSaveError(error: unknown, locale: string) {
  const code = getAPIErrorCode(error);
  if (code !== "invalid_programming_test_cases" && code !== "programming_reference_conflict") {
    return questionSaveError(error, locale);
  }
  const details = getAPIErrorDetail(error)?.details;
  const meta = details && typeof details === "object" ? details as Record<string, unknown> : {};
  const n = meta.case_number;
  const label = typeof n === "number" && Number.isInteger(n) && n >= 1 && n <= 50
    ? tx(locale, `样例 ${n} 未保存。`, `Test case ${n} was not saved. `)
    : tx(locale, "测试样例未保存。", "Test cases were not saved. ");
  if (code === "programming_reference_conflict") return label + questionSaveError(error, locale);
  if (meta.issue === "case_limit") {
    return label + tx(locale, "每题最多 50 个样例，请核对样例列表。", "Check the list of test cases. Each question supports up to 50.");
  }
  if (meta.issue === "conflicting_expectations") {
    return label + tx(locale, "同一输入有不同的预期结果，请核对。", "The same input has different expected results. Check the expected values.");
  }
  if (meta.issue === "paired_edit") {
    return label + tx(locale, "修改已有样例时，请同时修改输入和期望结果。", "Change both the input and expected result of an existing example.");
  }
  if (meta.issue === "arguments") {
    return label + tx(locale, "请核对输入与函数参数的数量、名称和格式。", "Check the number, names and format of the function arguments.");
  }
  if (meta.issue === "expected_result") {
    return label + tx(locale, "请核对预期结果及其格式。", "Check the expected result and its format.");
  }
  return label + tx(locale, "请核对输入、预期结果和题目的调用要求。", "Check the input, expected result and how the question requires the code to be called.");
}

type CaseDraft = { cases: TestCase[]; origins?: (number | null)[] };
const caseDraftShape = objectDraftCodec<CaseDraft>({ cases: [] });
const caseDraftCodec: DraftCodec<CaseDraft> = {
  encode: caseDraftShape.encode,
  decode(value) {
    const draft = caseDraftShape.decode(value);
    if (!draft || !draft.cases.every(row => row && typeof row.input === "string" && typeof row.expected_output === "string")) return null;
    if (draft.origins !== undefined && (!Array.isArray(draft.origins) || draft.origins.length !== draft.cases.length
      || draft.origins.some(id => id !== null && (!Number.isInteger(id) || id < 0)))) return null;
    return draft;
  },
};

function TestCasesPanel({ fieldKey, problem, readOnly, saving, locale, onDirtyChange, onSave }: {
  fieldKey: string;
  problem: ProblemInfo;
  readOnly: boolean;
  saving: boolean;
  locale: string;
  onDirtyChange: (key: string, dirty: boolean) => void;
  onSave: (problem: ProblemInfo, cases: TestCase[], origins?: (number | null)[]) => Promise<void>;
}) {
  const original = problem.test_cases ?? EMPTY_TEST_CASES;
  const manualEditing = useManualEditor(problem, ["test_cases"]);
  const [editRequested, setEditing] = useState(manualEditing && !readOnly);
  const editing = editRequested && !readOnly;
  const [cases, setCases] = useState<TestCase[]>(original);
  const initialOrigins = useMemo(() => original.map((_, index) => index), [original]);
  const [origins, setOrigins] = useState<(number | null)[] | undefined>(initialOrigins);
  const [activeIndex, setActiveIndex] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const dirty = editing && JSON.stringify(cases) !== JSON.stringify(original);
  useEffect(() => { if (!editing && !localDraft.savedAt) { setCases(original); setOrigins(initialOrigins); } }, [editing, original, initialOrigins]);
  useEffect(() => { onDirtyChange(fieldKey, dirty); return () => onDirtyChange(fieldKey, false); }, [dirty, fieldKey, onDirtyChange]);
  const localDraft = useDraftProtection<CaseDraft>({
    scope: `question:${useParams().taskId}:${encodeURIComponent(problem.q_id)}:tests`,
    value: { cases, origins }, baseline: { cases: original, origins: initialOrigins }, codec: caseDraftCodec,
    version: JSON.stringify(original), enabled: !readOnly, busy: saving,
    onRestore: restored => {
      setCases(restored.cases);
      setOrigins(restored.origins);
      if (JSON.stringify(restored.cases) !== JSON.stringify(original)
          || JSON.stringify(restored.origins) !== JSON.stringify(initialOrigins)) setEditing(true);
    },
  });
  const exampleCount = original.filter((item) => (item.visibility ?? "example") === "example").length;
  const hiddenCount = original.length - exampleCount;

  async function save() {
    if (localDraft.conflict) return focusDraftConflict(localDraft.controller().scope);
    setError(null);
    try {
      if (!await localDraft.runFormal(() => onSave(problem, cases, origins), { cases, origins })) return;
      onDirtyChange(fieldKey, false);
      setEditing(false);
    } catch (cause) {
      setError(testCaseSaveError(cause, locale));
    }
  }

  return (
    <section id={questionSaveAnchor(problem.q_id, "test_cases")} className="border-t px-4 py-4 sm:px-5">
      <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h4 className="text-sm font-bold text-foreground">{tx(locale, "测试样例", "Test Cases")}</h4>
          <p className="mt-1 text-xs text-muted-foreground">{tx(locale, `${exampleCount} 个公开样例 · ${hiddenCount} 个隐藏测试`, `${exampleCount} examples · ${hiddenCount} hidden tests`)}</p>
        </div>
        {!readOnly ? <button type="button" disabled={saving || localDraft.formalPending} onClick={() => { if (editing) localDraft.requestLeave(() => { localDraft.discardEdits(); setEditing(false); setError(null); }); else setEditing(true); }} className="inline-flex h-8 items-center gap-1.5 rounded-[6px] border px-2.5 text-xs font-semibold hover:bg-muted">{editing ? <X aria-hidden="true" className="h-3.5 w-3.5" /> : <Pencil aria-hidden="true" className="h-3.5 w-3.5" />}{editing ? tx(locale, "取消", "Cancel") : tx(locale, "修改", "Edit")}</button> : null}
      </div>

      {editing ? (
        <div className="mt-4 space-y-3">
          {cases.map((testCase, index) => (
            <article key={index} className="rounded-[8px] border bg-slate-50 p-4 dark:bg-slate-950/20">
              <div className="flex items-center justify-between gap-3">
                <input value={testCase.title ?? ""} onChange={(event) => setCases(updateCase(cases, index, { title: event.target.value }))} placeholder={tx(locale, `样例 ${index + 1}`, `Example ${index + 1}`)} className="h-9 min-w-0 flex-1 rounded-[6px] border bg-card px-3 text-sm font-semibold outline-none focus:border-primary" />
                <select value={testCase.visibility ?? "example"} onChange={(event) => setCases(updateCase(cases, index, { visibility: event.target.value as "example" | "hidden" }))} className="h-9 rounded-[6px] border bg-card px-2 text-xs outline-none focus:border-primary"><option value="example">{tx(locale, "公开样例", "Example")}</option><option value="hidden">{tx(locale, "隐藏测试", "Hidden")}</option></select>
                <button type="button" onClick={() => { setCases(cases.filter((_, i) => i !== index)); setOrigins(origins?.filter((_, i) => i !== index)); }} className="inline-flex h-9 w-9 items-center justify-center rounded-[6px] text-muted-foreground hover:bg-red-50 hover:text-danger"><Trash2 aria-hidden="true" className="h-4 w-4" /></button>
              </div>
              <div className="mt-3 grid gap-3 md:grid-cols-2">
                <CaseTextarea label={tx(locale, "输入", "Input")} value={testCase.input} onChange={(value) => setCases(updateCase(cases, index, { input: value }))} />
                <CaseTextarea label={tx(locale, "期望输出", "Expected Output")} value={testCase.expected_output} onChange={(value) => setCases(updateCase(cases, index, { expected_output: value }))} />
              </div>
              <div className="mt-3"><CaseTextarea label={tx(locale, "解释（可选）", "Explanation (optional)")} value={testCase.description} rows={2} onChange={(value) => setCases(updateCase(cases, index, { description: value }))} /></div>
            </article>
          ))}
          {origins?.includes(null) && (!original.length || original.some(row => row.io_mode === "function" || row.function_name)) &&
            <p className="text-xs text-muted-foreground">{tx(locale, "新增函数样例时，输入可写成参数数组。单个整数写 [4]，单个列表写 [[4]]。", "For a new function case, enter arguments as an array. Use [4] for one integer or [[4]] for one list.")}</p>}
          <button type="button" onClick={() => { setCases([...cases, emptyTestCase(cases.length + 1, original)]); setOrigins(origins && [...origins, null]); }} className="inline-flex h-9 items-center gap-2 rounded-[7px] border px-3 text-xs font-semibold hover:bg-muted"><Plus aria-hidden="true" className="h-3.5 w-3.5" />{tx(locale, "添加测试样例", "Add Test Case")}</button>
          <div className={cn("flex items-center justify-between gap-3 border-t bg-card py-2", (dirty || localDraft.formalPending) && "sticky bottom-0 z-10")}>
            <p className={cn("text-xs", error ? "text-danger" : "text-muted-foreground")}>{error ?? tx(locale, "隐藏测试只对教师可见。", "Hidden tests are visible only to teachers.")}</p>
            <ReviewSaveButton locale={locale} dirty={dirty} pending={localDraft.formalPending} disabled={saving} onClick={() => void save()} />
          </div>
        </div>
      ) : original.length ? (
        <div className="mt-4">
          <div className="mb-3">
            <CaseNumberPicker locale={locale} value={Math.min(activeIndex + 1, original.length)}
              options={original.map((item, index) => ({ number: index + 1, label: testCaseLabel(item.title, index, locale) }))}
              onChange={number => setActiveIndex(number - 1)} />
          </div>
          <TestCaseViewer testCase={original[Math.min(activeIndex, original.length - 1)]} locale={locale} />
        </div>
      ) : <p className="mt-4 rounded-[8px] bg-slate-50 px-4 py-5 text-sm text-muted-foreground dark:bg-slate-950/20">{problem.programming_scoring?.test_points === 0
        ? tx(locale, "测试配分为 0，尚无测试样例。", "Tests carry zero points. No test cases have been added.")
        : tx(locale, "尚无测试样例。", "No test cases have been added.")}</p>}
    </section>
  );
}

function TestCaseViewer({ testCase, locale }: { testCase: TestCase; locale: string }) {
  const functionMode = Boolean(testCase.function_name || testCase.io_mode === "function");
  const input = programmingCaseInput(testCase);
  const output = functionMode ? (testCase.expected_return ?? "") : testCase.expected_output;
  return (
    <article className="rounded-[8px] border bg-slate-50 p-4 dark:bg-slate-950/20">
      <div className="flex flex-wrap items-center gap-2 text-xs">
        <span className={cn("rounded-full px-2.5 py-1 font-semibold", (testCase.visibility ?? "example") === "hidden" ? "bg-slate-200 text-slate-700 dark:bg-slate-800 dark:text-slate-200" : "bg-blue-100 text-blue-700")}>{(testCase.visibility ?? "example") === "hidden" ? tx(locale, "隐藏测试", "Hidden") : tx(locale, "公开样例", "Example")}</span>
        <span className="text-muted-foreground">{functionMode ? tx(locale, "函数调用", "Function Call") : "stdin / stdout"}</span>
        {testCase.title && <span className="text-muted-foreground">{testCase.title}</span>}
      </div>
      <div className="mt-4 grid gap-4 md:grid-cols-2">
        <CodeBlock label={tx(locale, "输入", "Input")} value={input} />
        <CodeBlock label={tx(locale, "期望输出", "Expected Output")} value={output} />
      </div>
      {testCase.description ? <div className="mt-4"><p className="text-xs font-semibold text-muted-foreground">{tx(locale, "解释", "Explanation")}</p><p className="mt-1 text-sm leading-6 text-foreground">{testCase.description}</p></div> : null}
    </article>
  );
}

function CodeBlock({ label, value }: { label: string; value: string }) {
  return <div><p className="text-xs font-semibold text-muted-foreground">{label}</p><pre className="mt-2 min-h-[72px] overflow-x-auto whitespace-pre-wrap [overflow-wrap:anywhere] rounded-[7px] bg-slate-900 px-4 py-3 font-mono text-xs leading-5 text-slate-100">{value || "—"}</pre></div>;
}

function CaseTextarea({ label, value, rows = 4, onChange }: { label: string; value: string; rows?: number; onChange: (value: string) => void }) {
  return <label className="grid gap-1.5 text-xs font-semibold text-muted-foreground">{label}<textarea aria-label={label} value={value} rows={rows} onChange={(event) => onChange(event.target.value)} className="w-full resize-y rounded-[6px] border bg-card px-3 py-2 font-mono text-xs leading-5 text-foreground outline-none focus:border-primary" /></label>;
}

function QuestionNavigator({ previous, next, locale, onNavigate, compact = false }: { previous: ProblemInfo | null; next: ProblemInfo | null; locale: string; onNavigate: (qId: string) => void; compact?: boolean }) {
  return (
    <div className="flex gap-2">
      <button type="button" disabled={!previous} onClick={() => previous && onNavigate(previous.q_id)} className={cn("inline-flex items-center justify-center gap-1.5 rounded-[6px] border text-xs font-semibold hover:bg-muted disabled:opacity-30", compact ? "h-8 w-8 px-0" : "h-9 px-3")} aria-label={tx(locale, "上一题", "Previous question")}><ArrowUp aria-hidden="true" className="h-3.5 w-3.5" />{compact ? null : tx(locale, "上一题", "Previous")}</button>
      <button type="button" disabled={!next} onClick={() => next && onNavigate(next.q_id)} className={cn("inline-flex items-center justify-center gap-1.5 rounded-[6px] border text-xs font-semibold hover:bg-muted disabled:opacity-30", compact ? "h-8 w-8 px-0" : "h-9 px-3")} aria-label={tx(locale, "下一题", "Next question")}>{compact ? null : tx(locale, "下一题", "Next")}<ArrowDown aria-hidden="true" className="h-3.5 w-3.5" /></button>
    </div>
  );
}

function isKeyboardNavigationBlocked(target: EventTarget | null) {
  if (!(target instanceof HTMLElement)) return false;
  return Boolean(target.closest("input, textarea, select, [contenteditable='true'], [role='dialog'], [role='separator'], [data-source-preview-panel]"));
}

function updateCase(cases: TestCase[], index: number, patch: Partial<TestCase>) {
  return cases.map((testCase, itemIndex) => itemIndex === index ? { ...testCase, ...patch } : testCase);
}

function emptyTestCase(index: number, original: TestCase[]): TestCase {
  const functionCases = original.length > 0 && original.every(row => row.io_mode === "function" || row.function_name);
  return { title: `样例 ${index}`, visibility: "example", purpose: "normal", io_mode: functionCases ? "function" : "stdin", input: "", expected_output: "", description: "", source: "teacher", sandbox_feasible: true };
}


function openRiskCount(problem: ProblemInfo) {
  return questionReviewIssues(problem).length;
}

function riskShortLabel(code: string, locale: string) {
  if (code === "recognition_partial") return tx(locale, "识别覆盖或内容尚待核对", "Recognition coverage or content needs review");
  if (code === "recognition_needs_review") return tx(locale, "转写内容需对照原件", "Check transcription against the source");
  const zh: Record<string, string> = { low_confidence: "低置信匹配", source_conflict: "来源冲突", ai_source_conflict: "SmarTAI 与原文件冲突", parse_anomaly: "解析异常", generation_failed: "生成失败", invalid_test_case: "测试样例无效", reference_solution_failed_case: "参考解未通过测试", rubric_step_reference_conflict: "评分步骤未对应", max_score_not_found: "未匹配到本题满分，暂按 10 分" };
  const en: Record<string, string> = { low_confidence: "Low confidence", source_conflict: "Source conflict", ai_source_conflict: "SmarTAI/source conflict", parse_anomaly: "Parse anomaly", generation_failed: "Generation failed", invalid_test_case: "Invalid test case", reference_solution_failed_case: "Reference solution failed", rubric_step_reference_conflict: "Rubric alignment issue", max_score_not_found: "No matched score; temporarily 10" };
  return (locale === "zh-CN" ? zh[code] : en[code]) ?? tx(locale, "资料有待核对，请对照原件确认。", "Check the material against the source and confirm.");
}

function maxScoreSourceLabel(source: ProblemInfo["max_score_source"], locale: string) {
  const labels = {
    default_10: ["系统默认 10 分", "System default of 10 points"],
    question_stem: ["来自题干标注", "From the question text"],
    uniform: ["来自统一满分设置", "From the uniform score setting"],
    per_question_text: ["来自每题分值说明的识别结果", "Interpreted from the per-question score note"],
    teacher_edited: ["已由教师手动修改", "Manually edited by the teacher"],
    legacy: ["来自历史题目数据", "From legacy question data"],
  } as const;
  const value = labels[source ?? "legacy"];
  return locale === "zh-CN" ? value[0] : value[1];
}

function formatScore(value: number) {
  return Number.isInteger(value) ? String(value) : value.toFixed(2).replace(/0+$/, "").replace(/\.$/, "");
}

function questionAnchorId(qId: string) {
  return `question-${qId.replace(/[^a-zA-Z0-9_-]/g, "-")}`;
}

function scrollQuestionIntoView(qId: string, behavior: ScrollBehavior) {
  const element = document.getElementById(questionAnchorId(qId));
  if (!element) return;
  const stickyHeaderOffset = 86;
  const top = window.scrollY + element.getBoundingClientRect().top - stickyHeaderOffset;
  window.scrollTo({ top: Math.max(0, top), left: 0, behavior });
}

function tx(locale: string, zh: string, en: string) {
  return locale === "zh-CN" ? zh : en;
}
