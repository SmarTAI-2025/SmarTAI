import { useDraftProtection } from "@/hooks/useDraftProtection";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useSearchParams } from "react-router-dom";
import { adminListUsers } from "@/api/admin";
import { businessConfigQueryKey, formatSharedUsd, getBusinessConfig, saveBusinessConfig, type BusinessConfiguration, type BusinessConfigKey, type BusinessConfigUpdate } from "@/api/adminBusinessConfig";
import { sharedQuotaPeriod, sharedQuotaPeriods } from "@/lib/sharedQuota";
import { normalizeAPIError } from "@/api/client";
import { Button } from "@/components/ui/Button";
import { accountDescription } from "./adminUserLabels";
import { Card, SectionHeader } from "@/components/ui/Card";

const labels: Record<BusinessConfigKey, string> = {
  shared_pool_valid_through: "共享额度有效至（UTC+8，含当天）",
  shared_pool_weekly_limit_cents: "每人共享额度（美元）",
  shared_pool_quota_period: "额度重置周期",
  history_query_llm_daily_limit: "任务 Ask 每日模型调用次数",
  registration_invite_mode: "注册邀请码（教师和学生同步生效）",
  allowed_email_domains: "允许注册的邮箱域名",
  email_verification_expiry_seconds: "验证与重置链接有效期（秒）",
  email_verification_resend_seconds: "重发冷却（秒）",
  email_verification_hourly_email_limit: "每邮箱每小时上限",
  email_verification_hourly_ip_limit: "每 IP 每小时上限",
  unfinished_source_quota_bytes: "任务原件配额（字节）",
  knowledge_storage_quota_bytes: "个人知识资料配额（字节）",
};
const sources = { user_override: "该用户覆盖", global_override: "全局覆盖", settings: "部署设置", default: "代码默认" };
const sharedKeys: BusinessConfigKey[] = ["shared_pool_weekly_limit_cents", "shared_pool_quota_period", "shared_pool_valid_through"];
const storageKeys: BusinessConfigKey[] = ["unfinished_source_quota_bytes", "knowledge_storage_quota_bytes"];
const groups: Array<{ title: string; hint: string; keys: BusinessConfigKey[] }> = [
  { title: "注册规则", hint: "关闭邀请码后仍需验证学校邮箱。已发送的验证链接按验证时的设置检查，已有账号不受影响。", keys: ["registration_invite_mode", "allowed_email_domains"] },
  { title: "邮件发送限制", hint: "注册、重发与找回密码使用相同设置。保存后按新限制检查后续请求，沿用已有计数。有效期仅适用于新签发的链接。", keys: ["email_verification_expiry_seconds", "email_verification_resend_seconds", "email_verification_hourly_email_limit", "email_verification_hourly_ip_limit"] },
  { title: "用户存储配额", hint: "两项配额分别按账户累计。单次上传的大小限制见教师上传页面。512 MiB = 536870912 字节。0 表示禁止新增占用；降低配额不删除已有数据，超过额度时仍可释放空间。", keys: storageKeys },
];
function inputValue(key: string, value: string | number) { return String(key === "shared_pool_weekly_limit_cents" ? Number(value) / 100 : value); }
type Draft = Partial<Record<BusinessConfigKey, { inherit: boolean; text: string }>>;
function initialDraft(config: BusinessConfiguration): Draft {
  return Object.fromEntries(Object.entries(config.fields).map(([key, field]) => [key, { inherit: field.override === null, text: inputValue(key, field.override ?? field.effective) }]));
}
function displayValue(key: BusinessConfigKey, value: string | number) {
  if (key === "registration_invite_mode") return value === "open" ? "无需邀请码" : "需要一次性邀请码";
  if (key === "shared_pool_quota_period") return `${sharedQuotaPeriod(value).resetZh} 重置`;
  if (key === "shared_pool_valid_through") return value || "长期有效";
  if (key === "allowed_email_domains") return value === "" ? "全部拒绝" : value === "*" ? "允许全部域名" : String(value);
  if (key === "shared_pool_weekly_limit_cents") return `$${(Number(value) / 100).toFixed(2)}`;
  if (value === -1) return "无限制";
  return storageKeys.includes(key) ? `${Number(value).toLocaleString()} 字节（${(Number(value) / 1048576).toLocaleString(undefined, { maximumFractionDigits: 2 })} MiB）` : String(value);
}

