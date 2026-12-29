import { useCollection, studentUrl } from "@/components/tasks/CollectionContext";
import { Check } from "lucide-react";
import { useLayoutEffect, useRef, useState } from "react";
import { Link, useLocation, useParams } from "react-router-dom";
import { useTask } from "@/api/hooks/tasks";
import { useI18n } from "@/i18n/I18nProvider";
import type { MessageKey } from "@/i18n/messages";
import { canTaskBeRegraded, getTaskReachableStep } from "@/lib/taskFlow";

const STEP_KEYS: MessageKey[] = [
  "newTaskStepTask",
  "newTaskStepUpload",
  "newTaskStepQuestionReview",
  "newTaskStepSubmissions",
  "newTaskStepGradingSetup",
  "newTaskStepGrading",
  "newTaskStepReview",
  "newTaskStepComplete",
];

const STEP_PATHS = [
  "edit",
  "upload/problems",
  "questions",
  "submissions/upload",
  "submissions",
  "grading-setup",
  "review",
  "results",
] as const;

const COMPACT_ENGLISH_LABELS = [
  "New Task",
  "Questions",
  "Question Review",
  "Submissions",
  "Submission Review",
  "Grading",
  "Review Results",
  "Analysis",
] as const;

// Pages keep their existing task step IDs. Only the student-submission flow
// configures grading before viewing answers and has a separate code page.
type Step = number | "code";
const batchOrder: Step[] = STEP_KEYS.map((_, index) => index);
const personalOrder: Step[] = [2, 3, 4, 6];
const personalSteps = ["questions", "upload", "answers", "results"];
const personalLabels = [["查看题目", "Questions"], ["上传作答", "Upload"], ["校对作答", "Review Answers"], ["批改结果", "Results"]];
const collectionOrder: Step[] = [0, 1, 2, 3, 5, "code", 4, 6, 7];
const collectionLabels: Partial<Record<Step, [string, string]>> = {
  3: ["提交设置", "Submission Settings"],
  5: ["批改配置", "Grading Settings"],
  code: ["发放作业码", "Share Code"],
  4: ["查看作答", "View Submissions"],
};

interface NewTaskStepperProps {
  currentStep?: Step;
  collecting?: boolean;
  reachableStep?: number;
  returnState?: unknown;
  returnStateStep?: number;
  lockedStep?: number;
  /** A current hard review issue also blocks previously reachable later stages. */
  blockedFromStep?: number;
  lockedStepReason?: string;
  onLockedStepActivate?: () => void;
}

