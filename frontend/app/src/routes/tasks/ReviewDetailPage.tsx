import { ReviewSearchHint } from "@/components/tasks/ReviewSearchHint";
import { useReviewTask } from "@/hooks/useReviewTask";
import { ProgrammingCaseDetails } from "@/components/tasks/ProgrammingJudgeResults";
import { ScoreRoundingNotes } from "@/components/tasks/ScoreRoundingNotes";
import { userFacingError } from "@/lib/taskActionGuards";
import { ReviewIssueNotes } from "@/components/tasks/ReviewQueue";
import { validExpertResults, hasPartialExperts, correctionReviewResolved } from "@/components/tasks/resultsModel";
import { isCorrectionReviewConfirmed, correctionReviewBlocked, correctionReviewNextBlocked } from "@/components/tasks/resultsReviewModel";
import { focusReviewLocation, ReviewSaveButton, ReviewConfirmButton, ReviewBlockDialog, RetryFailedGrading, ReviewStageActions } from "@/components/tasks/ReviewConfirmation";
import { type ReviewBlocker } from "@/lib/reviewConfirmation";
import { DraftField, type DraftFieldHandle } from "@/components/ui/DraftField";
import { ResultQuestionQuery, useResultQuestionFilter } from "@/components/tasks/ResultQuestionQuery";
import { KnowledgeCitationPreview } from "@/components/knowledge-base/KnowledgeCitationPreview";
import { citationNeedsReview } from "@/types/knowledgeCitation";
import {
  AlertTriangle,
  ArrowDown,
  ArrowLeft,
  ArrowRight,
  ArrowUp,
  Check,
  LoaderCircle,
} from "lucide-react";
import { useCallback, useEffect, useId, useMemo, useRef, useState, type ReactNode } from "react";
import { Link, Navigate, useLocation, useNavigationType, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { toast } from "sonner";
import { normalizeAPIError } from "@/api/client";
import { reviewResultPath } from "@/api/tasks";
import { useTaskResult, useTaskFinalization, useUpdateCorrectionReview } from "@/api/hooks/tasks";
import { NewTaskStepper } from "@/components/new-task/NewTaskStepper";
import {
  buildResultsModel,
  aiCorrectionScore,
  correctionScoreSource,
  pendingScoreReview,
  correctionReviewDraftScore,
  effectiveCorrectionScore,
  formatConfidence,
  formatEvidenceAmount,
  formatScore,
  scoringRows,
  formatScoringRow,
  reviewConfirmationScore,
  type QuestionSummary,
  type StudentSummary,
} from "@/components/tasks/resultsModel";
import { collectResultReviewItems, correctionReviewNotes, pausedGradingMessage } from "@/components/tasks/resultsReviewModel";
import { StudentAnswerContent } from "@/components/tasks/StudentAnswerContent";
import { MarkdownMath } from "@/components/ui/MarkdownMath";
import { useI18n } from "@/i18n/I18nProvider";
import type { Locale } from "@/i18n/messages";
import { cn } from "@/lib/cn";
import { reviewCellKey } from "@/lib/reviewOverview";
import { questionTypeLabel } from "@/lib/reviewLabels";
import { getSafeTaskReturnTo, getTaskDestination } from "@/lib/taskFlow";
import { ResultQuestionSidebar, type ResultQuestionState } from "@/routes/tasks/results/ResultQuestionSidebar";
import type { Correction, ExpertResult, StepScore } from "@/types";

type ReviewDraft = {
  score: string;
  comment: string;
};

function savedReviewDraft(correction?: Correction): ReviewDraft {
  return { score: correction ? correctionReviewDraftScore(correction) : "", comment: correction?.teacher_comment ?? "" };
}

/** R02: one student, every question, one continuous and auditable teacher-review workspace. */
export function ReviewDetailPage() { const { taskId, studentId } = useParams(); return <ReviewDetailForm key={`${taskId}:${studentId}`} />; }
function ReviewDetailForm() {
  const { collection, taskId, taskQuery, studentId, questionId } = useReviewTask();
  const row = collection?.row;
  const maximum = collection?.work.questions.reduce((sum, q) => sum + q.max_score, 0);
  const { locale } = useI18n();
  const navigate = useNavigate();
  const [blockedReviews, setBlockedReviews] = useState<ReviewBlocker[]>([]);
  const [searchParams, setSearchParams] = useSearchParams();
  const location = useLocation();
  const preserveScroll = useNavigationType() === "REPLACE" && location.state?.preserveScroll === true;
  const batchResults = useTaskResult(collection ? undefined : taskId);
  const resultQuery = collection?.resultQuery ?? batchResults;
  const updateReview = useUpdateCorrectionReview();
  const finalizationQuery = useTaskFinalization(collection ? undefined : taskId);
  const model = useMemo(() => buildResultsModel(taskQuery.data, resultQuery.data, "id"), [resultQuery.data, taskQuery.data]);
  const student = model.students.find((item) => item.id === studentId) ?? null;
  const requestedQuestionId = questionId === "all" ? "" : questionId ?? "";
  const questionQuery = searchParams.get("question") ?? "";
  const overviewHref = collection ? collection.overview : taskId
    ? getSafeTaskReturnTo(taskId, searchParams.get("returnTo")) ?? `/tasks/${encodeURIComponent(taskId)}/review`
    : "/history";

  const { filter: questionFilter, visibleQuestions } = useResultQuestionFilter({ taskId, questions: model.questions, locale, studentId, queryParam: "question", order: "source" });
  const questionById = useMemo(() => new Map(model.questions.map((question) => [question.id, question])), [model.questions]);
  const correctionByQuestionId = useMemo(
    () => new Map(student?.corrections.map((item) => [item.q_id, item]) ?? []),
    [student?.corrections],
  );
  const reviewItems = useMemo(() => collectResultReviewItems(model, model.students, locale).filter(item => !isCorrectionReviewConfirmed(item.correction)), [model, locale]);
  const pendingReviewItems = reviewItems;
  const blockingReviewItems = useMemo(
    () => reviewItems.filter((item) => correctionReviewNextBlocked(item.correction)),
    [reviewItems],
  );
  const requiredReviewKeys = useMemo(
    () => new Set(reviewItems.map((item) => reviewCellKey(item.student.id, item.question.id))),
    [reviewItems],
  );
  const studentIndex = model.students.findIndex((item) => item.id === studentId);
  const previousStudent = studentIndex > 0 ? model.students[studentIndex - 1] : null;
  const nextStudent = studentIndex >= 0 && studentIndex < model.students.length - 1
    ? model.students[studentIndex + 1]
    : null;
  const [activeQuestionId, setActiveQuestionId] = useState(requestedQuestionId);
  const activeIndex = Math.max(0, visibleQuestions.findIndex((question) => question.id === activeQuestionId));
  const activeQuestion = visibleQuestions[activeIndex] ?? visibleQuestions[0] ?? null;
  const previousQuestion = activeIndex > 0 ? visibleQuestions[activeIndex - 1] : null;
  const nextQuestion = activeIndex >= 0 && activeIndex < visibleQuestions.length - 1
    ? visibleQuestions[activeIndex + 1]
    : null;

  const [drafts, setDrafts] = useState<Record<string, ReviewDraft>>({});
  const [scoreErrors, setScoreErrors] = useState<Record<string, string>>({});
  const [saveErrors, setSaveErrors] = useState<Record<string, string>>({});
  const [pendingReview, setPendingReview] = useState<{ id: string; edited: boolean } | null>(null);
  const [batchProgress, setBatchProgress] = useState<{ completed: number; total: number } | null>(null);
  const [batchError, setBatchError] = useState("");
  const batchSavingRef = useRef(false);
  const saveInFlightRef = useRef(false);
  const activeStudentKeyRef = useRef("");
  activeStudentKeyRef.current = `${taskId ?? ""}:${student?.id ?? ""}`;
  const positionedRouteRef = useRef<string | null>(null);
  const searchParamsRef = useRef(searchParams);

  useEffect(() => {
    activeStudentKeyRef.current = `${taskId ?? ""}:${student?.id ?? ""}`;
    return () => { activeStudentKeyRef.current = ""; };
  }, [student?.id, taskId]);

  useEffect(() => {
    searchParamsRef.current = searchParams;
  }, [searchParams]);

  const dirtyQuestionIds = useMemo(() => new Set(student?.corrections.flatMap((correction) => {
    const draft = drafts[correction.q_id];
    if (!draft) return [];
    const changed = draft.score !== correctionReviewDraftScore(correction)
      || draft.comment !== (correction.teacher_comment ?? "");
    return changed ? [correction.q_id] : [];
  }) ?? []), [drafts, student]);
  const dirty = dirtyQuestionIds.size > 0;
  const savingReviews = pendingReview !== null || batchProgress !== null || updateReview.isPending;
  const savingNavigationMessage = tx(locale,
    "正在保存复核结果，请稍候再切换学生或离开。保存完成后可继续操作。",
    "Saving review results. Please wait before switching students or leaving; you can continue when saving finishes.");
  useEffect(() => {
    const beforeUnload = (event: BeforeUnloadEvent) => {
      if (!saveInFlightRef.current && !batchSavingRef.current) return;
      event.preventDefault(); event.returnValue = "";
    };
    window.addEventListener("beforeunload", beforeUnload);
    return () => window.removeEventListener("beforeunload", beforeUnload);
  }, []);
  const reviewDrafts = useRef(new Map<string, DraftFieldHandle>());
  const mounted = useRef(true);
  const businessBusy = useRef(false);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);


  const buildHref = useCallback((nextStudentId: string, nextQuestionId: string, preserveFilters = true) => {
    if (collection) return collection.detail(nextStudentId, nextQuestionId);
    const nextParams = preserveFilters ? new URLSearchParams(searchParams) : new URLSearchParams();
    nextParams.delete("student");
    if (!preserveFilters) {
      const returnTo = searchParams.get("returnTo");
      if (returnTo) nextParams.set("returnTo", returnTo);
    }
    const serialized = nextParams.toString();
    return `/tasks/${encodeURIComponent(taskId ?? "")}/review/${encodeURIComponent(nextStudentId)}/${encodeURIComponent(nextQuestionId)}${serialized ? `?${serialized}` : ""}`;
  }, [collection, searchParams, taskId]);

  const navigateTo = useCallback((href: string) => navigate(href), [navigate]);

  const setFilter = useCallback((key: "question", value: string) => {
    const next = new URLSearchParams(searchParamsRef.current);
    next.delete("student");
    if (value.trim()) next.set(key, value);
    else next.delete(key);
    searchParamsRef.current = next;
    setSearchParams(next, { replace: true, state: { preserveScroll: true } });
  }, [setSearchParams]);

  const goToStudent = useCallback((nextStudentId: string) => {
    if (saveInFlightRef.current || batchSavingRef.current) {
      toast.info(savingNavigationMessage);
      return;
    }
    navigate(buildHref(nextStudentId, "all"));
  }, [buildHref, navigate, savingNavigationMessage]);

  const scrollToQuestion = useCallback((targetId: string, behavior: ScrollBehavior = "smooth") => {
    setActiveQuestionId(targetId);
    const element = document.getElementById(questionAnchorId(targetId));
    if (!element) return;
    const top = window.scrollY + element.getBoundingClientRect().top - 86;
    window.scrollTo({ top: Math.max(0, top), left: 0, behavior });
  }, []);

  const requestQuestionNavigation = useCallback((targetId: string) => {
    if (targetId === activeQuestionId || saveInFlightRef.current || batchSavingRef.current) {
      scrollToQuestion(targetId);
      return;
    }
    scrollToQuestion(targetId);
  }, [activeQuestionId, dirty, scrollToQuestion]);

  useEffect(() => {
    const requested = visibleQuestions.find(question => question.id === requestedQuestionId);
    if (preserveScroll || !requested || !studentId) return;
    // Repeat issue navigation must reposition even when its URL is unchanged.
    const routeKey = `${location.key}:${studentId}:${requestedQuestionId}:${questionQuery}`;
    if (positionedRouteRef.current === routeKey) return;
    let secondFrame = 0;
    const firstFrame = window.requestAnimationFrame(() => {
      secondFrame = window.requestAnimationFrame(() => {
        positionedRouteRef.current = routeKey;
        setActiveQuestionId(requested.id);
        const anchor = `teacher-result-${requested.id}`;
        if (location.hash !== `#${encodeURIComponent(anchor)}` || !focusReviewLocation(anchor)) scrollToQuestion(requested.id, "auto");
      });
    });
    return () => {
      window.cancelAnimationFrame(firstFrame);
      if (secondFrame) window.cancelAnimationFrame(secondFrame);
    };
  }, [location.key, location.hash, preserveScroll, questionQuery, requestedQuestionId, scrollToQuestion, studentId, visibleQuestions]);

  useEffect(() => {
    if (!visibleQuestions.length) return;
    let frame = 0;
    const updateActiveQuestion = () => {
      frame = 0;
      const root = document.scrollingElement ?? document.documentElement;
      const atEnd = root.scrollHeight > window.innerHeight + 1
        && window.scrollY + window.innerHeight >= root.scrollHeight - 2;
      let nextActive = atEnd ? visibleQuestions[visibleQuestions.length - 1]?.id ?? "" : visibleQuestions[0]?.id ?? "";
      if (!atEnd) {
        for (const question of visibleQuestions) {
          const element = document.getElementById(questionAnchorId(question.id));
          if (!element || element.getBoundingClientRect().top > 112) break;
          nextActive = question.id;
        }
      }
      if (nextActive) setActiveQuestionId(nextActive);
    };
    const schedule = () => {
      if (!frame) frame = window.requestAnimationFrame(updateActiveQuestion);
    };
    updateActiveQuestion();
    window.addEventListener("scroll", schedule, { passive: true });
    window.addEventListener("resize", schedule);
    return () => {
      window.removeEventListener("scroll", schedule);
      window.removeEventListener("resize", schedule);
      if (frame) window.cancelAnimationFrame(frame);
    };
  }, [visibleQuestions]);

  useEffect(() => {
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
      if (isInteractiveTarget(event.target)) return;
      if (event.key === "ArrowLeft" && previousStudent) {
        event.preventDefault();
        goToStudent(previousStudent.id);
      } else if (event.key === "ArrowRight" && nextStudent) {
        event.preventDefault();
        goToStudent(nextStudent.id);
      } else if (event.key === "ArrowUp" && previousQuestion) {
        event.preventDefault();
        requestQuestionNavigation(previousQuestion.id);
      } else if (event.key === "ArrowDown" && nextQuestion) {
        event.preventDefault();
        requestQuestionNavigation(nextQuestion.id);
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [goToStudent, nextQuestion, nextStudent, previousQuestion, previousStudent, requestQuestionNavigation]);

  if (taskId && taskQuery.data?.status === "grading") return <Navigate replace to={`/tasks/${taskId}/grading/progress`} />;
  if (taskId && taskQuery.data && ![
    "graded", "finalized",
  ].includes(taskQuery.data.status)) return <Navigate replace to={getTaskDestination(taskQuery.data)} />;

  const loading = taskQuery.isLoading || resultQuery.isLoading;
  const failed = taskQuery.isError || resultQuery.isError;

  function updateDraft(qId: string, patch: Partial<ReviewDraft>) {
    const baseline = savedReviewDraft(correctionByQuestionId.get(qId));
    setDrafts((current) => {
      const next = { ...(current[qId] ?? baseline), ...patch };
      return next.score === baseline.score && next.comment === baseline.comment
        ? omitKey(current, qId) : { ...current, [qId]: next };
    });
    setScoreErrors((current) => omitKey(current, qId));
    setSaveErrors((current) => omitKey(current, qId));
  }

  function prepareConfirmedReview(question: QuestionSummary) {
    if (!taskId || !student) {
      return { ok: false as const, message: tx(locale, "缺少任务或学生信息。", "Task or student information is missing.") };
    }
    const correction = correctionByQuestionId.get(question.id);
    if (!correction) {
      return { ok: false as const, message: tx(locale, "找不到这道题的批改结果。", "This grading result could not be found.") };
    }
    const draft = drafts[question.id] ?? savedReviewDraft(correction);
    const normalizedScore = draft.score.trim();
    const numericScore = reviewConfirmationScore(correction, draft.score);
    if (!normalizedScore && numericScore === null) {
      const message = tx(locale, "SmarTAI 没有生成有效分数，请先手动输入最终分。", "SmarTAI did not produce a valid score. Enter a final score manually.");
      setScoreErrors((current) => ({
        ...current,
        [question.id]: message,
      }));
      return { ok: false as const, message, notes: correctionReviewNotes(correction, locale).filter(note => note.severity === "blocking") };
    }
    if (numericScore === null || !Number.isFinite(numericScore) || numericScore < 0 || numericScore > correction.max_score) {
      const message = tx(locale, `请输入 0–${String(correction.max_score)} 之间的分数。`, `Enter a score from 0 to ${String(correction.max_score)}.`);
      setScoreErrors((current) => ({
        ...current,
        [question.id]: message,
      }));
      return { ok: false as const, message };
    }
    return {
      ok: true as const,
      numericScore,
      teacherComment: draft.comment,
    };
  }

  async function persistReview(question: QuestionSummary, expectedWorkflowRevision: number, confirm: boolean) {
    const prepared = prepareConfirmedReview(question);
    if (!prepared.ok) return prepared;
    if (collection?.student || !taskId || !student) {
      return { ok: false as const, message: tx(locale, "缺少任务或学生信息。", "Task or student information is missing.") };
    }
    if (businessBusy.current || reviewDrafts.current.get(question.id)?.conflict) return { ok: false as const, message: tx(locale, "请先处理草稿冲突，或等待保存完成。", "Resolve the draft conflict or wait for saving to finish.") };
    const submittedDraft = drafts[question.id];
    businessBusy.current = true;
    const savingStudentKey = `${taskId}:${student.id}`;
    saveInFlightRef.current = true;
    setPendingReview({ id: question.id, edited: dirtyQuestionIds.has(question.id) });
    setScoreErrors((current) => omitKey(current, question.id));
    setSaveErrors((current) => omitKey(current, question.id));
    try {
      const response = await updateReview.mutateAsync({
        taskId,
        studentId: student.id,
        qId: question.id,
        expected_workflow_revision: expectedWorkflowRevision,
        teacher_score: prepared.numericScore,
        teacher_comment: prepared.teacherComment,
        confirm,
      });
      if (collection && !batchSavingRef.current) await collection.refresh();
      if (!mounted.current || activeStudentKeyRef.current !== savingStudentKey) return { ok: false as const, message: tx(locale, "编辑页面已变化。", "The editor has changed.") };
      if (await reviewDrafts.current.get(question.id)?.clear(submittedDraft) === false) return { ok: false as const, message: tx(locale, "保存期间又有修改，当前输入已保留。", "Input changed while saving. Your current input is preserved.") };
      if (!mounted.current || activeStudentKeyRef.current !== savingStudentKey) return { ok: false as const, message: tx(locale, "编辑页面已变化。", "The editor has changed.") };
      // A clean editor follows the current result, even if a newer revision
      // arrived while this save was completing.
      setDrafts((current) => omitKey(current, question.id));
      return { ok: true as const, workflowRevision: response.workflow_revision };
    } catch (error) {
      const normalized = normalizeAPIError(error);
      if (activeStudentKeyRef.current === savingStudentKey) {
        setSaveErrors((current) => ({ ...current, [question.id]: userFacingError(normalized, locale) }));
      }
      if (normalized.status === 409) void Promise.all([taskQuery.refetch(), resultQuery.refetch()]);
      return { ok: false as const, message: userFacingError(normalized, locale) };
    } finally {
      businessBusy.current = false;
      saveInFlightRef.current = false;
      if (activeStudentKeyRef.current === savingStudentKey) setPendingReview(null);
    }
  }

  function continueAfterQuestion(question: QuestionSummary, guardOtherUnsavedChanges: boolean) {
    const currentKey = student ? reviewCellKey(student.id, question.id) : "";
    const nextReview = pendingReviewItems.find((item) => reviewCellKey(item.student.id, item.question.id) !== currentKey);
    if (!nextReview) {
      if (guardOtherUnsavedChanges) navigate(overviewHref);
      else navigateTo(overviewHref);
      return;
    }
    if (nextReview.student.id === student?.id && visibleQuestions.some((item) => item.id === nextReview.question.id)) {
      window.requestAnimationFrame(() => {
        if (guardOtherUnsavedChanges) requestQuestionNavigation(nextReview.question.id);
        else scrollToQuestion(nextReview.question.id);
      });
      return;
    }
    const href = buildHref(nextReview.student.id, nextReview.question.id, false);
    if (guardOtherUnsavedChanges) navigate(href);
    else navigateTo(href);
  }

  async function confirmAndContinue(question: QuestionSummary) {
    if (!taskQuery.data || saveInFlightRef.current || batchSavingRef.current || updateReview.isPending) return;
    const savingStudentKey = activeStudentKeyRef.current;
    const correction = correctionByQuestionId.get(question.id);
    const source = correction ? correctionScoreSource(correction) : null;
    if ((source === "teacher_confirmed_same" || source === "teacher_changed")
      && correction?.review_status === "confirmed" && !dirtyQuestionIds.has(question.id)) {
      continueAfterQuestion(question, dirtyQuestionIds.size > 0);
      return;
    }
    if (dirtyQuestionIds.has(question.id)) return;
    const outcome = await persistReview(question, taskQuery.data.workflow_revision, true);
    if (!outcome.ok || activeStudentKeyRef.current !== savingStudentKey) return;
    toast.success(tx(locale, "该题复核结果已确认", "This question review is confirmed"));
    continueAfterQuestion(question, dirtyQuestionIds.size > 0);
  }

  async function saveResult(question: QuestionSummary) {
    if (!taskQuery.data || saveInFlightRef.current || batchSavingRef.current || !dirtyQuestionIds.has(question.id)) return;
    const outcome = await persistReview(question, taskQuery.data.workflow_revision, false);
    if (outcome.ok) toast.success(tx(locale, "批改结果已保存。", "Grading result saved."));
  }

  async function confirmStudentReviews() {
    if (!taskQuery.data || !student || saveInFlightRef.current || batchSavingRef.current || updateReview.isPending) return;
    setBatchError("");
    const candidates = model.questions.filter((question) => {
      const correction = correctionByQuestionId.get(question.id);
      return correction && (dirtyQuestionIds.has(question.id) || (!isCorrectionReviewConfirmed(correction) && !correctionReviewResolved(correction)));
    });
    // Unsaved drafts require a decision first. A missing saved score only
    // excludes its own question from confirmation.
    const pending: QuestionSummary[] = [];
    const blockers: ReviewBlocker[] = [];
    for (const question of candidates) {
      const prepared = prepareConfirmedReview(question);
      if (prepared.ok) {
        pending.push(question);
      } else {
        const notes = prepared.notes?.length ? prepared.notes : [{ label: prepared.message }];
        blockers.push(...notes.map(note => ({ label: `${student.name} · ${tx(locale, `第 ${question.label} 题`, `Question ${question.label}`)} · ${note.label}`, href: buildHref(student.id, question.id, false) })));
      }
    }
    if (blockers.length && (dirtyQuestionIds.size || !pending.length)) {
      setBlockedReviews(blockers);
      return;
    }
    if (dirtyQuestionIds.size) {
      toast.info(tx(locale, "请先保存修改后的分数或评语。", "Save your score or comment changes first."));
      scrollToQuestion([...dirtyQuestionIds][0]);
      return;
    }
    batchSavingRef.current = true;
    const savingStudentKey = activeStudentKeyRef.current;
    setBatchProgress({ completed: 0, total: pending.length });
    let revision = taskQuery.data.workflow_revision;
    let completed = 0;
    try {
      for (const question of pending) {
        if (activeStudentKeyRef.current !== savingStudentKey) return;
        const outcome = await persistReview(question, revision, true);
        if (activeStudentKeyRef.current !== savingStudentKey) return;
        if (!outcome.ok) {
          setBatchError(tx(locale, `已确认 ${completed}/${pending.length}，其余未确认。${outcome.message}`, `Confirmed ${completed}/${pending.length}; the rest were not confirmed. ${outcome.message}`));
          return;
        }
        revision = outcome.workflowRevision;
        completed += 1;
        setBatchProgress({ completed, total: pending.length });
      }
      if (blockers.length) setBlockedReviews(blockers);
      else toast.success(tx(locale, "该学生全部批改结果已确认。", "All grading results for this student are confirmed."));
    } finally {
      batchSavingRef.current = false;
      if (collection) void collection.refresh();
      if (activeStudentKeyRef.current === savingStudentKey) setBatchProgress(null);
    }
  }

  const lockedResultsReason = blockingReviewItems.length
    ? tx(
        locale,
        `结果分析尚未解锁：还有 ${blockingReviewItems.length} 个关键问题，必须先处理。`,
        `Results & Analysis is locked: ${blockingReviewItems.length} response${blockingReviewItems.length === 1 ? " has" : "s have"} a required issue and must be corrected.`,
      )
    : tx(
        locale,
        "没有阻断项，可以查看结果分析。",
        "No blocking items remain. Continue to Results & Analysis.",
      );

  function activateLockedResults() {
    toast.info(lockedResultsReason);
    if (dirty) {
      navigate(overviewHref);
      return;
    }
    const first = blockingReviewItems[0];
    if (!first) {
      navigate(overviewHref);
    } else if (first.student.id === student?.id && visibleQuestions.some((item) => item.id === first.question.id)) {
      scrollToQuestion(first.question.id);
    } else {
      navigate(buildHref(first.student.id, first.question.id, false));
    }
  }

  const pendingSaves: ReviewBlocker[] = [];
  if (pendingReview && student) {
    const number = model.questions.find(q => q.id === pendingReview.id)?.label ?? pendingReview.id;
    const label = pendingReview.edited ? tx(locale, "正在保存分数与评语", "Saving score and feedback") : tx(locale, "正在确认批改结果", "Confirming grading result");
    const anchor = pendingReview.edited ? `teacher-result-${pendingReview.id}` : questionAnchorId(pendingReview.id);
    pendingSaves.push({ label: `${student.name} · ${tx(locale, `第 ${number} 题`, `Question ${number}`)} · ${label}`,
      href: `${buildHref(student.id, pendingReview.id, false)}#${encodeURIComponent(anchor)}` });
  } else if (savingReviews) {
    pendingSaves.push({ href: "#result-confirm-progress", label: tx(locale, "正在保存复核结果", "Saving review results")
      + (batchProgress ? ` · ${batchProgress.completed}/${batchProgress.total}` : "") });
  }
  return (
    <div className="w-full max-w-[1300px] pb-8">
      {!collection?.student && student?.corrections.map((correction) => {
        const baseline = savedReviewDraft(correction);
        return <DraftField key={correction.q_id} id={correction.q_id} handles={reviewDrafts}
          scope={`results-review:${taskId}:${encodeURIComponent(studentId ?? "")}:${encodeURIComponent(correction.q_id)}`}
          value={drafts[correction.q_id] ?? baseline} baseline={baseline} version={JSON.stringify(correction)}
          busy={savingReviews} onRestore={(restored) => updateDraft(correction.q_id, restored)} />;
      })}
      <div className="flex min-h-9 flex-col-reverse items-start justify-between gap-3 sm:flex-row sm:gap-5">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-x-5 gap-y-1">
            <h1 className="text-[28px] font-bold leading-9 tracking-[-0.02em] text-foreground sm:text-[30px]">
              {tx(locale, `复核详情：${student?.name ?? "—"}`, `Review Detail: ${student?.name ?? "—"}`)}
            </h1>
            {row && row.raw_total != null && student && <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-sm font-medium tabular-nums">
              <span>{tx(locale, "总分", "Total")} <strong className="text-primary">{row.raw_total} / {formatScore(maximum)}</strong></span>
              {row.late && <>
                <span className="rounded-md bg-red-100 px-2 py-1 text-xs font-semibold text-red-700 dark:bg-red-950 dark:text-red-300">{tx(locale, "迟交", "Late")}</span>
                <span className="text-muted-foreground">{tx(locale, "上限", "Cap")} {row.cap}</span>
                <span>{tx(locale, "实际得分", "Final score")} <strong className="text-primary">{row.total} / {formatScore(maximum)}</strong></span>
              </>}
            </div>}
          </div>
          {student ? <p className="mt-1 text-[12px] text-muted-foreground">{collection?.number(student.id) ?? student.id} · {tx(locale, "全部题目连续复核", "Continuous review of all questions")}</p> : null}
        </div>
        {taskId ? (
          <Link to={overviewHref} className="inline-flex h-9 shrink-0 self-end items-center gap-1.5 rounded-[8px] border bg-card px-3 text-xs font-semibold text-foreground hover:bg-muted sm:self-auto">
            <ArrowLeft aria-hidden="true" className="h-3.5 w-3.5" />
            {tx(locale, "返回复核总览", "Back to Review Overview")}
          </Link>
        ) : null}
      </div>
      <ReviewBlockDialog locale={locale} issues={blockedReviews} onClose={() => setBlockedReviews([])} />
      <NewTaskStepper
        currentStep={6}
        blockedFromStep={blockingReviewItems.length || (finalizationQuery.data?.remaining_review_count ?? 0) > 0 ? 7 : undefined}
        lockedStep={7}
        lockedStepReason={lockedResultsReason}
        onLockedStepActivate={activateLockedResults}
      />

      {!taskId ? (
        <PageState title={tx(locale, "缺少任务 ID", "Task ID is missing")} />
      ) : loading ? (
        <PageState title={tx(locale, "正在加载复核详情…", "Loading review detail…")} busy />
      ) : failed ? (
        <PageState title={tx(locale, "无法加载复核详情", "Could not load review detail")} action={tx(locale, "重试", "Retry")} onAction={() => void Promise.all([taskQuery.refetch(), resultQuery.refetch()])} />
      ) : !student || !model.questions.length ? (
        <PageState title={tx(locale, "找不到对应的学生或题目", "Student or question not found")} href={overviewHref} action={tx(locale, "返回总览", "Back to Overview")} />
      ) : (
        <>
          <StudentNavigation
            className="mt-5"
            locale={locale}
            current={{ id: student.id, primary: student.name, secondary: collection?.number(student.id) ?? student.id }}
            previous={previousStudent}
            next={nextStudent}
            onSelect={goToStudent}
          />
          {savingReviews ? <p id="result-confirm-progress" role="status" className="mt-2 rounded-lg bg-primary/5 px-3 py-2 text-xs text-primary">{savingNavigationMessage}</p> : null}

          {!collection && student.corrections.some(item => effectiveCorrectionScore(item) === null || pausedGradingMessage(item, locale)) ? <section className="mt-4 rounded-lg border bg-card p-4"><RetryFailedGrading taskId={taskId} jobId={taskQuery.data?.grading_job_id} revision={taskQuery.data?.workflow_revision ?? 0} locale={locale} paused={!collection && student.corrections.some(item => Boolean(pausedGradingMessage(item, locale)))} /></section> : null}


          <ResultQuestionQuery fixedOrder className="mt-3" locale={locale} taskId={taskId} filter={questionFilter}
            questions={visibleQuestions} onSelect={(id) => scrollToQuestion(id)} />
          <ReviewSearchHint />

          {visibleQuestions.length ? (
            <div className="mt-4 grid items-start gap-4 lg:grid-cols-[clamp(180px,16vw,240px)_minmax(0,1fr)]">
              <ResultQuestionSidebar
                locale={locale}
                questions={visibleQuestions}
                activeId={activeQuestion?.id ?? null}
                onSelect={requestQuestionNavigation}
                stateForQuestion={(question) => reviewQuestionState(
                  correctionByQuestionId.get(question.id),
                  requiredReviewKeys.has(reviewCellKey(student.id, question.id)),
                )}
              />
              <div className="min-w-0 space-y-5">
                {visibleQuestions.map((question, index) => {
                  const correction = correctionByQuestionId.get(question.id);
                  const draft = drafts[question.id] ?? savedReviewDraft(correction);
                  return (
                    <ReviewQuestionCard
                      key={question.id}
                      taskId={taskId}
                      active={activeQuestion?.id === question.id}
                      locale={locale}
                      readOnly={collection?.student}
                      student={collection ? { ...student, id: collection.number(student.id) } : student}
                      question={question}
                      correction={correction}
                      primaryProviderId={correction?.primary_provider_id ?? resultQuery.data?.primary_provider_id ?? undefined}
                      draft={draft}
                      previous={visibleQuestions[index - 1] ?? null}
                      next={visibleQuestions[index + 1] ?? null}
                      dirty={dirtyQuestionIds.has(question.id) || (pendingReview?.id === question.id && pendingReview.edited)}
                      saving={savingReviews}
                      submitting={pendingReview?.id === question.id}
                      scoreError={scoreErrors[question.id]}
                      saveError={saveErrors[question.id]}
                      onDraftChange={(patch) => updateDraft(question.id, patch)}
                      onSave={() => void saveResult(question)}
                      onConfirm={() => void confirmAndContinue(question)}
                      onNavigate={requestQuestionNavigation}
                    />
                  );
                })}
              </div>
            </div>
          ) : (
            <PageState title={tx(locale, "当前筛选没有题目", "No questions match this filter")} action={tx(locale, "清空题目筛选", "Clear question filter")} onAction={() => setFilter("question", "")} />
          )}

          <ReviewStageActions className="mt-6"
            note={collection?.student ? undefined : tx(locale, "可以一次确认该学生其余待复核的批改结果。", "Confirm the remaining reviews for this student at once.")}
            confirmation={!collection?.student && <ReviewConfirmButton locale={locale} all confirmed={dirtyQuestionIds.size === 0 && student.corrections.every(isCorrectionReviewConfirmed)} resolved={dirtyQuestionIds.size === 0 && student.corrections.every(correction => isCorrectionReviewConfirmed(correction) || correctionReviewResolved(correction))} busy={batchProgress !== null} disabled={savingReviews} onClick={() => void confirmStudentReviews()} />}
            back={{ href: overviewHref, label: tx(locale, "返回复核总览", "Back to Review Overview") }}
            next={collection?.next ?? { label: tx(locale, "查看结果分析", "View Results & Analysis"), pending: pendingSaves, onClick: () => {
              if (dirty) { toast.info(tx(locale, "请先保存修改后的分数和评语。", "Save your edited scores and comments first.")); return; }
              if (blockingReviewItems.length || !finalizationQuery.data?.ready_for_confirmation) {
                if (blockingReviewItems.length) setBlockedReviews(blockingReviewItems.flatMap(item => correctionReviewNotes(item.correction, locale).filter(note => note.severity === "blocking").map(note => ({ label: `${item.student.name} · ${locale === "zh-CN" ? `第 ${item.question.label} 题` : `Question ${item.question.label}`} · ${note.label}`, href: buildHref(item.student.id, item.question.id, false) }))));
                else { toast.info(lockedResultsReason); void finalizationQuery.refetch(); }
                return;
              }
              navigate(`/tasks/${taskId}/results`);
            } }}
          >
            {batchError ? <p role="alert" className="mt-3 text-sm text-destructive">{batchError}</p> : null}
          </ReviewStageActions>
        </>
      )}
    </div>
  );
}

function StudentNavigation({ className, locale, current, previous, next, onSelect }: {
  className?: string;
  locale: Locale;
  current: { id: string; primary: string; secondary: string };
  previous: StudentSummary | null;
  next: StudentSummary | null;
  onSelect: (id: string) => void;
}) {
  return (
    <section className={cn("relative grid min-h-[72px] grid-cols-2 gap-2 rounded-[10px] border bg-card p-2 xl:grid-cols-[minmax(150px,0.8fr)_minmax(360px,1.8fr)_minmax(150px,0.8fr)] xl:items-center", className)} aria-label={tx(locale, "学生导航", "Student navigation")}>
      <NavButton className="order-2 xl:order-1" disabled={!previous} onClick={() => previous && onSelect(previous.id)} icon={ArrowLeft} label={previous?.name || tx(locale, "上一位学生", "Previous student")} />
      <div className="order-1 col-span-2 flex min-h-14 min-w-0 items-center justify-center rounded-[9px] bg-primary/[0.07] px-4 py-2 text-center ring-1 ring-inset ring-primary/10 xl:order-2 xl:col-span-1" title={`${current.secondary} · ${current.primary}`}>
        <p className="flex min-w-0 flex-wrap items-baseline justify-center gap-x-2 leading-tight text-primary">
          <span className="max-w-full truncate text-[20px] font-extrabold tracking-[-0.02em]">{current.primary}</span>
          <span className="max-w-full truncate text-[15px] font-bold text-primary/75">{current.secondary}</span>
        </p>
      </div>
      <NavButton className="order-3 xl:order-3" disabled={!next} onClick={() => next && onSelect(next.id)} icon={ArrowRight} label={next?.name || tx(locale, "下一位学生", "Next student")} iconAfter />
    </section>
  );
}

export function ReviewQuestionCard({ readOnly = false, taskId, active, locale, student, question, correction, primaryProviderId, draft, previous, next, dirty, saving, submitting, scoreError, saveError, onDraftChange, onSave, onConfirm, onNavigate }: {
  readOnly?: boolean;
  taskId: string;
  active: boolean;
  locale: Locale;
  student: StudentSummary;
  question: QuestionSummary;
  correction?: Correction;
  primaryProviderId?: string;
  draft: ReviewDraft;
  previous: QuestionSummary | null;
  next: QuestionSummary | null;
  dirty: boolean;
  saving: boolean;
  submitting: boolean;
  scoreError?: string;
  saveError?: string;
  onDraftChange: (patch: Partial<ReviewDraft>) => void;
  onSave: () => void;
  onConfirm: () => void;
  onNavigate: (id: string) => void;
}) {
  const displayScore = correction ? aiCorrectionScore(correction) : null;
  const criterion = correction?.review_criterion ?? question.criterion;
  const finalScore = correction ? effectiveCorrectionScore(correction) : null;
  const validExperts = correction ? validExpertResults(correction) : [];
  const pausedMessage = correction ? pausedGradingMessage(correction, locale) : null;
  const primaryExpert = validExperts.find(expert => expert.provider_id === primaryProviderId) ?? validExperts[0];
  const pendingScore = correction && pendingScoreReview(correction);
  // A later expert may disagree with the shared execution. The synthesized
  // note starts with this evidence even if the selected expert does not.
  const disputedScore = pendingScore === "programming_teacher_tests_passed_deduction" || pendingScore === "programming_teacher_tests_failed_full_credit" || pendingScore === "programming_partial_evidence_conflict";
  const scoreSource = correction ? correctionScoreSource(correction) : null;
  const answer = student.answerByQuestion.get(question.id);
  const alreadyConfirmed = (scoreSource === "teacher_confirmed_same" || scoreSource === "teacher_changed")
    && correction?.review_status === "confirmed" && !dirty;
  return (
    <article id={questionAnchorId(question.id)} data-question-id={question.id} className="scroll-mt-[86px] overflow-hidden rounded-[10px] border bg-card">
      <header className="flex flex-col gap-3 border-b px-5 py-4 sm:flex-row sm:items-center sm:justify-between">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-[20px] font-bold text-foreground">{question.label}</h2>
            <span className="rounded-full bg-slate-100 px-2.5 py-1 text-[11px] font-semibold text-muted-foreground dark:bg-slate-800">{questionTypeLabel(question.type, locale)}</span>
          </div>
          <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1">
            <p className="text-[11px] text-muted-foreground">{readOnly ? tx(locale, "查看你的作答、得分和反馈。", "View your work, score and feedback.") : tx(locale, "题目、作答、SmarTAI 结果和教师终评在同一卡片内连续复核。", "Review the question, student response, SmarTAI result, and teacher result in one card.")}</p>
            {!alreadyConfirmed && correction ? <ReviewIssueNotes issues={correctionReviewNotes(correction, locale)} /> : null}
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2 max-sm:[&_button]:px-2 max-sm:[&_button]:text-xs! sm:shrink-0">
          {!readOnly && <ReviewConfirmButton title={question.label} locale={locale} confirmed={alreadyConfirmed} resolved={Boolean(correction && !dirty && correctionReviewResolved(correction))} blocked={Boolean(correction && correctionReviewBlocked(correction))} busy={submitting && !dirty} disabled={!correction || saving || dirty} onClick={onConfirm} />}
          <QuestionButtons locale={locale} previous={previous} next={next} onSelect={onNavigate} />
        </div>
      </header>

      <div className="p-5">
        <div className="grid gap-4 xl:grid-cols-2">
          <ContentBlock title={tx(locale, "题目", "Question")}>
            {question.stem ? <MarkdownMath className="text-[13px] leading-6 text-foreground">{question.stem}</MarkdownMath> : <EmptyText locale={locale} text="未提供题干。" en="No question stem was provided." />}
          </ContentBlock>
          <ContentBlock title={readOnly ? tx(locale, "我的作答", "My answer") : tx(locale, "学生作答", "Student Response")} meta={`${student.id} · ${question.label}`}>
            {answer?.content ? <StudentAnswerContent answer={answer} question={question} className="text-[13px] leading-6 text-foreground" /> : <EmptyText locale={locale} text="未识别到这道题的作答。" en="No response was recognized for this question." />}
          </ContentBlock>
        </div>

        <div className="mt-4 grid items-stretch gap-4 xl:grid-cols-2">
          <section className="min-w-0 rounded-[9px] border bg-background px-5 py-4" aria-labelledby={`smartai-result-${question.id}`}>
            <div className="flex items-center justify-between gap-3">
              <h3 id={`smartai-result-${question.id}`} className="text-[16px] font-bold text-foreground">{tx(locale, "SmarTAI 批改结果", "SmarTAI Grading Result")}</h3>
              <ReviewScore>
                {correction
                  ? displayScore === null
                    ? tx(locale, "无有效分数", "No valid score")
                    : disputedScore
                      ? tx(locale, `建议 ${formatScore(displayScore, correction.max_score)} / ${correction.max_score}，待复核`, `Suggested ${formatScore(displayScore, correction.max_score)} / ${correction.max_score}, pending review`)
                      : `${pausedMessage ? tx(locale, "暂定 ", "Provisional ") : ""}${formatScore(displayScore, correction.max_score)} / ${correction.max_score}`
                  : "— / —"}
              </ReviewScore>
            </div>
            {pausedMessage ? <p className="mt-3 rounded-[7px] border border-blue-200 bg-blue-50 px-3 py-2 text-xs leading-6 text-blue-900 dark:border-blue-900 dark:bg-blue-950/40 dark:text-blue-100">{pausedMessage}</p> : null}
            {correction ? (
              <>
                {primaryExpert ? <p className="mt-3 break-words text-xs font-semibold text-foreground">{primaryExpert.provider}（{expertScoreSummary(primaryExpert)}, conf={primaryExpert.confidence?.toFixed(2) ?? "--"}）<ExpertMethod locale={locale} expert={primaryExpert} /></p> : null}
                <ReviewComment>{(primaryExpert && !disputedScore ? primaryExpert.comment : correction.comment) || tx(locale, "SmarTAI 未返回文字说明。", "SmarTAI returned no written rationale.")}</ReviewComment>
                <ScoringSteps locale={locale} steps={primaryExpert && !disputedScore ? primaryExpert.steps : correction.steps} />
                {correction.programming_judge_available && correction.result_id ? <ProgrammingCaseDetails
                  key={correction.result_id} taskId={taskId} resultId={correction.result_id} locale={locale} active={active} /> : null}
                  <dl className="mt-4 grid grid-cols-2 gap-2 text-xs sm:grid-cols-3">
                    <Signal label={tx(locale, "置信度", "Confidence")} value={formatConfidence(correction.confidence)} />
                    <Signal label={tx(locale, "专家数", "Models")} value={correction.expert_results?.length ? `${validExpertResults(correction).length} / ${correction.expert_results.length}${hasPartialExperts(correction) ? tx(locale, " · 部分专家完成", " · Some experts completed") : ""}` : hasPartialExperts(correction) ? tx(locale, "部分专家完成", "Some experts completed") : displayScore !== null ? "1" : "0"} />
                    <Signal label={tx(locale, "合成方式", "Synthesis")} value={formatSynthesis(correction.synthesis_method, locale)} />
                  </dl>
                {new Set(correction.expert_results?.map(expert => expert.provider_id || expert.provider.split("#sample", 1)[0])).size > 1 ? (
                  <dl className="mt-3 grid grid-cols-[repeat(auto-fit,minmax(min(100%,160px),1fr))] gap-2 text-xs">
                    {correction.expert_results.map((expert, index) => (
                      <div key={`${expert.provider}-${index}`} className="min-w-0 rounded-[7px] bg-muted/60 px-3 py-2">
                        <dt className="break-words text-muted-foreground">{expert.provider}<ExpertMethod locale={locale} expert={expert} /></dt>
                        <dd className="mt-1 font-semibold text-foreground">
                          {expert.error_kind ? `--/${expert.max_score}` : <>{formatScore(expert.score, expert.max_score, expert.steps?.some(step => step.part_id) ? 2 : 1)}/{expert.max_score}{expert.steps?.length ? <span className="mt-1 block break-words text-muted-foreground">{expertStepScores(expert)}</span> : null}</>}
                        </dd>
                      </div>
                    ))}
                  </dl>
                ) : null}
                {correction.expert_results?.some(expert => expert.knowledge_citations?.some(citationNeedsReview)) ? (
                  <p className="mt-3 text-xs text-amber-700 dark:text-amber-300">
                    {tx(locale, "检索到的资料有待核对内容。请展开专家结果，点击文件名查看原件。", "Some retrieved material needs checking. Expand the expert details and select a file to check the original.")}
                  </p>
                ) : correction.expert_results?.some(expert => expert.knowledge_citations?.length) ? (
                  <p className="mt-3 text-xs text-muted-foreground">
                    {tx(locale, "本题检索到了资料。请展开专家结果，核对原文是否支持评分。", "References found. Expand the expert details to check whether the sources support the grade.")}
                  </p>
                ) : null}
                {correction.expert_results?.length ? (
                  <details open={Boolean(pausedMessage)} className="mt-3 text-xs text-muted-foreground">
                    <summary className="cursor-pointer font-semibold text-foreground">{tx(locale, "查看各专家批改结果", "View Expert Grading Details")}</summary>
                    <ExpertResults key={correction.expert_results.map(expert => `${expert.provider_id}:${expert.provider}`).join("|")} locale={locale} experts={correction.expert_results}
                      resultPath={readOnly && correction.result_id ? reviewResultPath(taskId, correction.result_id, "student") : undefined} />
                  </details>
                ) : null}
              </>
            ) : <EmptyText locale={locale} text="这道题没有可复核的批改结果。" en="No grading result is available for this question." />}
          </section>

          <section className={readOnly ? "min-w-0 rounded-[9px] border bg-background px-5 py-4" : "flex min-h-[300px] flex-col rounded-[9px] border bg-background px-5 py-4"} aria-labelledby={`teacher-result-${question.id}`}>
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div className="flex flex-wrap items-center gap-2">
                <h3 id={`teacher-result-${question.id}`} className="text-[16px] font-bold text-foreground">{tx(locale, "教师终评", "Teacher assessment")}</h3>
                {readOnly && correction?.review_status === "pending" && <span className="text-xs text-muted-foreground">{tx(locale, "待教师复核", "Awaiting teacher review")}</span>}
                {scoreSource === "hard_failure" ? <span className="text-xs text-red-700">{tx(locale, "缺少有效分数 · 需处理", "Missing valid score · action required")}</span> : null}
              </div>
              {readOnly ? <ReviewScore>
                {correction && finalScore !== null ? `${formatScore(finalScore, correction.max_score)} / ${correction.max_score}` : "—"}
              </ReviewScore> : <label className="flex shrink-0 items-center gap-2 text-[11px] font-medium text-muted-foreground">
                <span>{tx(locale, "最终得分", "Final score")}</span>
                <span className="flex h-9 items-center rounded-[8px] border bg-card focus-within:border-primary focus-within:ring-2 focus-within:ring-primary/15">
                  <input
                    value={draft.score}
                    onChange={(event) => onDraftChange({ score: event.target.value })}
                    inputMode="decimal"
                    aria-invalid={Boolean(scoreError)}
                    disabled={!correction || saving}
                    className="w-[58px] bg-transparent px-2 text-right text-sm font-semibold text-foreground outline-none disabled:opacity-50"
                    aria-label={tx(locale, `${question.label} 最终得分`, `${question.label} final score`)}
                  />
                  <span className="border-l px-2 text-xs font-semibold text-foreground">/ {correction ? correction.max_score : "—"}</span>
                </span>
              </label>}
            </div>
            {readOnly ? <ReviewComment>{correction?.teacher_comment?.trim() || tx(locale, "暂无补充评语", "No additional comment")}</ReviewComment> : <>
              {scoreError ? <p className="mt-1 text-right text-xs font-medium text-red-500">{scoreError}</p> : null}
              {!draft.score.trim() && correction && reviewConfirmationScore(correction, "") !== null ? <p className="mt-1 text-right text-xs text-muted-foreground">{tx(locale, `留空将采用 AI 分数 ${formatScore(reviewConfirmationScore(correction, "")!, correction.max_score)} 分；如需给零分，请输入 0。`, `Leaving this blank uses the AI score of ${formatScore(reviewConfirmationScore(correction, "")!, correction.max_score)}. Enter 0 to award zero points.`)}</p> : null}
              <label className="mt-4 grid gap-1.5 text-xs font-medium text-muted-foreground">
                {tx(locale, "补充评语（可选）", "Additional comment (optional)")}
                <textarea
                  value={draft.comment}
                  onChange={(event) => onDraftChange({ comment: event.target.value })}
                  rows={5}
                  maxLength={4000}
                  disabled={!correction || saving}
                  placeholder={tx(locale, "记录改分依据，或补充给学生的反馈。", "Explain an override or add feedback for the student.")}
                  className="min-h-[126px] resize-y rounded-[8px] border bg-card px-3 py-2.5 text-sm leading-6 text-foreground outline-none focus:border-primary focus:ring-2 focus:ring-primary/15 disabled:opacity-50"
                />
              </label>
              {dirty && <div className="mt-3 flex justify-end">
                <ReviewSaveButton locale={locale} dirty={dirty} pending={submitting} disabled={!correction || saving} onClick={onSave} />
              </div>}
              {saveError ? <p className="mt-3 rounded-[8px] border border-red-200 bg-red-50 px-3 py-2 text-xs font-medium text-red-700" role="alert">{saveError}</p> : null}
            </>}
          </section>
        </div>

        <section className="mt-4 rounded-[9px] bg-muted/45 px-4 py-3" aria-label={tx(locale, "评分标准", "Rubric")}>
          <h3 className="text-[12px] font-bold text-foreground">{tx(locale, "评分标准", "Rubric")}</h3>
          {criterion ? <MarkdownMath className="mt-1 text-[12px] leading-5 text-muted-foreground">{criterion}</MarkdownMath> : <EmptyText locale={locale} text="未提供评分标准。" en="No rubric was provided." />}
        </section>
      </div>
    </article>
  );
}

function ReviewScore({ children }: { children: ReactNode }) {
  return <span className="shrink-0 rounded-full bg-blue-50 px-3 py-1 text-xs font-semibold text-primary dark:bg-blue-950/50">{children}</span>;
}

function ReviewComment({ children }: { children: string }) {
  return <MarkdownMath className="mt-3 text-[13px] leading-6 text-foreground">{children}</MarkdownMath>;
}

function expertStepScores(expert: ExpertResult) {
  const groups = new Map<string, string[]>();
  for (const step of expert.steps) {
    const key = step.part_id ?? `row:${step.step_no}`;
    const scores = groups.get(key) ?? [];
    scores.push(expert.programming_evidence && !step.programming_test_suite && step.awards?.length
      ? `[${step.awards.map(award => formatEvidenceAmount(award.points)).join(",")}]`
      : formatScore(step.score, undefined, step.part_id ? 2 : 1));
    groups.set(key, scores);
  }
  if (groups.size === 1) return `[${Array.from(groups.values())[0].join(",")}]`;
  const parts = Array.from(groups.values(), scores => scores.length === 1 ? scores[0] : `[${scores.join(",")}]`);
  return `[${parts.join(",")}]`;
}

function expertScoreSummary(expert: ExpertResult) {
  return `${formatScore(expert.score, expert.max_score, expert.steps?.some(step => step.part_id) ? 2 : 1)}/${expert.max_score}${expert.steps?.length ? `, ${expertStepScores(expert)}` : ""}`;
}

function ExpertScore({ locale, expert }: { locale: Locale; expert: ExpertResult }) {
  if (expert.error_kind === "operation_cancelled") return <>{tx(locale, "手动停止，尚未完成批改", "Manually stopped before completion")}</>;
  if (expert.error_kind && expert.programming_evidence?.contract === "smartai.programming_evidence") {
    return <>{tx(locale, "无有效分数，不参与合成", "No valid score; excluded from synthesis")}</>;
  }
  if (expert.error_kind) return <>{expert.error_kind === "quota_exhausted" ? tx(locale, "额度不足", "Quota exhausted") : expert.error_kind === "transient_llm" ? tx(locale, "网络或超时错误", "Network error or timeout") : tx(locale, "模型出错", "Model error")} · {tx(locale, "无有效分数，不参与合成", "No valid score; excluded from synthesis")}</>;
  return <>{expertScoreSummary(expert)}, conf={expert.confidence?.toFixed(2) ?? "--"}<ExpertMethod locale={locale} expert={expert} /></>;
}

function ExpertMethod({ locale, expert }: { locale: Locale; expert: ExpertResult }) {
  if (expert.error_kind || !expert.steps.some(step => step.is_alternative)) return null;
  return <span className="ml-2 text-xs font-normal text-muted-foreground">{expert.steps.every(step => step.is_alternative)
    ? tx(locale, "另解批改", "Alternative solution") : tx(locale, "含另解批改", "Includes alternative solution")}</span>;
}

function ExpertResults({ locale, experts, resultPath }: { locale: Locale; experts: ExpertResult[]; resultPath?: string }) {
  const id = useId();
  const [active, setActive] = useState(0);
  const expert = experts[active];
  return <div className="mt-2">
    <div role="tablist" aria-label={tx(locale, "查看各专家批改结果", "View Expert Grading Details")} className="flex flex-wrap gap-2 border-b pb-2">
      {experts.map((item, index) => <button key={`${item.provider}-${index}`} id={`${id}-${index}`} type="button" role="tab" aria-selected={active === index} aria-controls={`${id}-panel`} tabIndex={active === index ? 0 : -1}
        onClick={() => setActive(index)} onKeyDown={event => {
          const next = event.key === "ArrowRight" ? (index + 1) % experts.length : event.key === "ArrowLeft" ? (index + experts.length - 1) % experts.length : event.key === "Home" ? 0 : event.key === "End" ? experts.length - 1 : null;
          if (next === null) return;
          event.preventDefault();
          setActive(next);
          document.getElementById(`${id}-${next}`)?.focus({ preventScroll: true });
        }} className={cn("min-h-9 min-w-0 max-w-full rounded-md px-3 py-1 text-left text-xs font-semibold break-words outline-none focus-visible:ring-2 focus-visible:ring-ring", active === index ? "bg-blue-50 text-primary dark:bg-blue-950/50" : "text-muted-foreground hover:bg-muted")}>
        {item.provider}
      </button>)}
    </div>
    <div id={`${id}-panel`} role="tabpanel" aria-labelledby={`${id}-${active}`} tabIndex={0} className="mt-2 rounded-md bg-muted/60 px-3 py-2 outline-none focus-visible:ring-2 focus-visible:ring-ring">
      <p className="break-words font-semibold text-foreground">{expert.provider} · <ExpertScore locale={locale} expert={expert} /></p>
      {expert.comment ? <MarkdownMath className="mt-1 text-[11px] leading-5">{expert.comment}</MarkdownMath> : null}
      {!expert.error_kind ? <ScoringSteps locale={locale} steps={expert.steps} /> : null}
      {expert.knowledge_citations?.length ? <div className="mt-2 border-t pt-2">
        <p>{tx(locale, "检索参考（不等于结论已核实）", "Retrieved references (not verified support)")}</p>
        {expert.knowledge_citations.map(citation => <KnowledgeCitationPreview key={citation.citation_id} citation={citation} resultPath={resultPath} />)}
      </div> : null}
    </div>
  </div>;
}

function ScoringSteps({ locale, steps }: { locale: Locale; steps?: StepScore[] }) {
  const rows = scoringRows(steps);
  return <>
    {rows.length ? <div className="mt-4 border-t pt-3">
    <p className="text-[11px] font-semibold text-muted-foreground">{rows.every(row => row.deduction) ? tx(locale, "扣分点", "Deductions") : tx(locale, "评分步骤", "Scoring steps")}</p>
    <ol className="mt-2 space-y-2">{rows.map((step, index) => (
      <li key={`${step.step_no}-${index}`} className="grid grid-cols-[24px_minmax(0,1fr)_auto] gap-2 rounded-[7px] bg-muted/55 px-3 py-2 text-[11px] leading-5">
        <span className="font-semibold text-muted-foreground">{index + 1}</span>
        <MarkdownMath className="min-w-0 text-foreground">{step.programming_test_summary?.[locale === "zh-CN" ? "zh" : "en"] ?? step.desc}</MarkdownMath>
        <span className={cn("font-semibold", step.is_correct ? "text-emerald-600" : "text-amber-600")}>{formatScoringRow(step)} {tx(locale, "分", "pts")}</span>
      </li>
    ))}</ol>
    </div> : null}
    <ScoreRoundingNotes steps={steps} zh={locale === "zh-CN"} />
  </>;
}

function ContentBlock({ title, meta, children }: { title: string; meta?: string; children: ReactNode }) {
  return (
    <section className="min-h-[112px] rounded-[9px] bg-muted/45 px-4 py-3">
      <div className="flex items-center justify-between gap-3">
        <h3 className="text-[12px] font-bold text-foreground">{title}</h3>
        {meta ? <span className="truncate text-[10px] text-muted-foreground">{meta}</span> : null}
      </div>
      <div className="mt-2">{children}</div>
    </section>
  );
}

function NavButton({ className, disabled, onClick, icon: Icon, label, iconAfter = false }: { className?: string; disabled: boolean; onClick: () => void; icon: typeof ArrowLeft; label: string; iconAfter?: boolean }) {
  return (
    <button type="button" disabled={disabled} onClick={onClick} className={cn("inline-flex h-10 min-w-0 items-center justify-center gap-1.5 rounded-[7px] px-3 text-[12px] font-medium text-muted-foreground hover:bg-muted hover:text-foreground disabled:cursor-not-allowed disabled:opacity-35", className)}>
      {!iconAfter ? <Icon aria-hidden="true" className="h-4 w-4 shrink-0" /> : null}
      <span className="truncate">{label}</span>
      {iconAfter ? <Icon aria-hidden="true" className="h-4 w-4 shrink-0" /> : null}
    </button>
  );
}

function QuestionButtons({ locale, previous, next, onSelect }: { locale: Locale; previous: QuestionSummary | null; next: QuestionSummary | null; onSelect: (id: string) => void }) {
  return (
    <div className="flex shrink-0 gap-2">
      <button type="button" disabled={!previous} onClick={() => previous && onSelect(previous.id)} className="inline-flex h-9 items-center justify-center gap-1.5 rounded-[7px] border bg-card px-3 text-xs font-semibold text-foreground hover:bg-muted disabled:opacity-35"><ArrowUp aria-hidden="true" className="h-3.5 w-3.5" />{tx(locale, "上一题", "Previous")}</button>
      <button type="button" disabled={!next} onClick={() => next && onSelect(next.id)} className="inline-flex h-9 items-center justify-center gap-1.5 rounded-[7px] border bg-card px-3 text-xs font-semibold text-foreground hover:bg-muted disabled:opacity-35">{tx(locale, "下一题", "Next")}<ArrowDown aria-hidden="true" className="h-3.5 w-3.5" /></button>
    </div>
  );
}

function Signal({ label, value }: { label: string; value: string }) {
  return <div className="rounded-[7px] bg-muted/60 px-3 py-2"><dt className="text-muted-foreground">{label}</dt><dd className="mt-1 truncate font-semibold text-foreground" title={value}>{value}</dd></div>;
}

function EmptyText({ locale, text, en }: { locale: Locale; text: string; en: string }) {
  return <p className="text-[12px] leading-5 text-muted-foreground">{tx(locale, text, en)}</p>;
}

function PageState({ title, busy = false, action, href, onAction }: { title: string; busy?: boolean; action?: string; href?: string; onAction?: () => void }) {
  const button = action && href ? <Link to={href} className="mt-4 inline-flex h-9 items-center rounded-[8px] bg-primary px-4 text-xs font-semibold text-primary-foreground">{action}</Link> : action && onAction ? <button type="button" onClick={onAction} className="mt-4 inline-flex h-9 items-center rounded-[8px] bg-primary px-4 text-xs font-semibold text-primary-foreground">{action}</button> : null;
  return <section className="mt-5 flex min-h-[260px] flex-col items-center justify-center rounded-[10px] border bg-card px-6 text-center" aria-busy={busy || undefined}>{busy ? <LoaderCircle aria-hidden="true" className="h-7 w-7 animate-spin text-primary" /> : <AlertTriangle aria-hidden="true" className="h-7 w-7 text-muted-foreground" />}<p className="mt-3 text-sm font-semibold text-foreground">{title}</p>{button}</section>;
}

function reviewQuestionState(correction: Correction | undefined, required: boolean): ResultQuestionState {
  if (!correction) return "danger";
  if (correctionReviewNextBlocked(correction)) return "danger";
  const source = correctionScoreSource(correction);
  if (source === "teacher_confirmed_same" || source === "teacher_changed") return "confirmed";
  if (required) return "warning";
  return "ready";
}

function formatSynthesis(value: string | null | undefined, locale: Locale) {
  if (value === "paused") return tx(locale, "已暂停尚未批改", "Paused, ungraded");
  const labels: Record<string, [string, string]> = { single: ["单专家", "Single"], median: ["中位数", "Median"], multi_sample: ["多次采样", "Multi-sample"], weighted_average: ["加权平均", "Weighted"], judge_agent: ["裁判模型", "Judge"], degraded_to_single: ["部分专家完成", "Some experts completed"], all_failed: ["全部失败", "Failed"], quota_exhausted: ["额度耗尽", "Quota"] };
  const pair = value ? labels[value] : null;
  return pair ? (locale === "en-US" ? pair[1] : pair[0]) : (value || "—");
}

function omitKey<T>(record: Record<string, T>, key: string): Record<string, T> {
  if (!(key in record)) return record;
  const next = { ...record };
  delete next[key];
  return next;
}

function isInteractiveTarget(target: EventTarget | null) {
  return target instanceof HTMLElement && Boolean(target.closest("input, textarea, select, button, a, summary, [contenteditable='true'], [role='dialog']"));
}

function questionAnchorId(questionId: string) {
  return `review-question-${questionId}`;
}

function tx(locale: Locale, zh: string, en: string) {
  return locale === "en-US" ? en : zh;
}