export function ConfigEditor({ initial, reload, onDirty, sharedOnly = false }: { sharedOnly?: boolean; initial: BusinessConfiguration; reload: () => Promise<BusinessConfiguration>; onDirty?: (dirty: boolean) => void }) {
  const queryClient = useQueryClient();
  const [snapshot, setSnapshot] = useState(initial);
  const [draft, setDraft] = useState<Draft>(() => initialDraft(initial));
  const [reason, setReason] = useState("");
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  const [conflict, setConflict] = useState(false);
  const active = useRef(false);
  const retry = useRef<{ serialized: string; key: string } | null>(null);
  const userScope = snapshot.scope === "user";
  const inheritanceLabel = userScope ? "继承全局默认值" : "继承系统默认值";
  const changedKeys = (Object.keys(snapshot.fields) as BusinessConfigKey[]).filter(key => {
    if (sharedOnly && !sharedKeys.includes(key)) return false;
    const field = snapshot.fields[key]!, item = draft[key]!;
    return item.inherit ? field.override !== null : field.override === null || item.text !== inputValue(key, field.override);
  });
  const dirty = changedKeys.length > 0;
  const hasNewerSnapshot = initial.version > snapshot.version || initial.global_version > snapshot.global_version;
  const effectiveSnapshot = hasNewerSnapshot ? initial : snapshot;
  const localDraft = useDraftProtection({ scope: `admin-config:${sharedOnly ? "shared-only" : snapshot.scope}:${snapshot.owner_id ?? "global"}`, value: { draft, reason }, baseline: { draft: initialDraft(snapshot), reason: "" }, version: JSON.stringify([snapshot.version, snapshot.global_version]), busy, onRestore: restored => { setDraft({ ...initialDraft(snapshot), ...restored.draft }); setReason(restored.reason); } });
  useEffect(() => { onDirty?.(dirty || busy); return () => onDirty?.(false); }, [dirty, busy, onDirty]);
  useEffect(() => {
    if (!hasNewerSnapshot || dirty || busy || !localDraft.loaded || localDraft.conflict) return;
    setSnapshot(initial);
    setDraft(initialDraft(initial));
    setConflict(false);
  }, [initial, hasNewerSnapshot, dirty, busy, localDraft.loaded, localDraft.conflict]);

  function change(key: BusinessConfigKey, value: { inherit: boolean; text: string }) {
    setDraft(previous => ({ ...previous, [key]: value })); setMessage("");
  }
  async function submit(event: FormEvent) {
    event.preventDefault(); if (active.current || !dirty || conflict || hasNewerSnapshot || localDraft.conflict) return;
    setError(""); setMessage("");
    if (!reason.trim()) { setError("请填写修改原因。"); return; }
    const changes: BusinessConfigUpdate["changes"] = {};
    for (const key of changedKeys) {
      const item = draft[key]!, bounds = snapshot.fields[key]!.bounds;
      if (item.inherit) changes[key] = null;
      else if (key === "registration_invite_mode" || key === "allowed_email_domains" || key === "shared_pool_valid_through" || key === "shared_pool_quota_period") changes[key] = item.text;
      else if (key === "shared_pool_weekly_limit_cents") {
        const cents = Math.round(Number(item.text) * 100);
        if (!/^\d+(?:\.\d{1,2})?$/.test(item.text) || !Number.isSafeInteger(cents) || (bounds && (cents < bounds[0] || cents > bounds[1]))) {
          setError("每人额度须为允许范围内的美元数，最多两位小数。"); return;
        }
        changes[key] = cents;
      } else {
        const number = Number(item.text);
        if (!/^-?\d+$/.test(item.text) || !Number.isSafeInteger(number) || (bounds && (number < bounds[0] || number > bounds[1]))) {
          setError(`${labels[key]}须为 ${bounds?.[0]}–${bounds?.[1]} 之间的整数；恢复继承请使用按钮。`); return;
        }
        changes[key] = number;
      }
    }
    const input: BusinessConfigUpdate = { expected_version: snapshot.version, changes, reason: reason.trim(), ...(userScope ? { expected_global_version: snapshot.global_version } : {}) };
    const serialized = JSON.stringify(input);
    if (retry.current?.serialized !== serialized) retry.current = { serialized, key: crypto.randomUUID() };
    active.current = true; setBusy(true);
    try {
      const ownerId = snapshot.owner_id ?? undefined;
      const result = await saveBusinessConfig(input, retry.current.key, ownerId);
      const queryKey = businessConfigQueryKey(ownerId);
      await queryClient.cancelQueries({ queryKey, exact: true });
      queryClient.setQueryData<BusinessConfiguration>(queryKey, current =>
        current && (current.version > result.version || current.global_version > result.global_version) ? current : result
      );
      // Refresh inherited user values and reconcile even a replayed response
      // with any configuration saved by another administrator in the meantime.
      void queryClient.invalidateQueries({ queryKey });
      if (!localDraft.isCurrent() || !await localDraft.clear({ draft, reason }) || !localDraft.isCurrent()) return;
      setSnapshot(result); setDraft(initialDraft(result)); setReason(""); retry.current = null;
      setMessage("配置已保存，后续请求使用新设置。");
    } catch (failure) {
      const status = normalizeAPIError(failure).status;
      if (status === 409) { setConflict(true); setError("配置发生冲突，可能已被其他管理员修改。请放弃更改并载入最新配置，核对后重新保存。"); }
      else if (status === 422) setError("配置值无效。请检查域名、日期与数字范围。域名可填根域名或 edu，* 必须单独使用。");
      else if (status === 403 || status === 401) setError("管理员权限已变化，请重新登录核对。");
      else setError("暂时无法确认是否保存。当前修改已保留，再次保存会安全复用本次请求。");
    } finally { active.current = false; setBusy(false); }
  }
  async function refresh() {
    if (active.current) return;
    active.current = true; setBusy(true); setError(""); setMessage("");
    try { const result = await reload(); localDraft.resetWorking({ draft: initialDraft(result), reason: "" }); setSnapshot(result); setDraft(initialDraft(result)); setReason(""); setConflict(false); retry.current = null; }
    catch { setError("重新载入失败，当前修改仍保留，请重试。"); }
    finally { active.current = false; setBusy(false); }
  }
  const modelGroup = snapshot.shared_quota_applicable === false ? {
    title: "任务 Ask 日额度", hint: "Demo 临时账号使用全平台共用的 Demo 日额度，无法单独设置共享 API 费用限额。",
    keys: ["history_query_llm_daily_limit"] as BusinessConfigKey[],
  } : { title: "共享模型额度", hint: "每人独立计算用量，已开放模型共用这笔额度。调整周期后，按新周期内已有用量计算余额。截止日当天有效，留空长期有效。", keys: [...sharedKeys, "history_query_llm_daily_limit"] as BusinessConfigKey[] };
  const visibleGroups = sharedOnly ? [{ ...modelGroup, keys: sharedKeys }] : userScope ? [{ ...groups[2], title: "该用户的存储覆盖" }, modelGroup] : [...groups.slice(0, 3), modelGroup];
  const sharedUsage = effectiveSnapshot.model_usage?.shared_weekly;
  return <form onSubmit={event => void submit(event)} className="space-y-5" aria-label={userScope ? "用户配额表单" : "全局配置表单"}>
    {visibleGroups.map(group => <Card key={group.title} id={!userScope ? ({ "注册规则": "registration-rules", "邮件发送限制": "mail-limits", "用户存储配额": "default-quotas", "模型日额度": "model-limits", "共享模型额度": "model-limits" } as Record<string, string>)[group.title] : undefined} className="scroll-mt-6 space-y-5">
      <div><h2 className="text-lg font-semibold">{group.title}</h2><p className="mt-2 text-sm text-muted-foreground">{group.hint}</p></div>
      {group.keys.filter(key => snapshot.fields[key]).map(key => {
        const field = snapshot.fields[key]!, effective = effectiveSnapshot.fields[key] ?? field, item = draft[key]!;
        const usage = effectiveSnapshot.usage?.[key];
        const isChoice = key === "shared_pool_quota_period" || key === "registration_invite_mode";
        const isAmount = key === "shared_pool_weekly_limit_cents";
        const isDate = key === "shared_pool_valid_through";
        const resetPending = item.inherit && field.override !== null;
        const inputClass = "h-10 w-full rounded-md border bg-background px-3 font-normal disabled:bg-muted";
        return <div key={key} className="space-y-2 border-t pt-4">
          <label className="grid gap-2 text-sm font-medium"><span>{labels[key]}</span>
            {isChoice ? <select className={inputClass} value={item.inherit ? "" : item.text} disabled={busy}
              onChange={e => change(key, { inherit: e.target.value === "", text: e.target.value || inputValue(key, field.effective) })}>
              <option value="">{inheritanceLabel}</option>
              {key === "registration_invite_mode"
                ? <><option value="required">需要一次性邀请码</option><option value="open">无需邀请码</option></>
                : Object.entries(sharedQuotaPeriods).map(([period, rule]) => <option key={period} value={period}>{rule.resetZh} 重置</option>)}
            </select> : <input type={isDate ? "date" : "text"} className={inputClass}
              value={resetPending ? "" : item.text} placeholder={resetPending ? `保存后${inheritanceLabel}` : undefined}
              disabled={busy} inputMode={isDate || key === "allowed_email_domains" ? undefined : isAmount ? "decimal" : "numeric"}
              maxLength={key === "allowed_email_domains" ? 4096 : 16}
              onChange={e => change(key, { inherit: false, text: e.target.value })} />}
          </label>
          <p className="break-words text-sm text-muted-foreground">当前生效：{displayValue(key, effective.effective)} · 来源：{sources[effective.source]}</p>
          {usage && <p className="text-sm">已占用 {usage.used_bytes.toLocaleString()} 字节（含预留 {usage.reserved_bytes.toLocaleString()} 字节）{usage.used_bytes > usage.limit_bytes ? "，已超过当前配额，新增占用将被拒绝。" : "。"}</p>}
          {field.bounds && <p className="text-xs text-muted-foreground">允许范围：{inputValue(key, field.bounds[0])}–{inputValue(key, field.bounds[1])}。{isAmount && "0 表示停用此额度。"}</p>}
          {!isChoice && <div className="flex flex-wrap items-center gap-2">
            <Button disabled={busy} variant="secondary" onClick={() => change(key, { inherit: !item.inherit, text: inputValue(key, field.effective) })}>{item.inherit ? "固定当前值" : "恢复继承"}</Button>
            <span className="text-xs text-muted-foreground">{resetPending ? `保存后${inheritanceLabel}` : item.inherit ? "直接编辑即可设置覆盖值" : "保存后使用此覆盖值"}</span>
          </div>}
          {key === "allowed_email_domains" && <div className="space-y-1 text-xs text-muted-foreground"><p>多个后缀用英文逗号分隔，例如 edu.cn,edu,edu.my。edu 覆盖以 .edu 结尾的域名。example.edu 同时允许 @example.edu、@mail.example.edu；拒绝 @badexample.edu 和 @example.edu.evil。</p><p>空字符串明确表示全部拒绝；单独 * 表示全部允许。恢复继承请使用按钮。域名修改不封禁已有账号，后台管理域名后找回密码独立于注册域名。</p></div>}
        </div>;
      })}
      {group.title === "邮件发送限制" && <p className="text-xs text-muted-foreground">管理员协助找回密码也使用这些设置。</p>}
    </Card>)}
    {sharedUsage && <Card className="text-sm space-y-2"><h2 className="font-semibold">当前周期共享用量</h2><p>已用 ${formatSharedUsd(sharedUsage.spent_usd)}{sharedUsage.available && ` / $${sharedUsage.limit_usd.toFixed(2)}`}；待结算预留 ${formatSharedUsd(sharedUsage.reserved_usd)}。</p>{(sharedUsage.remaining_usd ?? 0) < 0 && <p>当前周期结算余额 {formatSharedUsd(sharedUsage.remaining_usd!)} 美元</p>}<p>下次重置：{sharedUsage.resets_at}</p></Card>}
    <Card className="sticky bottom-0 z-10 space-y-3 shadow-md">
      <label className="grid gap-2 text-sm">修改原因<input className="h-10 rounded-md border bg-background px-3" maxLength={80} value={reason} disabled={busy} onChange={e => setReason(e.target.value)} placeholder="填写本次调整原因，记录到审计日志" /></label>
      {dirty && <p role="status" className="text-sm text-amber-700">有未保存的修改。</p>}
      {message && <p role="status" className="text-sm">{message}</p>}
      {error && <p role="alert" className="text-sm text-danger">{error}</p>}
      {dirty && hasNewerSnapshot && !conflict && <p role="alert" className="text-sm text-danger">生效配置已更新。请核对最新值后重新编辑，当前草稿仍保留。</p>}
      <div className="flex flex-wrap gap-2"><Button type="submit" disabled={!dirty || busy || conflict || hasNewerSnapshot || Boolean(localDraft.conflict) || !reason.trim()}>{busy ? "处理中…" : userScope ? "保存用户配额" : "保存全局配置"}</Button><Button variant="secondary" disabled={busy} onClick={() => localDraft.requestLeave(() => void refresh())}>{dirty || conflict ? "放弃更改并载入最新" : "刷新配置"}</Button></div>
    </Card>
  </form>;
}