export function NewTaskStepper({
  currentStep: active = 0,
  collecting = false,
  reachableStep,
  returnState,
  returnStateStep,
  lockedStep,
  blockedFromStep,
  lockedStepReason,
  onLockedStepActivate,
}: NewTaskStepperProps) {
  const { locale, t } = useI18n();
  const { taskId } = useParams();
  const taskQuery = useTask(taskId);
  const location = useLocation();
  const published = !!taskQuery.data?.collection;
  const view = useCollection();
  const personal = view?.student ? view.work.rows[0] : undefined;
  const order = personal ? personalOrder : collecting || published ? collectionOrder : batchOrder;
  const currentStep = order.indexOf(active);
  const label = (index: number) => {
    const step = order[index];
    if (personal?.confirmed && !personal.grading && step === 6) return locale === "zh-CN" ? "等待批改" : "Awaiting grading";
    if (personal && step === 6 && (personal.grading === "queued" || personal.grading === "running")) return locale === "zh-CN" ? "批改中" : "Grading";
    if (personal) return personalLabels[index][locale === "zh-CN" ? 0 : 1];
    const custom = order === collectionOrder && collectionLabels[step];
    return custom ? custom[locale === "zh-CN" ? 0 : 1] : t(STEP_KEYS[step as number]);
  };
  const href = (index: number) => {
    const step = order[index];
    if (view?.student) return studentUrl(view.taskId, personalSteps[index]);
    const root = "/tasks/" + encodeURIComponent(taskId ?? "");
    if (step === "code") return root + "/submission-code";
    if (order === collectionOrder && step === 3) return root + "/submissions/upload?mode=student";
    if (collecting && !published && step === 5) return root + "/grading-setup?for=collection";
    return stepHref(taskId, step, location.pathname, location.search, taskQuery.data);
  };
  const navRef = useRef<HTMLElement>(null);
  const currentStepRef = useRef<HTMLLIElement>(null);
  const [requestedStep, setRequestedStep] = useState<number | null>(null);
  // Once the server task is available it is the authority.  Keeping the URL's
  // current step reachable made stale deep links look valid after an upstream
  // replacement had deliberately rewound the workflow.
  const effectiveReachableStep = personal ? (personal.grading || personal.confirmed ? 3 : personal.recognition === "completed" ? 2 : 1) : published ? order.length - 1
    : collecting ? currentStep
    : taskQuery.data
    ? getTaskReachableStep(taskQuery.data)
    : Math.max(currentStep, reachableStep ?? currentStep);

  useLayoutEffect(() => {
    const nav = navRef.current;
    const current = currentStepRef.current;
    if (!nav || !current || nav.scrollWidth <= nav.clientWidth) return;
    const centeredLeft = current.offsetLeft + current.offsetWidth / 2 - nav.clientWidth / 2;
    nav.scrollLeft = Math.max(0, centeredLeft);
  }, [currentStep, locale]);

  return (
    <nav ref={navRef} aria-label={t("newTaskWorkflow")} className="mt-[14px] overflow-x-auto pb-1 [scrollbar-width:none] [&::-webkit-scrollbar]:hidden">
      <ol className="flex w-max min-w-full items-center">
        {order.map((step, index) => {
          const fullLabel = label(index);
          const compactLabel = personal || order === collectionOrder && collectionLabels[step]
            ? fullLabel : COMPACT_ENGLISH_LABELS[step as number];

          return (
            <li
              ref={index === currentStep ? currentStepRef : undefined}
              key={step}
              className={`flex min-w-max items-center ${index < order.length - 1 ? "flex-1" : "shrink-0"}`}
            >
              {!view && blockedFromStep !== undefined && index >= order.indexOf(blockedFromStep) ? (
                <button type="button" title={lockedStepReason} aria-label={fullLabel}
                  onClick={onLockedStepActivate}
                  className="group flex shrink-0 items-center gap-2 rounded-md text-left outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2">
                  <StepMarker index={index} currentStep={currentStep} />
                  <StepLabel compactLabel={compactLabel} fullLabel={fullLabel} isEnglish={locale === "en-US"} className="text-muted-foreground" />
                </button>
              ) : index <= effectiveReachableStep && (personal || taskId || index === 0) ? (
                <Link
                  to={href(index)}
                  state={returnStateStep === undefined || returnStateStep === step ? returnState : undefined}
                  aria-current={index === currentStep ? "step" : undefined}
                  aria-label={fullLabel}
                  title={fullLabel}
                  className="group flex shrink-0 items-center gap-2 rounded-md outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2"
                >
                  <StepMarker index={index} currentStep={currentStep} />
                  <StepLabel
                    compactLabel={compactLabel}
                    fullLabel={fullLabel}
                    isEnglish={locale === "en-US"}
                    className={`transition-colors group-hover:text-primary ${index === currentStep ? "font-semibold text-foreground" : "text-muted-foreground"}`}
                  />
                </Link>
              ) : step === lockedStep && lockedStepReason && onLockedStepActivate ? (
                <button
                  type="button"
                  title={lockedStepReason}
                  aria-label={`${fullLabel}${locale === "zh-CN" ? "：" : ": "}${lockedStepReason}`}
                  onClick={onLockedStepActivate}
                  className="group flex shrink-0 items-center gap-2 rounded-md text-left outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2"
                >
                  <StepMarker index={index} currentStep={currentStep} />
                  <StepLabel
                    compactLabel={compactLabel}
                    fullLabel={fullLabel}
                    isEnglish={locale === "en-US"}
                    className="text-muted-foreground transition-colors group-hover:text-foreground"
                  />
                  <span className="sr-only">{lockedStepReason}</span>
                </button>
              ) : (
                <button
                  type="button"
                  className="flex shrink-0 items-center gap-2 rounded-md text-left outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  aria-label={fullLabel}
                  title={locale === "zh-CN" ? `请先完成“${label(effectiveReachableStep)}”` : `Complete ${label(effectiveReachableStep)} first`}
                  onClick={() => setRequestedStep(index)}
                >
                  <StepMarker index={index} currentStep={currentStep} />
                  <StepLabel
                    compactLabel={compactLabel}
                    fullLabel={fullLabel}
                    isEnglish={locale === "en-US"}
                    className="text-muted-foreground"
                  />
                </button>
              )}
              {index < order.length - 1 ? (
                <span
                  aria-hidden="true"
                  data-step-connector
                  className={`mx-1.5 h-px min-w-2 flex-1 ${index < currentStep ? "bg-accent" : "bg-border"}`}
                />
              ) : null}
            </li>
          );
        })}
      </ol>
      {requestedStep !== null && requestedStep > effectiveReachableStep ? (
        <p role="status" className="mt-2 whitespace-normal text-xs text-muted-foreground">
          {locale === "zh-CN"
            ? `请先完成“${label(effectiveReachableStep)}”，再继续“${label(requestedStep)}”。`
            : `Complete ${label(effectiveReachableStep)} before continuing to ${label(requestedStep)}.`}
          {taskId ? <Link to={href(effectiveReachableStep)} className="ml-2 font-semibold text-primary underline" onClick={() => setRequestedStep(null)}>
            {locale === "zh-CN" ? "前往当前步骤" : "Go to current step"}
          </Link> : null}
        </p>
      ) : null}
    </nav>
  );
}

