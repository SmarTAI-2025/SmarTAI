import { ReviewSearchHint } from "@/components/tasks/ReviewSearchHint";
import { useReviewTask, usePersistAnswer } from "@/hooks/useReviewTask";
import { compareStudentIds } from "@/lib/sortValues";
import { flushSync } from "react-dom";
import { ReviewIssueNotes } from "@/components/tasks/ReviewQueue";
import { answerReviewNotes } from "@/lib/submissionReview";
import { duplicateIdentityLabel, questionTypeLabel } from "@/lib/reviewLabels";
import { focusReviewLocation, ReviewSaveButton, ReviewConfirmButton, ReviewBlockDialog, ReviewStageActions } from "@/components/tasks/ReviewConfirmation";
import { answerNeedsConfirmation, answerReviewAttention, answerReviewResolved } from "@/lib/submissionReview";
import { submissionReviewBlockers, submissionConfirmationBlockers, answerReviewBlocked, studentIdentityIssue, duplicateIdentityReview, studentIdentityReviewBlocked, type ReviewBlocker } from "@/lib/reviewConfirmation";
import { DraftField, type DraftFieldHandle } from "@/components/ui/DraftField";
import { useDraftProtection } from "@/hooks/useDraftProtection";
import { useDraftLeave } from "@/hooks/useDraftLeave";
import {
  AlertCircle,
  ArrowDown,
  ArrowLeft,
  ArrowRight,
  ArrowUp,
  Check,
  CheckCircle2,
  ChevronRight,
  FileText,
  LoaderCircle,
  Pencil,
  RotateCcw,
  X,
} from "lucide-react";
import {
  useEffect,
  useMemo,
  useRef,
  useState,
  type FocusEvent,
  type ReactNode,
} from "react";
import { Link, Navigate, useLocation, useNavigationType, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { toast } from "sonner";
import { getAPIErrorCode, normalizeAPIError } from "@/api/client";
import { useUpdateStudentIdentity } from "@/api/hooks/tasks";
import { TaskQueryBar } from "@/components/tasks/AskQueryBar";
import { useTaskFilterIntent, type TaskFilterController } from "@/hooks/useTaskFilterIntent";
import { resolveSubmissionQuery, selectStudentAnswerQuestions } from "@/lib/taskPreparationFilter";
import { NewTaskStepper } from "@/components/new-task/NewTaskStepper";
import { OriginalFilePreviewPanel, OriginalFileSelector } from "@/components/tasks/OriginalFilePreviewPanel";
import { OriginalFilePreviewTrigger } from "@/components/tasks/OriginalFilePreviewTrigger";
import { SourceComparisonWorkspace } from "@/components/tasks/SourceComparisonWorkspace";
import { problemLabel } from "@/components/tasks/resultsModel";
import { Button } from "@/components/ui/Button";
import { StudentAnswerContent } from "@/components/tasks/StudentAnswerContent";
import { MarkdownMath } from "@/components/ui/MarkdownMath";
import { useSourcePreview } from "@/hooks/useSourcePreview";
import { useI18n } from "@/i18n/I18nProvider";
import type { Locale, MessageKey } from "@/i18n/messages";
import { cn } from "@/lib/cn";
import { questionSearchAliases } from "@/lib/questionSearch";
import { isWorkflowRevisionConflictCode } from "@/lib/taskActionGuards";
import { confirmSubmissionBatch } from "@/lib/submissionReviewBatch";
import {
  answerMap,
  buildSubmissionQuestions,
  buildStudentAnswerQuestions,
  getAnswerState,
  answerReviewQueueReason,
  submissionSourceHasNoMatchedResponses,
  type SubmissionAnswerState,
  type SubmissionQuestion,
} from "@/lib/submissionReview";
import { isTaskAwaitingGrading, getTaskDestination, hasTaskReachedStep } from "@/lib/taskFlow";
import type { StudentAnswerInfo, StudentSubmission } from "@/types";

type PickerItem = {
  id: string;
  primary: string;
  secondary: string;
  searchable: string;
  exactValues: string[];
  attention?: boolean;
};

type PickerMatch = {
  item: PickerItem;
  kind: "all" | "exact" | "related";
};

type AnswerDraft = {
  content: string;
};

const STATUS_KEYS: Record<SubmissionAnswerState, MessageKey> = {
  recognized: "studentSubmissionStatusRecognized",
  reviewed: "studentSubmissionStatusReviewed",
  flagged: "studentSubmissionStatusFlagged",
  empty: "studentSubmissionStatusEmpty",
  missing: "studentSubmissionStatusMissing",
};

/** Merged S04/S05: one selected student with all questions in one continuous review. */
export function StudentAnswerReviewPage() { const { taskId, studentId } = useParams(); return <StudentAnswerReviewForm key={`${taskId}:${studentId}`} />; }
function StudentAnswerReviewForm() {
  const [blocked, setBlocked] = useState<ReviewBlocker[]>([]);
  const { collection, taskId, taskQuery, studentId } = useReviewTask();
  const [searchParams, setSearchParams] = useSearchParams();
  const location = useLocation();
  const preserveScroll = useNavigationType() === "REPLACE" && location.state?.preserveScroll === true;
  const navigate = useNavigate();
  const { locale, t } = useI18n();
  const readOnly = collection ? !collection.student || !collection.row?.can_edit : Boolean(taskQuery.data && !isTaskAwaitingGrading(taskQuery.data.status));
  const persistAnswer = usePersistAnswer();
  const identityMutation = useUpdateStudentIdentity();
  const [drafts, setDrafts] = useState<Record<string, AnswerDraft>>({});
  const [editingQuestionIds, setEditingQuestionIds] = useState<Set<string>>(new Set());
  const [pendingAnswer, setPendingAnswer] = useState<{ id: string; action: "save" | "reassign" | "confirm" } | null>(null);
  const savingQuestionId = pendingAnswer?.id ?? null;
  const [saveErrors, setSaveErrors] = useState<Record<string, string>>({});
  const [assignmentDirtyIds, setAssignmentDirtyIds] = useState<Set<string>>(new Set());
  const requestedQuestionId = searchParams.get("question") ?? "";
  const [activeQuestionId, setActiveQuestionId] = useState(requestedQuestionId);
  const identityHydrated = useRef(false);
  const [identityOpen, setIdentityOpen] = useState(false);
  const [identityId, setIdentityId] = useState("");
  const [identityName, setIdentityName] = useState("");
  const [identityError, setIdentityError] = useState<string | null>(null);
  const [identityAction, setIdentityAction] = useState<"save" | "confirm" | null>(null);
  const [identitySavingStudent, setIdentitySavingStudent] = useState<StudentSubmission | null>(null);
  const [batchProgress, setBatchProgress] = useState<number | null>(null);
  const [batchTotal, setBatchTotal] = useState(0);
  const [batchMessage, setBatchMessage] = useState<string | null>(null);
  const mutationLock = useRef(false);
  const identityRequested = !collection && searchParams.get("identity") === "edit";
  const questionFilterParam = searchParams.get("questionFilter") ?? "";
  const initializedStudentRef = useRef<string | null>(null);
  const positionedRouteRef = useRef<string | null>(null);

  const students = useMemo(
    () => Object.values(taskQuery.data?.student_data ?? {}).sort((a, b) => compareStudentIds(a.stu_id, b.stu_id)),
    [taskQuery.data?.student_data],
  );
  const questionOptions = useMemo(
    () => buildSubmissionQuestions(Object.values(taskQuery.data?.problem_data ?? {}), []),
    [taskQuery.data?.problem_data],
  );
  const student = useMemo(
    // The mutation rekeys the cache before draft cleanup and URL replacement finish.
    // Keep this editor's original identity alive until that handoff completes.
    () => identitySavingStudent ?? students.find((candidate) => candidate.stu_id === studentId),
    [identitySavingStudent, studentId, students],
  );
  const questions = useMemo(() => buildStudentAnswerQuestions(questionOptions, student), [questionOptions, student]);
  const answers = useMemo(() => student ? answerMap(student) : new Map(), [student]);
  const warnAboutSource = student && submissionSourceHasNoMatchedResponses(student,
    taskQuery.data?.submission_sources?.find(source => source.source_id === student.source_id));
  const smartFilter = useTaskFilterIntent({
    taskId, surface: "student_answer_review", queryParam: "questionFilter", contextKey: studentId,
    resolveLocal: (value) => resolveSubmissionQuery(students, questions, value, student),
  });
  const filteredQuestions = useMemo(
    () => selectStudentAnswerQuestions(questions, student, smartFilter.intent),
    [questions, smartFilter.intent, student],
  );
  const questionMatches: PickerMatch[] = useMemo(() => filteredQuestions.map((question) => ({
    item: questionPickerItem(question), kind: "related" as const,
  })), [filteredQuestions]);
  const studentNeighbors = neighbors(students, studentId, (value) => value.stu_id);
  const activeIndex = Math.max(0, filteredQuestions.findIndex((question) => question.id === activeQuestionId));
  const activeQuestion = filteredQuestions[activeIndex] ?? filteredQuestions[0] ?? null;
  const questionNeighbors = {
    previous: activeIndex > 0 ? filteredQuestions[activeIndex - 1] : null,
    next: activeIndex >= 0 && activeIndex < filteredQuestions.length - 1 ? filteredQuestions[activeIndex + 1] : null,
  };
  const [selectedSource, setSelectedSource] = useState<{ student: string; source: string } | null>(null);
  const sourceChoices = student?.source_choices ?? [];
  const sourceCount = sourceChoices.length || (student?.source_filename ? 1 : student?.source_id ? 1 : 0);
  const sourceScope = `${taskId}:${studentId}`;
  const selectedSourceChoice = sourceChoices.find((choice) => selectedSource?.student === sourceScope
    && selectedSource.source === choice.source_id) ?? sourceChoices[0];
  const sourcePreview = useSourcePreview({
    taskId,
    workflowRevision: taskQuery.data?.workflow_revision,
    sourceKind: "submission",
    hasFileChoices: sourceChoices.length > 1,
    sourceId: selectedSourceChoice?.source_id ?? student?.source_id,
    displayName: selectedSourceChoice?.filename ?? student?.source_filename,
    refreshTask: taskQuery.refetch,
  });


  useEffect(() => {
    if (!student || identitySavingStudent) return;
    if (identityHydrated.current && (identityDraft.dirty || identityDraft.savedAt || identityDraft.conflict)) return;
    identityHydrated.current = true;
    setIdentityOpen(identityRequested && !readOnly);
    setIdentityId(student?.stu_id ?? "");
    setIdentityName(student?.stu_name ?? "");
    setIdentityError(null);
    setEditingQuestionIds(new Set());
    setBatchMessage(null);
  }, [student?.stu_id, student?.stu_name, identityRequested, readOnly]);

  useEffect(() => {
    if (!student) return;
    if (initializedStudentRef.current === student.stu_id) {
      setDrafts((current) => {
        let changed = false;
        const next = { ...current };
        questions.forEach((question) => {
          if (next[question.id]) return;
          const answer = answers.get(question.id);
          next[question.id] = { content: answer?.content ?? "" };
          changed = true;
        });
        return changed ? next : current;
      });
      return;
    }
    initializedStudentRef.current = student.stu_id;
    setDrafts(Object.fromEntries(questions.map((question) => {
      const answer = answers.get(question.id);
      return [question.id, { content: answer?.content ?? "" }];
    })));
    setSaveErrors({});
  }, [answers, questions, student]);

  const dirtyQuestionIds = useMemo(() => new Set(questions.flatMap((question) => {
    const answer = answers.get(question.id);
    const draft = drafts[question.id];
    if (!draft) return [];
    return draft.content !== (answer?.content ?? "")
      ? [question.id]
      : [];
  })), [answers, drafts, questions]);
  const identityDirty = identityOpen && (identityId !== (student?.stu_id ?? "") || identityName !== (student?.stu_name ?? ""));
  const isDirty = dirtyQuestionIds.size > 0 || assignmentDirtyIds.size > 0 || identityDirty;
  const pendingAnswers = questions.filter((question) => answerNeedsConfirmation(answers.get(question.id)));
  const confirmableAnswers = pendingAnswers.filter(question => !answerReviewBlocked(answers.get(question.id)));
  const hasBlockedAnswers = student?.stu_ans.some(answerReviewBlocked);
  const identityBlocked = Boolean(student && studentIdentityReviewBlocked(student, taskQuery.data?.submission_sources));
  const duplicateIdentity = Boolean(student && duplicateIdentityReview(student, taskQuery.data?.submission_sources));
  const pendingIdentity = student?.identity_status === "needs_review" || identityBlocked;
  const mutationBusy = savingQuestionId !== null || identityAction !== null || identityMutation.isPending || batchProgress !== null;
  const answerDrafts = useRef(new Map<string, DraftFieldHandle>());
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const identityDraft = useDraftProtection({ scope: `identity:${taskId}:${encodeURIComponent(studentId ?? "")}`, value: { identityId, identityName }, baseline: { identityId: student?.stu_id ?? "", identityName: student?.stu_name ?? "" }, version: JSON.stringify([student?.stu_id, student?.stu_name]), enabled: Boolean(!collection && student && !readOnly), busy: mutationBusy, onRestore: (restored) => { setIdentityId(restored.identityId); setIdentityName(restored.identityName); setIdentityOpen(true); } });
  const leave = useDraftLeave();


  useEffect(() => {
    const requested = filteredQuestions.find(question => question.id === requestedQuestionId || question.qId === requestedQuestionId);
    if (preserveScroll || !requested || !requestedQuestionId) return;
    // Repeat issue navigation must reposition even when its URL is unchanged.
    const routeKey = `${location.key}:${studentId ?? ""}:${requestedQuestionId}:${questionFilterParam}`;
    if (positionedRouteRef.current === routeKey) return;
    let secondFrame = 0;
    const firstFrame = window.requestAnimationFrame(() => {
      secondFrame = window.requestAnimationFrame(() => {
        positionedRouteRef.current = routeKey;
        setActiveQuestionId(requested.id);
        const anchor = [`answer-save-${requested.id}`, `answer-reassign-${requested.id}`]
          .find(id => location.hash === `#${encodeURIComponent(id)}`);
        if (!anchor || !focusReviewLocation(anchor)) scrollQuestionIntoView(requested.id, "auto");
      });
    });
    return () => {
      window.cancelAnimationFrame(firstFrame);
      if (secondFrame) window.cancelAnimationFrame(secondFrame);
    };
  }, [filteredQuestions, location.key, location.hash, preserveScroll, questionFilterParam, requestedQuestionId, studentId]);

  useEffect(() => {
    if (!filteredQuestions.length) return;
    let frame = 0;
    const updateActiveQuestion = () => {
      frame = 0;
      let active = filteredQuestions[0]?.id ?? "";
      const scrollRoot = document.scrollingElement ?? document.documentElement;
      const reachedDocumentEnd = scrollRoot.scrollHeight > window.innerHeight + 1
        && window.scrollY + window.innerHeight >= scrollRoot.scrollHeight - 2;
      if (reachedDocumentEnd) {
        active = filteredQuestions[filteredQuestions.length - 1]?.id ?? active;
      } else {
        for (const question of filteredQuestions) {
          const element = document.getElementById(questionAnchorId(question.id));
          if (!element || element.getBoundingClientRect().top > 112) break;
          active = question.id;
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
  }, [filteredQuestions]);

  useEffect(() => {
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
      if (isKeyboardNavigationBlocked(event.target)) return;
      if (event.key === "ArrowLeft" && studentNeighbors.previous) {
        event.preventDefault();
        goToStudent(studentNeighbors.previous);
      } else if (event.key === "ArrowRight" && studentNeighbors.next) {
        event.preventDefault();
        goToStudent(studentNeighbors.next);
      } else if (event.key === "ArrowUp" && questionNeighbors.previous) {
        event.preventDefault();
        scrollToQuestion(questionNeighbors.previous.id);
      } else if (event.key === "ArrowDown" && questionNeighbors.next) {
        event.preventDefault();
        scrollToQuestion(questionNeighbors.next.id);
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
    // Navigation callbacks intentionally use the latest route and dirty state.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isDirty, questionNeighbors.next?.id, questionNeighbors.previous?.id, studentNeighbors.next?.stu_id, studentNeighbors.previous?.stu_id]);


  if (!collection && taskQuery.isSuccess && taskId && !hasTaskReachedStep(taskQuery.data, 4)) {
    return <Navigate replace to={getTaskDestination(taskQuery.data)} />;
  }

  function setFilterParam(key: "questionFilter", value: string) {
    setSearchParams((previous) => {
      const next = new URLSearchParams(previous);
      next.delete("studentFilter");
      if (value.trim()) next.set(key, value);
      else next.delete(key);
      return next;
    }, { replace: true, state: { preserveScroll: true } });
  }

  function confirmLeave() { return true; }

  function goToStudent(target: StudentSubmission | null) {
    if (!target || !taskId || !confirmLeave()) return;
    if (collection) return navigate(collection.detail(target.stu_id));
    const nextSearch = new URLSearchParams(searchParams);
    nextSearch.delete("studentFilter");
    nextSearch.delete("question");
    nextSearch.delete("from");
    navigate({
      pathname: studentPath(taskId, target.stu_id),
      search: nextSearch.toString(),
    });
  }

  function scrollToQuestion(targetId: string, behavior: ScrollBehavior = "smooth") {
    setActiveQuestionId(targetId);
    scrollQuestionIntoView(targetId, behavior);
  }

  function updateDraft(qId: string, patch: Partial<AnswerDraft>) {
    setDrafts((current) => ({
      ...current,
      [qId]: { ...(current[qId] ?? { content: "" }), ...patch },
    }));
    setSaveErrors((current) => {
      if (!current[qId]) return current;
      const next = { ...current };
      delete next[qId];
      return next;
    });
  }

  async function saveAnswer(question: SubmissionQuestion) {
    if (!taskId || !student || !taskQuery.data || readOnly || mutationLock.current) return;
    if (assignmentDirtyIds.has(question.id)) { setBatchMessage(tx(locale, "请先保存题号。", "Save the question number first.")); return; }
    const draft = drafts[question.id];
    if (!draft) return;
    const answer = answers.get(question.id);
    if (!dirtyQuestionIds.has(question.id)) return;
    if (savingQuestionId || answerDrafts.current.get(question.id)?.conflict) return;
    mutationLock.current = true;
    setPendingAnswer({ id: question.id, action: "save" });
    setSaveErrors((current) => {
      const next = { ...current };
      delete next[question.id];
      return next;
    });
    try {
      const result = await persistAnswer({
        taskId,
        studentId: student.stu_id,
        qId: question.qId ?? question.id, answerId: answers.get(question.id)?.answer_id,
        expectedWorkflowRevision: taskQuery.data.workflow_revision,
        content: draft.content,
      });
      if (!mounted.current) return;
      if (await answerDrafts.current.get(question.id)?.clear(draft) === false) return;
      setEditingQuestionIds((current) => {
        const nextIds = new Set(current);
        nextIds.delete(question.id);
        return nextIds;
      });
      toast.success(t("answerReviewSaved"));
      if (result.answer.flag?.includes("answer_assignment_conflict")) showAssignmentConflicts(result.answers ?? [], answer?.q_id ?? question.qId ?? question.id, answer?.answer_id);
    } catch (error) {
      setSaveErrors((current) => ({ ...current, [question.id]: answerErrorMessage(error, t) }));
    } finally {
      mutationLock.current = false;
      setPendingAnswer(null);
    }
  }

  async function saveAssignment(question: SubmissionQuestion, targetQId: string) {
    if (!taskId || !student || !taskQuery.data || readOnly || mutationLock.current) throw new Error("busy");
    const answer = answers.get(question.id);
    if (!answer?.answer_id) throw new Error("answer_missing");
    mutationLock.current = true;
    setPendingAnswer({ id: question.id, action: "reassign" });
    try {
      const result = await persistAnswer({ taskId, studentId: student.stu_id,
        qId: answer.q_id, answerId: answer.answer_id, targetQId,
        expectedWorkflowRevision: taskQuery.data.workflow_revision });
      if (!mounted.current) return;
      showAssignmentConflicts(result.answers ?? [], targetQId, answer.answer_id);
      toast.success(t("answerReviewSaved"));
    } finally {
      mutationLock.current = false;
      setPendingAnswer(null);
    }
  }

  function answerHref(questionId: string) {
    return collection?.detail(student?.stu_id, questionId)
      ?? `${studentPath(taskId ?? "", student?.stu_id ?? "")}?question=${encodeURIComponent(questionId)}`;
  }

  function showAssignmentConflicts(updatedAnswers: StudentAnswerInfo[], targetQId: string, answerId?: string) {
    setBlocked(updatedAnswers.filter(other => other.q_id === targetQId && other.answer_id !== answerId).map(other => ({
      label: `${other.number} · ${tx(locale, "同一题号有多份作答，请更正题号", "Multiple answers use this question; correct the question number")}`,
      href: answerHref(other.answer_id ?? other.q_id),
    })));
  }

  async function confirmAnswer(question: SubmissionQuestion) {
    const answer = answers.get(question.id);
    const confirmBlank = answerReviewBlocked(answer) && !answer?.flag?.includes("answer_assignment_conflict") && !answer?.content?.trim();
    if (answerReviewBlocked(answer) && !confirmBlank) {
      setBlocked(answerReviewNotes(answer, locale, true).filter(note => note.severity === "blocking").map(note => ({
        label: `${tx(locale, `第 ${question.label} 题`, `Question ${question.label}`)} · ${note.label}`,
        href: answerHref(question.id),
      })));
      return;
    }
    if (dirtyQuestionIds.has(question.id) || assignmentDirtyIds.has(question.id)) { setBatchMessage(tx(locale, "请先保存修改。", "Save your changes first.")); return; }
    if (!taskId || !student || !taskQuery.data || mutationLock.current) return;
    if (answerDrafts.current.get(question.id)?.conflict) return;
    mutationLock.current = true;
    setPendingAnswer({ id: question.id, action: "confirm" });
    setSaveErrors((current) => {
      const next = { ...current };
      delete next[question.id];
      return next;
    });
    try {
      await persistAnswer({
        taskId,
        studentId: student.stu_id,
        qId: question.qId ?? question.id, answerId: answers.get(question.id)?.answer_id,
        expectedWorkflowRevision: taskQuery.data.workflow_revision,
        ...(confirmBlank ? { content: "", flag: [...(answer?.flag ?? []), "manual_blank_confirmed"] } : {}),
        reviewStatus: "confirmed",
      });
      if (!mounted.current) return;
      toast.success(t("answerReviewConfirmed"));
    } catch (error) {
      setSaveErrors((current) => ({ ...current, [question.id]: answerErrorMessage(error, t) }));
    } finally {
      mutationLock.current = false;
      setPendingAnswer(null);
    }
  }

  async function confirmAllAnswers() {
    const issues = submissionConfirmationBlockers(taskQuery.data, locale, student?.stu_id, "student");
    if (issues.length) { setBlocked(issues); return; }
    if (!taskId || !student || !taskQuery.data || mutationLock.current) return;
    if (identityDirty) {
      setIdentityOpen(true);
      setBatchMessage(tx(locale, "请先保存正在修改的姓名与学号，再全部确认。", "Save the edited name and ID before confirming all."));
      return;
    }
    if (dirtyQuestionIds.size || assignmentDirtyIds.size) {
      setBatchMessage(tx(locale, "请先保存正在修改的作答，再确认全部复核。", "Save your edited answers before confirming all responses."));
      scrollToQuestion([...dirtyQuestionIds, ...assignmentDirtyIds][0]);
      return;
    }
    mutationLock.current = true;
    const pendingReviews: Array<SubmissionQuestion | null> = [...(pendingIdentity && !collection ? [null] : []), ...confirmableAnswers];
    setBatchTotal(pendingReviews.length);
    setBatchProgress(0);
    setBatchMessage(null);
    try {
      const result = await confirmSubmissionBatch(pendingReviews, taskQuery.data.workflow_revision, (question, revision) => question
        ? persistAnswer({ taskId, studentId: student.stu_id, qId: question.qId ?? question.id, answerId: answers.get(question.id)?.answer_id, expectedWorkflowRevision: revision, reviewStatus: "confirmed" }, true)
        : identityMutation.mutateAsync({ taskId, currentStudentId: student.stu_id, studentId: student.stu_id, studentName: student.stu_name, expectedWorkflowRevision: revision }),
      setBatchProgress);
      if (collection) await collection.refresh();
      if (!mounted.current || !identityDraft.isCurrent()) return;
      if (hasBlockedAnswers && !result.error) {
        setBlocked(submissionConfirmationBlockers(taskQuery.data, locale, student.stu_id, "all", collection?.detail));
        return;
      }
      setBatchMessage(result.error
        ? tx(locale, `已确认 ${result.completed} 项，剩余 ${result.remaining} 项未确认。`, `Confirmed ${result.completed}; ${result.remaining} remain. `) + answerErrorMessage(result.error, t)
        : collection ? tx(locale, "已确认全部作答。", "All answers confirmed.") : tx(locale, "本学生身份与已有作答均已确认。", "This student's identity and existing responses are confirmed."));
      if (result.error) await taskQuery.refetch();
    } finally {
      mutationLock.current = false;
      setBatchProgress(null);
    }
  }

  function startEditing(question: SubmissionQuestion) {
    if (readOnly || mutationLock.current) return;
    const answer = answers.get(question.id);
    setDrafts((current) => ({
      ...current,
      [question.id]: { content: answer?.content ?? "" },
    }));
    setEditingQuestionIds((current) => new Set(current).add(question.id));
  }

  function cancelEditing(question: SubmissionQuestion) { answerDrafts.current.get(question.id)?.requestLeave(() => finishCancelEditing(question)); }
  function finishCancelEditing(question: SubmissionQuestion) {
    const answer = answers.get(question.id);
    setDrafts((current) => ({
      ...current,
      [question.id]: { content: answer?.content ?? "" },
    }));
    setEditingQuestionIds((current) => {
      const nextIds = new Set(current);
      nextIds.delete(question.id);
      return nextIds;
    });
    setSaveErrors((current) => {
      if (!current[question.id]) return current;
      const nextErrors = { ...current };
      delete nextErrors[question.id];
      return nextErrors;
    });
  }

  async function saveIdentity(unchanged = false) {
    if (!taskId || !student || !taskQuery.data || mutationLock.current || (unchanged ? identityDirty : readOnly || !identityDirty)) return;
    const nextId = unchanged ? student.stu_id : identityId.trim();
    const nextName = unchanged ? student.stu_name : identityName.trim();
    const validationError = identityValidationError(nextId, nextName, t);
    if (validationError) {
      setIdentityOpen(true);
      setIdentityError(validationError);
      return;
    }
    if (dirtyQuestionIds.size > 0 || assignmentDirtyIds.size > 0) {
      setIdentityOpen(true);
      setIdentityError(t("studentSubmissionIdentityAnswerUnsaved"));
      return;
    }
    mutationLock.current = true;
    setIdentityAction(unchanged ? "confirm" : "save");
    setIdentitySavingStudent(nextId !== student.stu_id ? student : null);
    setIdentityError(null);
    let replacingStudentRoute = false;
    try {
      const result = await identityMutation.mutateAsync({
        taskId,
        currentStudentId: student.stu_id,
        expectedWorkflowRevision: taskQuery.data.workflow_revision,
        studentId: nextId,
        studentName: nextName,
      });
      if (!identityDraft.isCurrent()) return;
      if (!await identityDraft.clear({ identityId, identityName }) || !identityDraft.isCurrent()) return;
      setIdentityOpen(false);
      toast.success(unchanged ? tx(locale, "学生身份已确认。", "Student identity confirmed.") : tx(locale, "学生身份已保存并确认。", "Student identity saved and confirmed."));
      const nextSearch = new URLSearchParams(searchParams);
      nextSearch.delete("identity");
      // Draft guards on this page must see the completed write before the URL changes.
      // Keep the original student's row mounted through a rename.
      flushSync(() => setIdentityAction(null));
      if (result.student.stu_id !== student.stu_id) {
        replacingStudentRoute = true;
        navigate({
          pathname: studentPath(taskId, result.student.stu_id),
          search: nextSearch.toString() ? `?${nextSearch.toString()}` : "",
        }, { replace: true, state: { preserveScroll: true } });
      } else setSearchParams(nextSearch, { replace: true, state: { preserveScroll: true } });
    } catch (error) {
      if (identityDraft.isCurrent()) {
        setIdentityOpen(true);
        setIdentityError(identityErrorMessage(error, t));
      }
    } finally {
      mutationLock.current = false;
      // Router transitions can commit after this promise finishes. Retain the
      // original student until the keyed form unmounts, avoiding a not-found flash.
      if (mounted.current && !replacingStudentRoute) {
        setIdentityAction(null);
        setIdentitySavingStudent(null);
      }
    }
  }

  const batchStatus = batchProgress !== null ? `${tx(locale, "正在确认学生作答", "Confirming student answers")} · ${batchProgress}/${batchTotal}` : null;
  const pendingSaves: ReviewBlocker[] = [];
  if (pendingAnswer && student && taskId) {
    const number = questions.find(q => q.id === pendingAnswer.id)?.label ?? pendingAnswer.id;
    const section = pendingAnswer.action === "confirm" ? questionAnchorId(pendingAnswer.id) : `answer-${pendingAnswer.action}-${pendingAnswer.id}`;
    const action = pendingAnswer.action === "save" ? tx(locale, "正在保存作答", "Saving answer")
      : pendingAnswer.action === "reassign" ? tx(locale, "正在保存作答归属题号", "Saving the assigned question") : tx(locale, "正在确认作答", "Confirming answer");
    pendingSaves.push({ label: `${student.stu_name || student.stu_id} · ${tx(locale, `第 ${number} 题`, `Question ${number}`)} · ${action}`,
      href: `${answerHref(pendingAnswer.id)}#${encodeURIComponent(section)}` });
  } else if (batchStatus) {
    pendingSaves.push({ href: "#answer-confirm-progress", label: batchStatus });
  } else if (identityAction || identityMutation.isPending) {
    pendingSaves.push({ href: "#identity-save-location", label: identityAction === "confirm"
      ? tx(locale, "正在确认学生身份", "Confirming student identity")
      : tx(locale, "正在保存学生姓名与学号", "Saving student name and ID") });
  }
  const backHref = collection?.overview ?? buildBackHref(taskId, searchParams);

  return (
    <div className="w-full max-w-[1300px]">
      {!readOnly && student ? questions.filter((question) => drafts[question.id]).map((question) => <DraftField key={question.id} id={question.id} handles={answerDrafts} scope={`answers:${taskId}:${encodeURIComponent(studentId ?? "")}:${encodeURIComponent(question.id)}`} value={drafts[question.id]} baseline={{ content: answers.get(question.id)?.content ?? "" }} version={JSON.stringify({ content: answers.get(question.id)?.content ?? "" })} busy={mutationBusy} onRestore={(restored) => { setDrafts((current) => ({ ...current, [question.id]: restored })); setEditingQuestionIds((current) => new Set([...current, question.id])); }} />) : null}
      <div className="flex min-h-9 items-center justify-between gap-4">
        <h1 className="min-w-0 truncate text-[28px] font-bold leading-9 tracking-[-0.02em] text-foreground sm:text-[30px]">
          {collection?.student ? tx(locale, "校对我的作答", "Check my answers") : t("answerReviewTitle")}
        </h1>
        <Link
          to={backHref}
          onClick={(event) => { if (!confirmLeave()) event.preventDefault(); }}
          className="inline-flex shrink-0 items-center gap-1.5 text-[13px] font-medium text-muted-foreground outline-none hover:text-foreground focus-visible:rounded focus-visible:ring-2 focus-visible:ring-ring"
        >
          <ArrowLeft aria-hidden="true" className="h-4 w-4" />
          {t("answerReviewBackMatrix")}
        </Link>
      </div>
      <ReviewBlockDialog locale={locale} issues={blocked} onClose={() => setBlocked([])} />
      <NewTaskStepper currentStep={4} blockedFromStep={submissionReviewBlockers(taskQuery.data, locale).length ? 5 : undefined} lockedStepReason={locale === "zh-CN" ? "请先处理关键问题" : "Resolve required items first"} onLockedStepActivate={() => setBlocked(submissionReviewBlockers(taskQuery.data, locale))} />

      {!collection && readOnly ? (
        <div className="mt-4 rounded-[9px] border bg-card px-4 py-3 text-[12px] leading-5 text-muted-foreground">
          {tx(locale, "当前为历史回看；身份与作答内容只读，仍可确认核对结果。", "Historical view: identity and response content are read-only; you can still confirm your review.")}
        </div>
      ) : null}

      {taskQuery.isLoading ? (
        <PageState title={t("answerReviewLoading")} busy />
      ) : taskQuery.isError ? (
        <PageState title={t("answerReviewLoadError")} action={t("answerReviewRetry")} onAction={() => void taskQuery.refetch()} />
      ) : !taskId || !studentId ? (
        <PageState title={t("answerReviewRouteMissing")} href="/history" action={t("studentSubmissionBackHistory")} />
      ) : !student ? (
        <PageState
          title={t("answerReviewNotFound")}
          description={t("answerReviewNotFoundDescription")}
          href={collection?.overview ?? `/tasks/${encodeURIComponent(taskId)}/submissions`}
          action={t("answerReviewBackMatrix")}
        />
      ) : (
        <section className="mt-[22px] min-w-0" aria-label={`${student.stu_id} · ${t("studentSubmissionAllAnswersTitle")}`}>
          <dl className="grid grid-cols-2 gap-3 lg:grid-cols-4 lg:gap-5">
            <ReviewMetric
              label={t("studentSubmissionMetricIdentity")}
              value={t(pendingIdentity ? "studentSubmissionIdentityReview" : "studentSubmissionIdentityMatched")}
              detail={student.identity_match_method ? t(identityMethodKey(student.identity_match_method)) : "—"}
              tone={duplicateIdentity ? "warning" : identityBlocked ? "danger" : pendingIdentity ? "neutral" : "accent"}
            />
            <ReviewMetric
              label={t("studentSubmissionMetricCoverage")}
              value={formatPercent(questions.filter((question) => Boolean(answers.get(question.id)?.content?.trim())).length, questions.length)}
              detail={`${questions.filter((question) => Boolean(answers.get(question.id)?.content?.trim())).length}/${questions.length}`}
            />
            <ReviewMetric
              label={t("studentSubmissionMetricReview")}
              value={String(pendingAnswers.length)}
              detail={t("studentSubmissionMetricQuestions")}
              tone={questions.some(question => answerReviewAttention(answers.get(question.id)) === "blocking") ? "danger" : pendingAnswers.length ? "neutral" : "accent"}
            />
            <ReviewMetric
              label={t("studentSubmissionMetricSource")}
              value={sourceCount ? String(sourceCount) : "—"}
              detail={sourceCount > 1 ? tx(locale, "份文件", "files") : sourceCount ? t("studentSubmissionMetricFile") : t("studentSubmissionMetricUnknown")}
              tone="neutral"
            />
          </dl>

          {collection?.notice}
          <div className="mt-5">
          <StudentNavigation
            student={collection ? { ...student, stu_id: collection.number(student.stu_id) } : student}
            previous={studentNeighbors.previous}
            next={studentNeighbors.next}
            onPrevious={() => goToStudent(studentNeighbors.previous)}
            onNext={() => goToStudent(studentNeighbors.next)}
            identityOpen={identityOpen}
            readOnly={readOnly || !!collection}
            onToggleIdentity={() => {
              if (readOnly) return;
              if (identityOpen) identityDraft.requestLeave(() => setIdentityOpen(false)); else setIdentityOpen(true);
              setIdentityError(null);
            }}
            previewAction={(
              <OriginalFilePreviewTrigger
                state={sourcePreview.triggerState}
                unavailableReason={sourcePreview.unavailableReason}
                open={sourcePreview.isOpen}
                onOpen={sourcePreview.openPreview}
                onClose={sourcePreview.closePreview}
                t={t}
              />
            )}
            t={t}
          />
          </div>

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
                fileSelector={sourceChoices.length > 1 ? <OriginalFileSelector choices={sourceChoices.map(c => ({ id: c.source_id, name: c.filename }))}
                  value={selectedSourceChoice?.source_id} label={tx(locale, "选择原文件", "Select original file")}
                  onChange={source => setSelectedSource({ student: sourceScope, source })} /> : undefined}
                unavailableReason={sourcePreview.unavailableReason}
                onClose={sourcePreview.closePreview}
                onRetry={sourcePreview.retryPreview}
                t={t}
              />
            )}
            separatorLabel={t("sourcePreviewSplitLabel")}
            className="mt-3"
          >
          <div className="min-w-0">
          {!collection && (student.identity_status || identityOpen) ? (
            <div id={identityOpen ? undefined : "identity-save-location"} className={cn("mb-3 flex flex-wrap items-center justify-between gap-3 rounded-[10px] border bg-card p-4", duplicateIdentity ? "border-amber-200 text-amber-700 dark:text-amber-300" : identityBlocked && "border-red-200 text-red-700 dark:text-red-300")}>
              <p className={cn("text-sm", identityBlocked && "font-medium")}>{duplicateIdentity ? duplicateIdentityLabel(locale) : identityBlocked ? t("submissionReviewQueueIdentity") : tx(locale, "请核对姓名与学号；无误时可直接确认。", "Check the student name and ID, then confirm if correct.")}</p>
              <ReviewConfirmButton locale={locale} title={tx(locale, "确认身份", "Confirm identity")} confirmed={!pendingIdentity} blocked={identityBlocked && !duplicateIdentity} busy={identityAction === "confirm"} disabled={mutationBusy || identityDirty} onClick={() => void saveIdentity(true)} />
              {identityError && !identityOpen ? <p role="alert" className="w-full text-xs text-danger">{identityError}</p> : null}
            </div>
          ) : null}
          {identityOpen ? (
            <form id="identity-save-location"
              className="rounded-[10px] border bg-card p-4"
              onSubmit={(event) => {
                event.preventDefault();
                void saveIdentity();
              }}
            >
              <div className="flex flex-col gap-1 sm:flex-row sm:items-start sm:justify-between sm:gap-5">
                <div>
                  <h3 className="text-sm font-semibold text-foreground">{t("studentSubmissionIdentityTitle")}</h3>
                  <p className="mt-1 text-xs leading-5 text-muted-foreground">{t("studentSubmissionIdentityDescription")}</p>
                </div>
                {student.source_filename ? (
                  <span className="inline-flex min-w-0 items-center gap-1.5 text-xs text-muted-foreground" title={student.source_filename}>
                    <FileText aria-hidden="true" className="h-3.5 w-3.5 shrink-0" />
                    <span className="max-w-[280px] truncate">{student.source_filename}</span>
                  </span>
                ) : null}
              </div>
              <div className="mt-3 grid gap-3 sm:grid-cols-[1fr_1fr_auto] sm:items-end">
                <label className="grid gap-1.5 text-xs font-medium text-foreground">
                  {t("studentSubmissionStudentId")}
                  <input autoFocus={identityRequested} disabled={mutationBusy || Boolean(identitySavingStudent)} value={identityId} maxLength={160} aria-invalid={Boolean(identityError && studentIdentityIssue(identityId))} aria-describedby={identityError ? "identity-save-error" : undefined} onChange={(event) => { setIdentityId(event.target.value); setIdentityError(null); }} className="h-10 rounded-[7px] border bg-card px-3 text-sm outline-none focus:border-primary focus:ring-2 focus:ring-primary/15" />
                </label>
                <label className="grid gap-1.5 text-xs font-medium text-foreground">
                  {t("studentSubmissionStudentName")}
                  <input disabled={mutationBusy || Boolean(identitySavingStudent)} value={identityName} maxLength={160} aria-invalid={Boolean(identityError && studentIdentityIssue(identityName))} aria-describedby={identityError ? "identity-save-error" : undefined} onChange={(event) => { setIdentityName(event.target.value); setIdentityError(null); }} className="h-10 rounded-[7px] border bg-card px-3 text-sm outline-none focus:border-primary focus:ring-2 focus:ring-primary/15" />
                </label>
                <ReviewSaveButton confirmIdentity locale={locale} dirty={identityDirty} pending={identityAction === "save"}
                  disabled={mutationBusy || readOnly} onClick={() => void saveIdentity()} />
              </div>
              {identityError ? <p id="identity-save-error" className="mt-2 text-xs font-medium text-danger" role="alert">{identityError}</p> : null}
            </form>
          ) : null}

          <div className={identityOpen ? "mt-3" : undefined}>
            <div>
              <SmartPicker
                label={collection?.student ? tx(locale, "Ask SmarTAI：我的作答", "Ask SmarTAI: my answers") : tx(locale, "Ask SmarTAI：当前学生的作答", "Ask SmarTAI: this student’s answers")}
                placeholder={tx(locale, "找出缺答或待确认题目", "Find missing answers or questions awaiting confirmation")}
                query={questionFilterParam}
                matches={questionMatches}
                currentId={activeQuestion?.id ?? ""}
                filter={smartFilter}
                taskId={taskId}
                locale={locale}
                onSelect={(id) => scrollToQuestion(id)}
                t={t}
              />
            </div>
            <ReviewSearchHint />
          </div>

          {filteredQuestions.length ? (
            <div className={cn("mt-4 items-start", sourcePreview.isOpen ? "block" : "grid gap-4 lg:grid-cols-[clamp(180px,16vw,240px)_minmax(0,1fr)]")}>
              <aside className={sourcePreview.isOpen ? "hidden" : "sticky top-[86px] z-20 hidden max-h-[calc(100vh-102px)] overflow-hidden rounded-[10px] border bg-card lg:flex lg:flex-col"} aria-label={tx(locale, "题目导航", "Question navigation")}>
                <div className="shrink-0 border-b px-3 py-3">
                  <p className="text-xs font-bold text-foreground">{tx(locale, "题目导航", "Questions")}</p>
                  <p className="mt-1 text-[11px] leading-4 text-muted-foreground">{tx(locale, `共 ${filteredQuestions.length} 题 · 点击定位`, `${filteredQuestions.length} questions · select to locate`)}</p>
                </div>
                <div className="min-h-0 overflow-y-auto p-2 overscroll-contain">
                  {filteredQuestions.map((question) => {
                    const answer = answers.get(question.id);
                    const active = question.id === activeQuestion?.id;
                    const state = getAnswerState(answer);
                    return (
                      <button
                        key={question.id}
                        type="button"
                        aria-current={active ? "true" : undefined}
                        onClick={() => scrollToQuestion(question.id)}
                        className={cn(
                          "mb-1 flex min-h-10 w-full items-center justify-between rounded-[7px] px-2.5 text-left text-xs font-semibold transition last:mb-0",
                          active ? "bg-primary text-primary-foreground" : "text-muted-foreground hover:bg-muted hover:text-foreground",
                        )}
                      >
                        <span className="truncate" title={tx(locale, `第 ${question.label} 题`, problemLabel({ q_id: question.id, number: question.label }))}>{tx(locale, `第 ${question.label} 题`, problemLabel({ q_id: question.id, number: question.label }))}</span>
                        <span className={cn(
                          "ml-1 h-2 w-2 shrink-0 rounded-full",
                          active ? "bg-white" : answerReviewAttention(answer) === "blocking" ? "bg-red-500" : answerReviewAttention(answer) === "advisory" ? "bg-amber-500" : "bg-emerald-500",
                        )} />
                      </button>
                    );
                  })}
                </div>
              </aside>

              <div className="min-w-0 space-y-5">
                {filteredQuestions.map((question, index) => (
                  <AnswerReviewCard
                    key={question.id}
                    perspective={collection ? collection.student ? "student" : "teacher" : undefined}
                    assignmentControl={!collection && answers.get(question.id)?.answer_id ? <AnswerAssignmentField
                      scope={`answer-question:${taskId}:${studentId}:${question.id}`}
                      value={answers.get(question.id)!.q_id} options={questionOptions} locale={locale}
                      readOnly={readOnly} saving={mutationBusy}
                      onDirtyChange={dirty => setAssignmentDirtyIds(current => {
                        if (current.has(question.id) === dirty) return current;
                        const next = new Set(current); if (dirty) next.add(question.id); else next.delete(question.id); return next;
                      })}
                      onSave={value => saveAssignment(question, value)} /> : null}
                    question={question}
                    showUnmatchedSourceAdvice={Boolean(warnAboutSource)}
                    answer={answers.get(question.id)}
                    draft={drafts[question.id] ?? { content: "" }}
                    sourceFilename={(student.source_choices?.length ?? 0) > 1 ? undefined : student.source_filename}
                    previous={filteredQuestions[index - 1] ?? null}
                    next={filteredQuestions[index + 1] ?? null}
                    dirty={dirtyQuestionIds.has(question.id)}
                    saving={savingQuestionId === question.id}
                    savingContent={savingQuestionId === question.id && pendingAnswer?.action === "save"}
                    confirming={savingQuestionId === question.id && pendingAnswer?.action === "confirm"}
                    assignmentDirty={assignmentDirtyIds.has(question.id)}
                    locked={mutationBusy}
                    saveError={saveErrors[question.id]}
                    editing={editingQuestionIds.has(question.id)}
                    readOnly={readOnly || Boolean(identitySavingStudent) || mutationBusy && savingQuestionId !== question.id}
                    onDraftChange={(patch) => updateDraft(question.id, patch)}
                    onSave={() => void saveAnswer(question)}
                    onEdit={() => startEditing(question)}
                    onCancel={() => cancelEditing(question)}
                    onConfirm={() => void confirmAnswer(question)}
                    onNavigate={scrollToQuestion}
                    locale={locale}
                    t={t}
                  />
                ))}
              </div>
            </div>
          ) : (
            <div className="mt-4 flex min-h-[260px] items-center justify-center rounded-[10px] border bg-card px-6 text-center">
              <div>
                <AlertCircle aria-hidden="true" className="mx-auto h-6 w-6 text-muted-foreground" />
                <p className="mt-3 text-sm font-semibold text-foreground">{t("answerReviewNoMatches")}</p>
                <button
                  type="button"
                  onClick={() => {
                    setFilterParam("questionFilter", "");
                  }}
                  className="mt-2 text-sm font-semibold text-primary hover:underline"
                >
                  {t("answerReviewClearSearch")}
                </button>
              </div>
            </div>
          )}

          {batchStatus && <p id="answer-confirm-progress" role="status" className="mt-3 text-sm">{batchStatus}</p>}
          <ReviewStageActions className="mb-8 mt-6"
            confirmation={(!collection || !readOnly) && (!hasBlockedAnswers || confirmableAnswers.length > 0) ? <ReviewConfirmButton locale={locale} all confirmed={!pendingIdentity && pendingAnswers.length === 0 && !submissionReviewBlockers(taskQuery.data, locale, student.stu_id).length} busy={batchProgress !== null} disabled={mutationBusy} onClick={() => void confirmAllAnswers()} /> : undefined}
            back={{ href: backHref, label: t("answerReviewBackOverview") }}
            next={collection ? { ...collection.next, disabled: collection.next.disabled || mutationBusy || !!dirtyQuestionIds.size } : { label: t("submissionReviewEnterGradingSetup"), pending: pendingSaves, onClick: () => {
              const issues = submissionReviewBlockers(taskQuery.data, locale);
              if (issues.length) setBlocked(issues);
              else navigate(`/tasks/${encodeURIComponent(taskId)}/grading-setup`);
            } }}
          />
          {batchMessage ? <p role="status" className="mb-4 text-sm text-muted-foreground">{batchMessage}</p> : null}
          {!readOnly && questions.some((question) => !answers.has(question.id)) ? <p className="mb-4 text-xs text-muted-foreground">{tx(locale, "缺失作答需逐题处理，可返回总览补充。", "Handle missing answers individually, or return to the overview to add them.")}</p> : null}
          </div>
          </SourceComparisonWorkspace>
        </section>
      )}
    </div>
  );
}

function StudentNavigation({ student, previous, next, onPrevious, onNext, identityOpen, readOnly, onToggleIdentity, previewAction, t }: {
  student: StudentSubmission;
  previous: StudentSubmission | null;
  next: StudentSubmission | null;
  onPrevious: () => void;
  onNext: () => void;
  identityOpen: boolean;
  readOnly: boolean;
  onToggleIdentity: () => void;
  previewAction: ReactNode;
  t: (key: MessageKey) => string;
}) {
  return (
    <nav aria-label={t("answerReviewStudentNavigation")} className="grid min-h-[72px] grid-cols-2 gap-2 rounded-[10px] border bg-card p-2 xl:grid-cols-[minmax(140px,0.7fr)_minmax(300px,1.5fr)_minmax(140px,0.7fr)_minmax(280px,auto)] xl:items-center">
      <Button type="button" variant="ghost" className="order-2 h-10 justify-start px-3 xl:order-1" disabled={!previous} onClick={onPrevious}>
        <ArrowLeft aria-hidden="true" className="h-4 w-4" />
        <span className="min-w-0 truncate">{previous?.stu_name || t("answerReviewPreviousStudent")}</span>
      </Button>
      <div className="order-1 col-span-2 flex min-h-14 min-w-0 items-center justify-center rounded-[9px] bg-primary/[0.07] px-4 py-2 text-center ring-1 ring-inset ring-primary/10 xl:order-2 xl:col-span-1" title={`${student.stu_id} · ${student.stu_name || student.stu_id}`}>
        <p className="flex min-w-0 flex-wrap items-baseline justify-center gap-x-2 leading-tight text-primary">
          <span className="max-w-full truncate text-[20px] font-extrabold tracking-[-0.02em]">{student.stu_name || student.stu_id}</span>
          <span className="max-w-full truncate text-[15px] font-bold text-primary/75">{student.stu_id}</span>
        </p>
      </div>
      <Button type="button" variant="ghost" className="order-3 h-10 justify-end px-3" disabled={!next} onClick={onNext}>
        <span className="min-w-0 truncate">{next?.stu_name || t("answerReviewNextStudent")}</span>
        <ArrowRight aria-hidden="true" className="h-4 w-4" />
      </Button>
      <div className="order-4 col-span-2 flex min-w-0 flex-wrap items-center justify-end gap-2 xl:col-span-1 xl:flex-nowrap">
        <Button type="button" variant="secondary" className="h-10 px-3" disabled={readOnly} onClick={onToggleIdentity}>
          {identityOpen ? <X aria-hidden="true" className="h-4 w-4" /> : <Pencil aria-hidden="true" className="h-4 w-4" />}
          {t(identityOpen ? "studentSubmissionCloseIdentity" : "studentSubmissionEditIdentity")}
        </Button>
        {previewAction}
      </div>
    </nav>
  );
}

function SmartPicker({ label, placeholder, query, matches, currentId, filter, taskId, locale, onSelect, t }: {
  label: string;
  placeholder: string;
  query: string;
  matches: PickerMatch[];
  currentId: string;
  filter: TaskFilterController;
  taskId?: string;
  locale: Locale;
  onSelect: (id: string) => void;
  t: (key: MessageKey) => string;
}) {
  const [open, setOpen] = useState(false);

  function handleBlur(event: FocusEvent<HTMLDivElement>) {
    if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setOpen(false);
  }

  return (
    <div className="relative" onFocusCapture={() => setOpen(true)} onBlurCapture={handleBlur}>
      <TaskQueryBar filter={filter} taskId={taskId} locale={locale} label={label} placeholder={placeholder} />
      {open && !filter.pending && !filter.unrecognized ? (
        <div className="absolute left-0 right-0 top-full z-40 max-h-[280px] overflow-auto rounded-[9px] border bg-card p-1.5 shadow-xl">
          <p className="px-2 py-1 text-[10px] leading-4 text-muted-foreground">
            {query ? `${matches.length} ${t("answerReviewMatches")}` : t("answerReviewLocalMatchHint")}
          </p>
          {matches.length ? matches.slice(0, 40).map(({ item, kind }) => (
            <button
              key={item.id}
              type="button"
              onMouseDown={(event) => event.preventDefault()}
              onClick={() => {
                onSelect(item.id);
                setOpen(false);
              }}
              className={cn(
                "flex min-h-[44px] w-full items-center justify-between gap-3 rounded-[7px] px-2.5 py-1.5 text-left outline-none hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring",
                item.attention && "bg-red-50/80 hover:bg-red-100/75 dark:bg-red-950/25 dark:hover:bg-red-950/40",
                item.id === currentId && !item.attention && "bg-primary/[0.055]",
                item.id === currentId && item.attention && "ring-1 ring-inset ring-red-300/70 dark:ring-red-800",
              )}
            >
              <span className="min-w-0">
                <span className="block truncate text-xs font-semibold text-foreground">{item.primary}</span>
                <span className="block truncate text-[10px] text-muted-foreground">{item.secondary}</span>
              </span>
              {item.attention ? (
                <span className="shrink-0 rounded-full bg-red-100 px-2 py-0.5 text-[10px] font-semibold text-red-700 dark:bg-red-950/70 dark:text-red-200">
                  {t("historyNeedsAttention")}
                </span>
              ) : kind !== "all" ? (
                <span className={cn(
                  "shrink-0 rounded-full px-2 py-0.5 text-[10px] font-semibold",
                  kind === "exact" ? "bg-teal-100 text-teal-700 dark:bg-teal-950/60 dark:text-teal-200" : "bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-300",
                )}>
                  {t(kind === "exact" ? "answerReviewExactMatch" : "answerReviewRelatedMatch")}
                </span>
              ) : null}
            </button>
          )) : (
            <p className="px-3 py-5 text-center text-xs text-muted-foreground">{t("answerReviewNoMatches")}</p>
          )}
        </div>
      ) : null}
    </div>
  );
}

function AnswerAssignmentField({ scope, value, options, locale, readOnly, saving, onDirtyChange, onSave }: {
  scope: string; value: string; options: SubmissionQuestion[]; locale: Locale; readOnly: boolean; saving: boolean;
  onDirtyChange: (dirty: boolean) => void; onSave: (value: string) => Promise<void>;
}) {
  const [selected, setSelected] = useState(value);
  const [error, setError] = useState(false);
  const draft = useDraftProtection({ scope, value: { selected }, baseline: { selected: value }, version: value,
    enabled: !readOnly, busy: saving, onRestore: restored => setSelected(restored.selected) });
  useEffect(() => { onDirtyChange(selected !== value); }, [selected, value]);
  async function save() {
    setError(false);
    try { await draft.runFormal(() => onSave(selected), { selected }); }
    catch { setError(true); }
  }
  return <section className="mb-5 space-y-3">
    <h3 className="text-sm font-semibold text-foreground">{tx(locale, "题号", "Question number")}</h3>
    <select value={selected} onChange={event => setSelected(event.target.value)} disabled={readOnly || saving}
      aria-label={tx(locale, "题号", "Question number")}
      className="h-[50px] w-full rounded-[8px] border bg-background px-4 text-sm outline-none focus:border-primary focus:ring-2 focus:ring-primary/15">
      {options.map(question => <option key={question.id} value={question.id}>{question.label}</option>)}
    </select>
    {!readOnly ? <div className="flex items-center justify-end gap-3">
      {error ? <p role="alert" className="text-xs text-danger">{tx(locale, "保存失败，请重试。", "Save failed. Try again.")}</p> : null}
      <ReviewSaveButton locale={locale} dirty={selected !== value} pending={draft.formalPending}
        disabled={saving || Boolean(draft.conflict) || !options.some(question => question.id === selected)}
        onClick={() => void save()} />
    </div> : null}
  </section>;
}

export function AnswerReviewCard({ perspective, question, answer, draft, sourceFilename, previous, next, dirty, saving, savingContent, confirming, assignmentDirty, locked, saveError, editing, readOnly, onDraftChange, onSave, onEdit, onCancel, onConfirm, onNavigate, locale, t, assignmentControl, showUnmatchedSourceAdvice }: {
  assignmentControl?: ReactNode;
  showUnmatchedSourceAdvice: boolean;
  question: SubmissionQuestion;
  answer?: StudentAnswerInfo;
  draft: AnswerDraft;
  sourceFilename?: string | null;
  previous: SubmissionQuestion | null;
  next: SubmissionQuestion | null;
  dirty: boolean;
  saving: boolean;
  savingContent: boolean;
  confirming: boolean;
  assignmentDirty: boolean;
  locked: boolean;
  saveError?: string;
  editing: boolean;
  perspective?: "student" | "teacher";
  readOnly: boolean;
  onDraftChange: (patch: Partial<AnswerDraft>) => void;
  onSave: () => void;
  onEdit: () => void;
  onCancel: () => void;
  onConfirm: () => void;
  onNavigate: (id: string) => void;
  locale: Locale;
  t: (key: MessageKey) => string;
}) {
  const state = getAnswerState(answer);
  return (
    <article id={questionAnchorId(question.id)} data-question-id={question.id} className="scroll-mt-[86px] overflow-hidden rounded-[10px] border bg-card">
      <header className="flex flex-col gap-3 border-b px-5 py-4 sm:flex-row sm:items-center sm:justify-between">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-[20px] font-bold text-foreground">{tx(locale, `第 ${question.label} 题`, `Question ${question.label}`)}</h2>
            <span className="rounded-full bg-slate-100 px-2.5 py-1 text-[11px] font-semibold text-muted-foreground dark:bg-slate-800">{questionTypeLabel(question.type, locale)}</span>
            {showUnmatchedSourceAdvice ? (
              <span className="rounded-full bg-amber-50 px-2.5 py-1 text-[11px] font-semibold text-amber-800 dark:bg-amber-950 dark:text-amber-200">
                {t("studentSubmissionSourceNoMatchedResponse")}
              </span>
            ) : null}
            {!answer ? <AnswerStateBadge state={state} answer={answer} locale={locale} t={t} /> : null}
          </div>
          <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1">
            <p className="text-[11px] text-muted-foreground">{perspective === "teacher" ? tx(locale, "学生负责校对作答，你可以查看原件。", "Students review their own work. You can view the original.")
              : perspective === "student" ? (readOnly ? tx(locale, "作答已锁定。", "Your work is locked.") : tx(locale, "请对照原件核对识别结果。", "Check recognition against your original."))
              : tx(locale, "题目与学生作答在同一卡片内连续校对；题目只读。", "Review the read-only question and student response together in this card.")}</p>
            <ReviewIssueNotes issues={answerReviewNotes(answer, locale)} />
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2 max-sm:[&_button]:px-2 max-sm:[&_button]:text-xs! sm:shrink-0">
          {answer && !(perspective && readOnly) ? <ReviewConfirmButton title={tx(locale, `第 ${question.label} 题`, `Question ${question.label}`)} locale={locale} confirmed={state === "reviewed" && !dirty} resolved={answerReviewResolved(answer) && !dirty && !assignmentDirty} blocked={answerReviewAttention(answer) === "blocking"} busy={confirming} disabled={locked || dirty || assignmentDirty} onClick={onConfirm} /> : null}
          <Button type="button" variant="secondary" className="h-9 px-3" aria-label={t("answerReviewPreviousQuestion")} disabled={!previous} onClick={() => previous && onNavigate(previous.id)}>
            <ArrowUp aria-hidden="true" className="h-4 w-4" />{tx(locale, "上一题", "Previous")}
          </Button>
          <Button type="button" variant="secondary" className="h-9 px-3" aria-label={t("answerReviewNextQuestion")} disabled={!next} onClick={() => next && onNavigate(next.id)}>
            {tx(locale, "下一题", "Next")}<ArrowDown aria-hidden="true" className="h-4 w-4" />
          </Button>
        </div>
      </header>

      <div className="p-5">
        {assignmentControl && <div id={`answer-reassign-${question.id}`}>{assignmentControl}</div>}
        <section>
          <h3 className="text-sm font-semibold text-foreground">{t("answerReviewQuestionContextTitle")}</h3>
          <div className="mt-3 min-h-[72px] rounded-[8px] bg-slate-50 px-4 py-3 dark:bg-slate-900/45">
            {question.stem ? <MarkdownMath className="text-foreground">{question.stem}</MarkdownMath> : <p className="text-sm text-muted-foreground">{t("answerReviewStemUnavailable")}</p>}
          </div>
        </section>

        <section id={`answer-save-${question.id}`} className="mt-5">
          <div className="flex flex-wrap items-end justify-between gap-3">
            <div>
              <h3 className="text-sm font-semibold text-foreground">{perspective === "student" ? tx(locale, "我的作答", "My answer") : t("answerReviewRecognizedTextTitle")}</h3>
              {!readOnly && <p className="mt-1 text-[11px] text-muted-foreground">
                {tx(locale, editing ? "编辑作答原文，保存后可查看排版效果。" : "可编辑原文以修正识别结果。", editing ? "Edit the original answer text and save to view the formatted response." : "Edit the original answer text to correct the transcription.")}
              </p>}
            </div>
            <div className="flex flex-wrap items-center justify-end gap-2">
              {sourceFilename ? <span className="inline-flex max-w-[300px] items-center gap-1.5 truncate text-[11px] text-muted-foreground" title={sourceFilename}><FileText aria-hidden="true" className="h-3.5 w-3.5 shrink-0" />{sourceFilename}</span> : null}
              {!editing && !readOnly ? (
                <Button type="button" variant="secondary" className="h-8 px-3" onClick={onEdit}>
                  <Pencil aria-hidden="true" className="h-3.5 w-3.5" />
                  {tx(locale, "修改", "Edit")}
                </Button>
              ) : null}
            </div>
          </div>
          {editing ? (
            <>
              <textarea
                disabled={readOnly || saving}
                value={draft.content}
                onChange={(event) => onDraftChange({ content: event.target.value })}
                placeholder={t("answerReviewContentPlaceholder")}
                className="mt-3 min-h-[132px] w-full resize-y rounded-[8px] border bg-slate-50 px-4 py-3 font-mono text-sm leading-6 text-foreground outline-none placeholder:text-muted-foreground focus:border-primary focus:bg-card focus:ring-2 focus:ring-primary/15 dark:bg-slate-900/45"
              />
              <div className="mt-3 flex flex-col gap-2 sm:flex-row sm:justify-end">
                <Button type="button" variant="secondary" className="h-9 px-4" disabled={readOnly || locked} onClick={onCancel}>
                  <X aria-hidden="true" className="h-4 w-4" />
                  {tx(locale, "取消", "Cancel")}
                </Button>
                <ReviewSaveButton locale={locale} dirty={dirty} pending={savingContent}
                  disabled={readOnly || locked || assignmentDirty} onClick={onSave} />
              </div>
            </>
          ) : (
            <div className="mt-3 min-h-[96px] rounded-[8px] bg-slate-50 px-4 py-3 text-sm leading-6 dark:bg-slate-900/45">
              {answer?.content?.trim() ? (
                <StudentAnswerContent answer={answer} question={question} className="text-foreground" />
              ) : (
                <p className="text-muted-foreground">{t(state === "missing" ? "studentSubmissionMissingAnswer" : "studentSubmissionBlankAnswer")}</p>
              )}
            </div>
          )}
        </section>

        {saveError ? <p className="mt-3 rounded-[8px] border border-red-200 bg-red-50 px-4 py-2.5 text-xs font-medium text-red-700" role="alert">{saveError}</p> : null}
      </div>
    </article>
  );
}

function AnswerStateBadge({ state, answer, locale, t }: {
  state: SubmissionAnswerState;
  answer?: StudentAnswerInfo;
  locale: Locale;
  t: (key: MessageKey) => string;
}) {
  const flagText = (answer?.flag ?? []).filter(flag => !flag.startsWith("recognition_invalid_fields:")).join(" · ");
  const lowConfidence = /低置信|low[ -]?confidence|confidence/i.test(flagText);
  return (
    <span className={cn(
      "inline-flex h-7 shrink-0 items-center justify-center rounded-full px-3 text-[11px] font-semibold",
      state === "recognized" && "bg-emerald-100 text-emerald-700 dark:bg-emerald-950/70 dark:text-emerald-200",
      state === "reviewed" && "bg-emerald-100 text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-200",
      state === "flagged" && "bg-red-100 text-red-700 dark:bg-red-950/70 dark:text-red-200",
      (state === "empty" || state === "missing") && "bg-emerald-100 text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-200",
    )} title={answerReviewQueueReason(answer, locale)}>
      {state === "flagged" && lowConfidence ? tx(locale, "低置信", "Low confidence") : t(STATUS_KEYS[state])}
    </span>
  );
}

function ReviewMetric({ label, value, detail, tone = "primary" }: {
  label: string;
  value: string;
  detail: string;
  tone?: "primary" | "accent" | "warning" | "danger" | "neutral";
}) {
  return (
    <div className="min-h-[90px] rounded-[10px] border bg-card px-4 py-3.5 sm:px-5">
      <dt className="text-[12px] font-medium text-muted-foreground">{label}</dt>
      <dd className="mt-2 flex min-w-0 items-baseline gap-2">
        <span className={cn(
          "min-w-0 truncate text-[22px] font-bold leading-7 tracking-[-0.02em]",
          tone === "primary" && "text-primary",
          tone === "accent" && "text-teal-600 dark:text-teal-300",
          tone === "warning" && "text-amber-600 dark:text-amber-300",
          tone === "danger" && "text-red-500 dark:text-red-300",
          tone === "neutral" && "text-foreground",
        )} title={value}>
          {value}
        </span>
        <span className="shrink-0 text-[11px] text-muted-foreground">{detail}</span>
      </dd>
    </div>
  );
}

function PageState({ title, description, action, onAction, href, busy = false }: {
  title: string;
  description?: string;
  action?: string;
  onAction?: () => void;
  href?: string;
  busy?: boolean;
}) {
  const actionClass = "mt-4 inline-flex h-9 items-center justify-center rounded-[7px] border bg-card px-4 text-sm font-semibold text-foreground outline-none hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring";
  return (
    <div className="mt-[45px] flex min-h-[430px] items-center justify-center rounded-[10px] border bg-card px-6 py-10 text-center" role={busy ? "status" : undefined}>
      <div className="max-w-md">
        {busy ? <LoaderCircle aria-hidden="true" className="mx-auto h-7 w-7 animate-spin text-primary" /> : <AlertCircle aria-hidden="true" className="mx-auto h-7 w-7 text-muted-foreground" />}
        <p className="mt-4 text-sm font-semibold text-foreground">{title}</p>
        {description ? <p className="mt-1 text-sm leading-6 text-muted-foreground">{description}</p> : null}
        {action && onAction ? <button type="button" className={actionClass} onClick={onAction}>{action}</button> : null}
        {action && href ? <Link className={actionClass} to={href}>{action}</Link> : null}
      </div>
    </div>
  );
}

function matchPickerItems(items: PickerItem[], query: string): PickerMatch[] {
  const normalized = normalize(query);
  if (!normalized) return items.map((item) => ({ item, kind: "all" }));
  return items
    .map((item): PickerMatch | null => {
      if (item.exactValues.some((value) => normalizeComparable(value) === normalizeComparable(normalized))) return { item, kind: "exact" };
      const descriptor = normalize(item.searchable);
      const terms = normalized.split(/\s+/).filter(Boolean);
      if (descriptor.includes(normalized) || terms.every((term) => descriptor.includes(term))) return { item, kind: "related" };
      return null;
    })
    .filter((match): match is PickerMatch => match !== null)
    .sort((a, b) => Number(b.kind === "exact") - Number(a.kind === "exact"));
}

function questionPickerItem(question: SubmissionQuestion): PickerItem {
  const descriptor = `${question.label} ${question.id} ${question.type} ${question.stem}`;
  return {
    id: question.id,
    primary: problemLabel({ q_id: question.id, number: question.label }),
    secondary: question.type || question.stem || question.id,
    searchable: `${descriptor} ${questionSearchAliases(descriptor)}`,
    exactValues: [question.id, question.label, `q${question.label}`, `第${question.label}题`, question.type],
  };
}

function selectMatched<T>(values: T[], matches: PickerMatch[], query: string, getId: (value: T) => string, keepAllWhenEmpty = false) {
  if (!query.trim()) return values;
  if (!matches.length) return keepAllWhenEmpty ? values : [];
  const ids = new Set(matches.map((match) => match.item.id));
  return values.filter((value) => ids.has(getId(value)));
}

function neighbors<T>(values: T[], currentId: string | undefined, getId: (value: T) => string) {
  const index = values.findIndex((value) => getId(value) === currentId);
  return {
    previous: index > 0 ? values[index - 1] : null,
    next: index >= 0 && index < values.length - 1 ? values[index + 1] : null,
  };
}

function buildBackHref(taskId: string | undefined, searchParams: URLSearchParams) {
  if (!taskId) return "/history";
  const returnParams = searchParams.get("returnParams");
  return `/tasks/${encodeURIComponent(taskId)}/submissions${returnParams ? `?${returnParams}` : ""}`;
}

function answerErrorMessage(error: unknown, t: (key: MessageKey) => string) {
  const normalized = normalizeAPIError(error);
  const code = getAPIErrorCode(normalized) ?? "";
  if (isWorkflowRevisionConflictCode(code)) return t("answerReviewStale");
  if (code === "workflow_busy" || code === "task_workflow_busy" || normalized.status === 409) return t("answerReviewUnavailable");
  return t("answerReviewSaveError");
}

function isKeyboardNavigationBlocked(target: EventTarget | null) {
  if (!(target instanceof HTMLElement)) return false;
  return Boolean(target.closest("input, textarea, select, [contenteditable='true'], [role='dialog'], [role='separator'], [data-source-preview-panel]"));
}

function scrollQuestionIntoView(questionId: string, behavior: ScrollBehavior) {
  const element = document.getElementById(questionAnchorId(questionId));
  if (!element) return;
  const top = window.scrollY + element.getBoundingClientRect().top - 86;
  window.scrollTo({ top: Math.max(0, top), left: 0, behavior });
}

function questionAnchorId(questionId: string) {
  return `answer-question-${questionId}`;
}

function normalize(value: string) {
  return value.trim().toLocaleLowerCase();
}

function normalizeComparable(value: string) {
  return normalize(value).replace(/第|题|\s/g, "").replace(/^q/i, "");
}

function studentPath(taskId: string, studentId: string) {
  return `/tasks/${encodeURIComponent(taskId)}/students/${encodeURIComponent(studentId)}`;
}

function formatPercent(numerator: number, denominator: number) {
  if (!denominator) return "—";
  return `${Math.round((numerator / denominator) * 100)}%`;
}

function identityMethodKey(method: NonNullable<StudentSubmission["identity_match_method"]>): MessageKey {
  if (method === "roster") return "studentSubmissionIdentityMethodRoster";
  if (method === "manual_review") return "studentSubmissionIdentityMethodManual";
  return "studentSubmissionIdentityMethodFilename";
}

function identityValidationError(id: string, name: string, t: (key: MessageKey) => string) {
  const idIssue = studentIdentityIssue(id);
  const nameIssue = studentIdentityIssue(name);
  if (idIssue === "required" && nameIssue === "required") return t("studentSubmissionIdentityRequired");
  if (idIssue === "required") return t("studentSubmissionIdentityIdRequired");
  if (nameIssue === "required") return t("studentSubmissionIdentityNameRequired");
  if (idIssue === "placeholder") return t("studentSubmissionIdentityIdPlaceholder");
  if (nameIssue === "placeholder") return t("studentSubmissionIdentityNamePlaceholder");
  return null;
}

function identityErrorMessage(error: unknown, t: (key: MessageKey) => string) {
  const normalized = normalizeAPIError(error);
  const code = getAPIErrorCode(normalized) ?? "";
  if (code === "student_identity_conflict") return t("studentSubmissionIdentityConflict");
  if (isWorkflowRevisionConflictCode(code)) return t("studentSubmissionIdentityStale");
  if (code === "workflow_busy" || code === "task_workflow_busy") return t("studentSubmissionIdentityBusy");
  if (code === "student_identity_edit_unavailable") return t("studentSubmissionIdentityUnavailable");
  if (code === "student_identity_required") return t("studentSubmissionIdentityInvalid");
  if (code === "student_identity_placeholder") return t("studentSubmissionIdentityPlaceholder");
  if (normalized.status === 404) return t("studentSubmissionIdentityNotFound");
  if (normalized.status === 403) return t("studentSubmissionIdentityForbidden");
  if (normalized.status === 0 || normalized.status >= 500) return t("studentSubmissionIdentityUncertain");
  return t("studentSubmissionIdentityError");
}


function tx(locale: Locale, zh: string, en: string) {
  return locale === "zh-CN" ? zh : en;
}
