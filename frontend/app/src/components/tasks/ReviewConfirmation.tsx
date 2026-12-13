import { userFacingError } from "@/lib/taskActionGuards";
import { ArrowRight, Check, LoaderCircle, Save } from "lucide-react";
import { useState, type ReactNode } from "react";
import { Link, useNavigate } from "react-router-dom";
import { useGradingIntent } from "@/hooks/useGradingIntent";
import { useStartGrading } from "@/api/hooks/tasks";
import { getAPIErrorCode } from "@/api/client";
import { UnsavedChangesDialog } from "@/components/ui/UnsavedChangesDialog";
import { cn } from "@/lib/cn";
import type { ReviewBlocker } from "@/lib/reviewConfirmation";
import { useI18n } from "@/i18n/I18nProvider";

export const reviewActionClass = "inline-flex h-10 shrink-0 items-center justify-center gap-2 rounded-lg border px-4 text-sm font-semibold outline-none hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50";
type ReviewNavigationAction = { href?: string; label: string; onClick?: () => void; disabled?: boolean; busy?: boolean; id?: string };

/** The three review stages share one action order and one set of control styles. */
export function ReviewStageActions({ confirmation, back, next, note, leftAction, children, className }: {
  confirmation?: ReactNode;
  back: ReviewNavigationAction;
  next: ReviewNavigationAction & { pending?: ReviewBlocker[] };
  note?: ReactNode;
  leftAction?: ReactNode;
  children?: ReactNode;
  className?: string;
}) {
  return <footer className={cn("mt-4 rounded-[10px] border bg-card px-4 py-3 xl:px-5", className)}>
    <div className="flex flex-col gap-3 xl:flex-row xl:items-center xl:justify-between">
      {note || leftAction ? <div className="flex min-w-0 items-center gap-4" data-review-stage-note>
        {note ? <p className="text-xs leading-5 text-muted-foreground">{note}</p> : null}{leftAction}
      </div> : null}
      <div className="flex w-full flex-col gap-2 sm:w-auto sm:flex-row sm:flex-wrap sm:justify-end xl:ml-auto" data-review-stage-actions>
        {confirmation}
        <ReviewNavigationButton action={back} />
        <ReviewNextButton action={next} />
      </div>
    </div>
    {children}
  </footer>;
}

export function focusReviewLocation(id: string) {
  const target = document.getElementById(id);
  if (!target) return false;
  const focusTarget = target.matches(":disabled") ? target.parentElement ?? target : target;
  if (!focusTarget.hasAttribute("tabindex")) focusTarget.tabIndex = -1;
  focusTarget.focus({ preventScroll: true });
  const heading = target.querySelector("h2, h3, h4, legend");
  (heading ?? target).scrollIntoView({ block: "center" });
  return true;
}

function ReviewNextButton({ action }: { action: ReviewNavigationAction & { pending?: ReviewBlocker[] } }) {
  const [open, setOpen] = useState(false);
  const { locale } = useI18n();
  const pending = action.pending?.length ? action.pending : undefined;
  if (open && !pending) setOpen(false);
  return <>
    <ReviewNavigationButton action={action} primary onExplain={pending ? () => setOpen(true) : undefined} />
    {open && pending && <ReviewBlockDialog locale={locale} issues={pending} pending onClose={() => setOpen(false)} />}
  </>;
}

function ReviewNavigationButton({ action, primary = false, onExplain }: {
  action: ReviewNavigationAction; primary?: boolean; onExplain?: () => void;
}) {
  const className = cn(reviewActionClass, primary
    ? "border-primary bg-primary text-primary-foreground hover:bg-primary/90"
    : "bg-card text-foreground");
  const content = <>{action.label}{primary ? action.busy || onExplain
    ? <LoaderCircle className="h-4 w-4 animate-spin" aria-hidden="true" />
    : <ArrowRight className="h-4 w-4" aria-hidden="true" /> : null}</>;
  if (action.href && !onExplain && !action.disabled && !action.busy && !action.onClick) {
    return <Link id={action.id} to={action.href} className={className}>{content}</Link>;
  }
  return <button id={action.id} type="button" className={className} aria-haspopup={onExplain ? "dialog" : undefined}
    disabled={!onExplain && (action.disabled || action.busy)} onClick={onExplain ?? action.onClick}>{content}</button>;
}
export function ReviewSaveButton({ locale, dirty, pending, disabled, onClick, confirmIdentity = false }: {
  locale: string; dirty: boolean; pending: boolean; disabled: boolean; onClick: () => void; confirmIdentity?: boolean;
}) {
  if (!dirty && !pending) return null;
  const zh = locale === "zh-CN";
  const label = confirmIdentity ? (zh ? "保存并确认身份" : "Save and confirm identity") : (zh ? "保存" : "Save");
  const busyLabel = confirmIdentity ? (zh ? "正在保存并确认身份…" : "Saving and confirming identity…") : (zh ? "正在保存…" : "Saving…");
  return <button type="button" onClick={onClick} disabled={disabled || pending} aria-busy={pending}
    className={cn("inline-flex min-h-9 shrink-0 items-center justify-center gap-2 rounded-[7px] bg-primary px-4 text-sm font-semibold text-primary-foreground outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2",
      pending ? "cursor-wait" : "hover:opacity-90 disabled:opacity-50")}>
    {pending ? <LoaderCircle aria-hidden="true" className="h-4 w-4 animate-spin" /> : <Save aria-hidden="true" className="h-4 w-4" />}
    <span aria-live="polite">{pending ? busyLabel : label}</span>
  </button>;
}