function StepLabel({
  className,
  compactLabel,
  fullLabel,
  isEnglish,
}: {
  className: string;
  compactLabel: string;
  fullLabel: string;
  isEnglish: boolean;
}) {
  return (
    <span className={`whitespace-nowrap text-[13px] font-medium ${className}`}>
      {isEnglish ? (
        <>
          <span className="xl:hidden">{compactLabel}</span>
          <span className="hidden xl:inline">{fullLabel}</span>
        </>
      ) : (
        fullLabel
      )}
    </span>
  );
}

function stepHref(
  taskId: string | undefined,
  index: number,
  pathname: string,
  search: string,
  task?: Parameters<typeof getTaskReachableStep>[0],
) {
  if (!taskId) return "/tasks/new";
  if (index === 0) {
    if (pathname.endsWith("/edit")) return `${pathname}${search}`;
    const returnTo = `${pathname}${search}`;
    return `/tasks/${encodeURIComponent(taskId)}/edit?returnTo=${encodeURIComponent(returnTo)}`;
  }
  if (index === 5 && canTaskBeRegraded(task?.status)) {
    return `/tasks/${encodeURIComponent(taskId)}/grading-setup`;
  }
  if (index === 5 && task?.status === "error" && task.grading_job_id) {
    return `/tasks/${encodeURIComponent(taskId)}/grading-setup?returnTo=${encodeURIComponent(`/tasks/${taskId}/grading/progress`)}`;
  }
  if (index === 5 && pathname.endsWith("/grading/progress")) return `${pathname}${search}`;
  if (index === 5 && pathname.endsWith("/grading/preflight")) return `${pathname}${search}`;
  if (index === 5 && (task?.status === "grading" || task?.status === "grading_paused" || (task?.status === "error" && task.grading_job_id))) {
    return `/tasks/${encodeURIComponent(taskId)}/grading/progress`;
  }
  return `/tasks/${encodeURIComponent(taskId)}/${STEP_PATHS[index]}`;
}

function StepMarker({ index, currentStep }: { index: number; currentStep: number }) {
  return (
    <span
      className={`inline-flex h-[26px] w-[26px] shrink-0 items-center justify-center rounded-full text-xs font-semibold ${
        index < currentStep
          ? "bg-accent text-white"
          : index === currentStep
            ? "bg-primary text-primary-foreground"
            : "bg-slate-200 text-white dark:bg-slate-600"
      }`}
    >
      {index < currentStep ? <Check aria-hidden="true" size={15} strokeWidth={3} /> : index + 1}
    </span>
  );
}