export function AdminBusinessConfigPage() {
  const [params] = useSearchParams();
  const requestedOwner = params.get("userId") ?? params.get("user") ?? "";
  const positionedOwner = useRef("");
  const [ownerId, setOwnerId] = useState(params.get("userId") ?? params.get("user") ?? "");
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const [userDirty, setUserDirty] = useState(false);
  const global = useQuery({ queryKey: businessConfigQueryKey(), queryFn: ({ signal }) => getBusinessConfig(undefined, signal), gcTime: 0, retry: false });
  const userConfig = useQuery({ queryKey: businessConfigQueryKey(ownerId), queryFn: ({ signal }) => getBusinessConfig(ownerId, signal), enabled: !!ownerId, gcTime: 0, retry: false });
  useEffect(() => { setOwnerId(requestedOwner); }, [requestedOwner]);
  useEffect(() => {
    if (!requestedOwner) { positionedOwner.current = ""; return; }
    if (!global.isPending && !userConfig.isPending && positionedOwner.current !== requestedOwner) {
      document.getElementById("user-quotas")?.scrollIntoView?.({ block: "start" });
      positionedOwner.current = requestedOwner;
    }
  }, [requestedOwner, global.isPending, userConfig.isPending]);
  const users = useQuery({ queryKey: ["admin-business-config-users", query], queryFn: () => adminListUsers({ search: query || undefined, page: 1, page_size: 25 }), retry: false });
  const items = Array.isArray(users.data) ? users.data : users.data?.items ?? [];
  return <div className="max-w-4xl space-y-6">
    <SectionHeader title="业务配置管理" description="调整注册、邮件、存储和模型额度规则。优先使用用户覆盖，其次全局覆盖，最后继承部署设置或代码默认值。" />
    <nav aria-label="配置项目" className="flex flex-wrap gap-2 text-sm">{[["registration-rules", "注册规则"], ["mail-limits", "邮件限制"], ["default-quotas", "存储配额"], ["model-limits", "模型额度"], ["user-quotas", "单用户配额"]].map(([id, label]) => <a key={id} href={`#${id}`} className="rounded-md border bg-card px-3 py-2 text-primary">{label}</a>)}</nav>

    {global.data ? <ConfigEditor initial={global.data} reload={async () => { const result = await global.refetch({ throwOnError: true }); return result.data!; }} /> : global.isPending ? <p role="status">正在载入全局配置…</p> : <Card role="alert">配置加载失败。<Button onClick={() => void global.refetch()}>重试</Button></Card>}
    <section id="user-quotas" aria-label="单独用户配额" className="scroll-mt-6 space-y-4">
      <Card className="space-y-4"><h2 className="text-lg font-semibold">为单个用户设置配额</h2><p className="text-sm text-muted-foreground">只覆盖此用户选中的存储或模型上限；留在继承状态的项目会随全局配置更新。</p>
        <form onSubmit={e => { e.preventDefault(); setQuery(search.trim()); }} className="flex flex-wrap items-end gap-2"><label className="grid flex-1 gap-2 text-sm">搜索用户名或邮箱<input className="h-10 rounded-md border bg-background px-3" value={search} maxLength={128} onChange={e => setSearch(e.target.value)} /></label><Button type="submit">搜索</Button></form>
        {users.isPending ? <p role="status">用户加载中…</p> : users.isError ? <p role="alert">用户加载失败。<Button onClick={() => void users.refetch()}>重试用户列表</Button></p> : <label className="grid gap-2 text-sm">选择用户<select className="h-10 w-full rounded-md border bg-background px-3" value={ownerId} disabled={userDirty} onChange={e => setOwnerId(e.target.value)}><option value="">请选择用户</option>{ownerId && !items.some(u => u.id === ownerId) && <option value={ownerId}>已选用户：{ownerId}</option>}{items.map(u => <option key={u.id} value={u.id}>{u.username} · {accountDescription(u)}</option>)}</select></label>}
        {!users.isPending && !users.isError && !items.length && <p className="text-sm">没有匹配的用户。</p>}
        {users.data && !Array.isArray(users.data) && users.data.has_next && <p className="text-xs text-muted-foreground">仅列出前 25 项，请输入更精确的用户名或邮箱。</p>}
        {userDirty && <p className="text-sm text-amber-700">请先保存或放弃此用户的修改，再选择其他用户。</p>}
      </Card>
      {ownerId && (userConfig.data ? <ConfigEditor key={ownerId} initial={userConfig.data} onDirty={setUserDirty} reload={async () => { const result = await userConfig.refetch({ throwOnError: true }); return result.data!; }} /> : userConfig.isPending ? <p role="status">正在载入用户配额…</p> : <Card role="alert">用户配额加载失败，账号可能已销户。<Button onClick={() => void userConfig.refetch()}>重试用户配额</Button></Card>)}
    </section>
    {global.data?.read_only && <Card className="space-y-2 text-sm text-muted-foreground"><h2 className="font-semibold text-foreground">模型额度计量说明</h2><p>{global.data.read_only.model_quota_note}</p></Card>}
  </div>;
}