export function ReviewConfirmButton({ locale, confirmed = false, resolved = false, blocked = false, busy = false, disabled = false, compact = false, all = false, onClick, title }: {
  locale: string; confirmed?: boolean; resolved?: boolean; blocked?: boolean; busy?: boolean; disabled?: boolean; compact?: boolean; all?: boolean; onClick: () => void; title?: string;
}) {
  const zh = locale === "zh-CN";
  const done = confirmed || resolved;
  const label = busy ? (zh ? "确认中" : "Confirming") : confirmed ? (zh ? "已确认" : "Confirmed") : resolved ? (zh ? "已处理" : "Resolved") : all ? (zh ? "全部确认" : "Confirm all") : (zh ? "待确认" : "Confirm review");
  return <button type="button" onClick={onClick} disabled={disabled || busy || done} aria-busy={busy} title={title} aria-label={title ? `${title} · ${label}` : label} className={cn(reviewActionClass, compact && "h-7 rounded-full px-3 text-xs", done ? "border-emerald-200 bg-emerald-100 text-emerald-800 disabled:opacity-100 dark:bg-emerald-950/40 dark:text-emerald-200" : blocked ? "border-red-200 bg-red-50 text-red-700" : "border-emerald-200 bg-emerald-50 text-emerald-800 hover:bg-emerald-100 dark:bg-emerald-950/40 dark:text-emerald-200")}>
    {busy ? <LoaderCircle className="h-4 w-4 animate-spin" aria-hidden="true" /> : <Check className="h-4 w-4" aria-hidden="true" />}<span aria-live="polite">{label}</span>
  </button>;
}
export function ReviewBlockDialog({ locale, issues, pending = false, onClose }: { locale: string; issues: ReviewBlocker[]; pending?: boolean; onClose: () => void }) {
  const navigate = useNavigate();
  if (!issues.length) return null;
  const zh = locale === "zh-CN";
  function locate(item: ReviewBlocker) {
    onClose();
    const id = pending && decodeURIComponent(item.href.split("#")[1] ?? "");
    if (id && document.getElementById(id)) {
      window.requestAnimationFrame(() => focusReviewLocation(id));
    } else {
      navigate(item.href);
    }
  }
  return <UnsavedChangesDialog title={pending ? (zh ? "暂时无法进入下一步" : "This step is still in progress")
    : (zh ? "请先处理关键问题" : "Resolve required items first")}
    description={pending ? (zh ? "以下项目处理完成后即可继续。点击项目可查看对应位置。" : "You can continue when the items below are ready. Select an item to go to it.")
      : (zh ? "请在对应位置补全或修正关键问题后继续。" : "Correct the required items at the linked locations, then continue.")}
    stayLabel={zh ? "返回" : "Back"} leaveLabel={pending ? (zh ? "查看处理位置" : "Go to item") : (zh ? "前往问题位置" : "Go to issue")}
    onStay={onClose} onLeave={() => locate(issues[0])}>
    <ul className="mt-3 max-h-64 space-y-2 overflow-auto text-sm">{issues.map((item, index) => <li key={`${item.href}-${index}`}>
      <Link className="text-primary underline underline-offset-2" to={item.href} onClick={event => {
        if (!pending) { onClose(); return; }
        if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        locate(item);
      }}>{item.label}</Link></li>)}</ul>
  </UnsavedChangesDialog>;
}
export function RetryFailedGrading({ taskId, jobId, revision, locale, paused = false }: { taskId: string; jobId?: string | null; revision: number; locale: string; paused?: boolean }) {
  const retry = useStartGrading([taskId, jobId]);
  const intent = useGradingIntent();
  const navigate = useNavigate();
  const zh = locale === "zh-CN";
  async function retryMissing() {
    try {
      const data = await intent.execute(revision, request => retry.mutateAsync({
        taskId, ...request, retryScope: "failed_only",
      }), JSON.stringify([taskId, jobId, revision, "failed_only"]));
      if (data?.status === "started" || data?.status === "already_running") navigate(`/tasks/${taskId}/grading/progress`);
    } catch {
      // The mutation error is displayed beside the button.
    }
  }
  return <div className="space-y-2"><button type="button" className={reviewActionClass} disabled={retry.isPending} onClick={() => void retryMissing()}>{retry.isPending ? (zh ? "正在启动" : "Starting") : paused ? (zh ? "继续未完成批改" : "Resume incomplete grading") : (zh ? "仅重试失败项" : "Retry failed items")}</button>
    <p className="text-xs text-muted-foreground">{paused ? (zh ? "仅继续未完成的模型批改并使用模型额度；已保存的有效评分、教师分数和评语保留。也可在复核队列中人工补齐并保存。" : "Uses model quota only for unfinished grading. Saved valid grades and teacher edits are retained. You can also complete and save items manually in the review queue.") : (zh ? "仅重新批改缺少有效分数的题次并使用模型额度；成功结果、教师分数和评语保留。若仍失败，请手动给分并保存。" : "Uses model quota only for results without valid scores. Successful results and teacher scores/comments are retained. If retry still fails, enter and save a score.")}</p>
    {retry.isError ? <p role="alert" className="text-sm text-red-700">{getAPIErrorCode(retry.error) === "grading_inputs_changed" ? (zh ? "题目、作答或模型配置已改变。请返回批改设置核对后启动新的批改。" : "Questions, answers or model configuration changed. Review grading setup before starting a new run.") : getAPIErrorCode(retry.error) === "grading_retry_unavailable" ? (zh ? "当前没有可重试的失败批改，请刷新页面。" : "No failed grading run is available. Refresh the page.") : userFacingError(retry.error, locale)}</p> : null}</div>;
}
