import { draftErrorCode, draftMessage } from "@/lib/draftMessages";
import { useI18n } from "@/i18n/I18nProvider";
import { createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from "react";
import { UNSAFE_DataRouterContext, useBlocker } from "react-router-dom";
import { UnsavedChangesDialog } from "@/components/ui/UnsavedChangesDialog";
import { subscribeDraftChanges, writePageDrafts } from "@/lib/pageDraftStore";
import type { PreparedDraft } from "@/hooks/useDraftProtection";
import { isSessionExpired, useSessionExpired } from "@/lib/sessionExpiry";
export interface DraftController {
  id: symbol; scope: string; secret: boolean; active: boolean; dirty: boolean; busy: boolean; loaded: boolean;
  savedAt: number | null; notice: string | null; hasConflict: boolean;
  prepare: () => PreparedDraft; discard: () => void; remove: () => Promise<void>; restore: () => void; keepCurrent: () => void;
}
type Getter = () => DraftController;
type Intent = { run: () => void; cancel: () => void; controllers: DraftController[] };
// The shell and footer outlive individual editors. Keep only the identities
// that took part in this operation, never their draft values or callbacks.
type DraftFailure = { code: string; editors: Map<symbol, string> };
function draftFailure(code: string, editors: DraftController[]): DraftFailure {
  return { code, editors: new Map(editors.map(({ id, scope }) => [id, scope])) };
}
function currentFailure(failure: DraftFailure | null, editors: DraftController[]) {
  return failure && editors.some(({ id, scope }) => failure.editors.get(id) === scope) ? failure.code : null;
}
const noop = () => {};
const LeaveContext = createContext({ locale: "zh-CN", register: (_getter: Getter): (() => void) => noop, changed: noop, request: (run: () => void, _ids?: symbol[]) => run(), discardAndLeave: (run: () => void) => run(), controllers: [] as DraftController[], save: async (_ids?: symbol[]) => {}, saving: false, error: null as string | null });
export function useDraftLeave() { return useContext(LeaveContext); }
// A field save can be far above the page's existing draft resolution controls.
export function focusDraftConflict(scope: string) {
  document.getElementById(`draft-conflict-${scope}`)?.focus();
}
export function LocalizedDraftLeaveProvider({ children }: { children: ReactNode }) {
  const { locale } = useI18n();
  return <DraftLeaveProvider locale={locale}>{children}</DraftLeaveProvider>;
}
export function DraftLeaveProvider({ children, locale = "zh-CN" }: { children: ReactNode; locale?: string }) {
  const expired = useSessionExpired();
  const tx = (zh: string, en: string) => locale === "zh-CN" ? zh : en;
  const registry = useRef(new Map<symbol, Getter>());
  const [, render] = useState(0);
  const [intent, setIntent] = useState<Intent | null>(null);
  const pending = useRef<Intent | null>(null);
  const savingRef = useRef(false);
  const confirmedLeave = useRef(false);
  const [saving, setSaving] = useState(false);
  const [failure, setError] = useState<DraftFailure | null>(null);
  const changed = useCallback(() => render((value) => value + 1), []);
  const all = useCallback(() => [...registry.current.values()].map((get) => get()).filter((item) => item.active), []);
  const register = useCallback((get: Getter) => {
    const id = get().id; registry.current.set(id, get); changed();
    return () => { registry.current.delete(id); changed(); };
  }, [changed]);
  const ask = useCallback((run: () => void, ids?: symbol[], cancel = noop) => {
    if (isSessionExpired()) { run(); return; }
    if (pending.current || savingRef.current) return;
    const controllers = all().filter((controller) => (!ids || ids.includes(controller.id)) && (controller.dirty || controller.busy));
    if (!controllers.length) { run(); return; }
    const next = { run, cancel, controllers }; pending.current = next; setError(null); setIntent(next);
  }, [all]);
  const save = useCallback(async (ids?: symbol[]) => {
    if (savingRef.current) return;
    savingRef.current = true; setSaving(true); setError(null);
    let controllers: DraftController[] = [];
    try {
      controllers = all().filter((item) => !item.secret && (!ids || ids.includes(item.id)) && (Boolean(ids) || item.dirty || item.savedAt !== null));
      if (controllers.some((item) => item.busy)) throw new Error("busy");
      const prepared = controllers.map((item) => item.prepare());
      await writePageDrafts(prepared.map((item) => item.write));
      prepared.forEach((item) => item.commit());
    } catch (error) { setError(draftFailure(draftErrorCode(error), controllers)); throw error; }
    finally { savingRef.current = false; setSaving(false); }
  }, [all]);
  const controllers = all();
  const error = currentFailure(failure, intent?.controllers ?? controllers);
  useEffect(() => {
    const original = pending.current;
    if (!original || savingRef.current || error) return;
    const current = all();
    if (original.controllers.every(item => current.some(now => now.id === item.id && !now.dirty && !now.busy))) {
      pending.current = null; setIntent(null); original.run();
    }
  }, [controllers, error, all]);
  const dirty = controllers.some((item) => item.dirty || item.busy);
  useEffect(() => {
    if (!dirty || expired) return;
    function protect(event: BeforeUnloadEvent) {
      // A durable write can finish before React removes this listener.
      if (isSessionExpired() || !all().some((item) => item.dirty || item.busy)) return;
      event.preventDefault(); event.returnValue = "";
    }
    window.addEventListener("beforeunload", protect);
    return () => window.removeEventListener("beforeunload", protect);
  }, [dirty, expired, all]);
  function finish(leave: boolean) {
    const original = pending.current; if (!original || savingRef.current) return;
    pending.current = null; setIntent(null); setError(null);
    if (leave) { original.controllers.forEach((item) => item.discard()); original.run(); }
    else original.cancel();
  }
  async function saveAndLeave() {
    const original = pending.current; if (!original || savingRef.current) return;
    try {
      const editorChanged = () => original.controllers.some(item => !all().some(now => now.id === item.id && now.scope === item.scope));
      if (editorChanged()) { setError(draftFailure("editorChanged", original.controllers)); return; }
      await save(original.controllers.map((item) => item.id));
      // Set-state commits are asynchronous; defer the check to the next render boundary.
      await new Promise<void>((resolve) => window.setTimeout(resolve, 0));
      if (pending.current !== original) return;
      if (editorChanged()) { setError(draftFailure("editorChanged", original.controllers)); return; }
      if (all().filter((item) => original.controllers.some((originalItem) => originalItem.id === item.id)).some((item) => item.dirty || item.busy)) { setError(draftFailure("changedDuringSave", original.controllers)); return; }
      pending.current = null; setIntent(null); original.run();
    } catch { /* Preserve the original intent and all input for retry. */ }
  }
  useEffect(() => subscribeDraftChanges((event) => {
    if ((event as CustomEvent<{ type: string }>).detail.type !== "clear") return;
    const original = pending.current; pending.current = null; setIntent(null); original?.cancel();
  }), []);
  const routeAsk = useCallback((run: () => void, cancel?: () => void) => ask(run, undefined, cancel), [ask]);
  function discardAndLeave(run: () => void) {
    all().forEach((controller) => controller.discard());
    confirmedLeave.current = true;
    try { run(); } finally { confirmedLeave.current = false; }
  }
  const dataRouter = useContext(UNSAFE_DataRouterContext);
  return <LeaveContext.Provider value={{ locale, register, changed, request: ask, discardAndLeave, controllers, save, saving, error: error ? draftMessage(error, locale) : null }}>
    {dataRouter ? <RouterLeaveGuard shouldBlock={() => !confirmedLeave.current && !isSessionExpired() && all().some((item) => item.dirty || item.busy)} ask={routeAsk} /> : null}
    {children}
    {intent && !expired ? <UnsavedChangesDialog title={tx("有未暂存修改", "Unsaved changes")} description={controllers.some((item) => item.busy) ? tx("正在保存，请稍后。", "Saving changes. Please wait.") : intent.controllers.some((item) => item.secret) ? tx("密码和密钥不能暂存。请保存后离开，或放弃本次输入。", "Passwords and keys cannot be saved as drafts. Save your changes or leave without saving.") : tx("草稿仅保存在此浏览器，暂存不会开始上传、识别或批改。", "Drafts stay in this browser. Saving a draft does not start uploading, recognition or grading.")} stayLabel={tx("继续编辑", "Keep editing")} leaveLabel={tx("不暂存并离开", "Leave without saving")} saveLabel={intent.controllers.some((item) => item.secret) ? undefined : tx("暂存并离开", "Save draft and leave")} savingLabel={tx("正在暂存…", "Saving draft…")} saving={saving || controllers.some((item) => item.busy)} saveError={error ? draftMessage(error, locale) : undefined} onStay={() => finish(false)} onLeave={() => finish(true)} onSave={() => void saveAndLeave()} /> : null}
  </LeaveContext.Provider>;
}
function RouterLeaveGuard({ shouldBlock, ask }: { shouldBlock: () => boolean; ask: (run: () => void, cancel?: () => void) => void }) {
  const blocker = useBlocker(() => shouldBlock());
  const dataRouter = useContext(UNSAFE_DataRouterContext);
  useEffect(() => {
    if (blocker.state !== "blocked" || !dataRouter) return;
    const router = dataRouter.router;
    const entry = [...router.state.blockers.entries()].find(([, current]) => current === blocker);
    // Router state updates synchronously; a render/effect may still hold the
    // previous blocked object after another navigation has already cleared it.
    if (!entry) return;
    const [key] = entry;
    const stillBlocked = () => router.state.blockers.get(key)?.state === "blocked";
    ask(
      () => { if (stillBlocked()) blocker.proceed(); },
      () => { if (stillBlocked()) blocker.reset(); },
    );
  }, [blocker, dataRouter, ask]);
  return null;
}
export function DraftActions({ locale: displayLocale }: { locale?: string }) {
  const { controllers, save, saving, error, locale: currentLocale } = useDraftLeave();
  const locale = displayLocale ?? currentLocale;
  const tx = (zh: string, en: string) => locale === "zh-CN" ? zh : en;
  const [deleteFailure, setDeleteError] = useState<DraftFailure | null>(null);
  const editable = controllers.filter((item) => !item.secret);
  const deleteError = currentFailure(deleteFailure, editable);
  if (!editable.length) return null;
  const dirty = editable.some((item) => item.dirty); const busy = saving || editable.some((item) => item.busy || !item.loaded);
  const savedAt = Math.max(...editable.map((item) => item.savedAt ?? 0));
  return <section aria-label={tx("本地草稿", "Local draft")} className="my-5 w-full rounded-[10px] border bg-card px-4 py-3 text-sm">
    <div className="flex flex-wrap items-center justify-between gap-3">
      <p role="status">{dirty ? tx("有未暂存修改", "Unsaved changes") : savedAt ? `${tx("已暂存", "Draft saved")} · ${new Date(savedAt).toLocaleString(locale)}` : tx("尚未暂存", "No saved draft")}</p>
      <div className="flex flex-wrap gap-2"><button type="button" disabled={busy} onClick={() => void save().catch(() => {})} className="rounded-md bg-primary px-4 py-2 font-semibold text-primary-foreground disabled:opacity-50">{saving ? tx("正在暂存…", "Saving draft…") : tx("暂存", "Save draft")}</button><button type="button" disabled={busy} onClick={() => { if (window.confirm(tx("删除本页已暂存草稿并重置输入？正式业务结果不受影响。", "Delete this page’s saved draft and reset the input? Saved task results will not change."))) { setDeleteError(null); for (const item of editable) void item.remove().catch((failure) => setDeleteError(draftFailure(draftErrorCode(failure), [item]))); } }} className="rounded-md border px-3 py-2">{tx("删除本页草稿", "Delete page draft")}</button></div>
    </div>
    <div className="mt-2 flex flex-wrap items-start gap-x-3 gap-y-1 text-xs text-muted-foreground">
      <p>{tx("仅保存在此浏览器，7 天内可恢复。", "Stored only in this browser and recoverable for 7 days.")}</p>
      <details><summary className="cursor-pointer">{tx("保存说明", "Storage details")}</summary><p className="mt-1 max-w-lg">{tx("退出登录或清理浏览器数据会清除草稿。每页最多 64 MiB，总计 128 MiB、30 份。", "Signing out or clearing browser data removes drafts. Limits: 64 MiB per page, 128 MiB total, and 30 drafts.")}</p></details>
    </div>
    {Array.from(new Set(editable.map(item => item.notice)), notice => notice &&
      <p key={notice} role="status" className="mt-2 text-xs">{draftMessage(notice, locale)}</p>)}
    {editable.filter(item => item.hasConflict).map(item => <div key={item.scope} className="mt-2 flex flex-wrap gap-2">
      <button id={`draft-conflict-${item.scope}`} type="button" onClick={item.keepCurrent} className="rounded border px-3 py-2 text-sm">{tx("保留当前输入", "Keep current input")}</button>
      <button type="button" onClick={item.restore} className="rounded border px-3 py-2 text-sm">{tx("恢复保留的内容", "Restore preserved content")}</button>
    </div>)}
    {error ? <p role="alert" className="mt-2 text-danger">{error}</p> : null}
    {deleteError ? <p role="alert" className="mt-2 text-danger">{draftMessage(deleteError, locale)}</p> : null}
  </section>;
}
