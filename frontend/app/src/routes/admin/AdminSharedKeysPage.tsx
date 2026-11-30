import { useRef, useState, type FormEvent } from "react";
import { useQuery } from "@tanstack/react-query";
import { ArrowDown, ArrowUp } from "lucide-react";
import { loadSharedKeys, changeSharedKeys, type KeyCommand, type KeyPool, type SharedKey } from "@/api/adminSharedKeys";
import { normalizeAPIError } from "@/api/client";
import { Button } from "@/components/ui/Button";
import { Card, SectionHeader } from "@/components/ui/Card";
import { Input } from "@/components/ui/Input";
import { useDraftProtection } from "@/hooks/useDraftProtection";

const dollars = new Intl.NumberFormat("en-US", {
  style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: 9,
});
type Editor = { version: number; row?: SharedKey };

function KeyEditor({ editor, busy, save, cancel }: {
  editor: Editor; busy: boolean; save: (command: KeyCommand, version: number) => Promise<void>; cancel: () => void;
}) {
  const { row } = editor;
  const [label, setLabel] = useState(row?.label ?? "");
  const [limit, setLimit] = useState(row?.limit_cents != null ? (row.limit_cents / 100).toFixed(2) : "");
  const [secret, setSecret] = useState("");
  useDraftProtection({ scope: "admin-shared-key", secret: true, busy, value: { label, limit, secret }, onRestore: cancel });

  async function submit(event: FormEvent) {
    event.preventDefault();
    const values = { label: label.trim(), limit_cents: limit === "" ? null : Math.round(Number(limit) * 100) };
    const command: KeyCommand = row
      ? { action: "edit", id: row.id, ...values, ...(secret && { secret }) }
      : { action: "add", ...values, secret };
    await save(command, editor.version);
  }
  return <Card><h2 className="mb-4 font-semibold">{row ? "编辑共享 Key" : "添加共享 Key"}</h2>
    <form className="grid max-w-xl gap-4" onSubmit={submit}>
      <label className="grid gap-1 text-sm">名称<Input value={label} onChange={e => setLabel(e.target.value)} required maxLength={80} autoFocus /></label>
      <label className="grid gap-1 text-sm">{row ? "替换密钥（留空保留原值）" : "API Key"}<Input type="password" autoComplete="new-password"
        value={secret} onChange={e => setSecret(e.target.value)} required={!row} maxLength={4096} pattern="[!-~]+" /></label>
      <label className="grid gap-1 text-sm">累计费用上限（USD）<Input type="number" min="0" max="1000000" step="0.01" placeholder="留空不限额"
        value={limit} onChange={e => setLimit(e.target.value)} /></label>
      <p className="text-sm text-muted-foreground">达到上限后切换到其他可用 Key。替换密钥会沿用该条目的累计费用。</p>
      <div className="flex gap-2"><Button type="submit" disabled={busy || !label.trim()}>{busy ? "正在保存…" : "保存"}</Button>
        <Button variant="secondary" onClick={cancel} disabled={busy}>取消</Button></div>
    </form></Card>;
}

export function AdminSharedKeysPage() {
  const query = useQuery({ queryKey: ["admin-shared-keys"], queryFn: ({ signal }) => loadSharedKeys(signal),
    refetchOnWindowFocus: false, retry: false });
  const [editor, setEditor] = useState<Editor | null>(null);
  const [pendingDelete, setPendingDelete] = useState<Editor | null>(null);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const writing = useRef(false);
  const pool = query.data;
  async function write(command: KeyCommand, version: number) {
    if (writing.current) return;
    writing.current = true;
    setBusy(true); setError(""); setMessage("");
    try {
      await changeSharedKeys(command, version);
      setEditor(null); setPendingDelete(null); setMessage("配置已保存。");
      await query.refetch();
    } catch (reason) {
      const problem = normalizeAPIError(reason);
      setError(problem.status === 409 ? "配置已变化。请取消当前编辑并刷新列表后重试。"
        : problem.status === 422 ? (problem.payload?.detail === "该密钥已存在。" ? "该密钥已存在。" : "请检查名称、密钥字符和费用上限。")
        : problem.status === 503 ? "服务端暂时无法保存密钥，请检查凭据加密配置。"
        : "无法确认操作结果。请刷新列表核对。");
    } finally { writing.current = false; setBusy(false); }
  }
  function move(pool: KeyPool, index: number, delta: number) {
    const ids = pool.keys.map(row => row.id);
    [ids[index], ids[index + delta]] = [ids[index + delta], ids[index]];
    void write({ action: "reorder", ids }, pool.version);
  }
  const locked = busy || !!editor || !!pendingDelete || query.isFetching || query.isError || pool?.quota_mode !== "weekly_usd";
  return <div className="space-y-5"><SectionHeader title="共享 API 密钥" description="管理正式用户共用的 OpenAI 凭据。已结算费用按平台记录累计，预留金额包含处理中和用量待确认的调用。"
    action={<Button variant="secondary" disabled={busy || query.isFetching || !!editor || !!pendingDelete} onClick={() => { setError(""); setMessage(""); void query.refetch(); }}>刷新列表</Button>} />
    {query.isLoading && <p>正在加载密钥列表…</p>}
    {(error || query.isError) && <p role="alert" className="text-sm text-danger">{error || "密钥列表加载失败，请刷新重试。"}</p>}
    {message && <p role="status" className="text-sm">{message}</p>}
    {pool && <>
      <Card><div className="flex flex-wrap items-center justify-between gap-3">
        <label className="grid gap-2 text-sm font-semibold">调度方式<select className="rounded-md border bg-background p-2 font-normal" value={pool.mode} disabled={locked}
          onChange={e => void write({ action: "mode", mode: e.target.value as KeyPool["mode"] }, pool.version)}>
          <option value="sequential">按顺序使用</option><option value="round_robin">多 Key 轮询</option></select></label>
        <Button disabled={locked} onClick={() => { setError(""); setMessage(""); setEditor({ version: pool.version }); }}>添加 Key</Button>
      </div><p className="mt-3 text-sm text-muted-foreground">{pool.mode === "sequential" ? "优先使用排在前面的可用 Key，余额不足以承接请求时顺延。" : "新请求在可用 Key 间依次分配，同一用户的连续请求也可以使用不同 Key。"}</p>
      {!pool.pool_enabled && <p className="mt-2 text-sm">部署环境中的共享池开关已关闭。</p>}
      {pool.quota_mode !== "weekly_usd" && <p className="mt-2 text-sm">启用美元周额度模式后可管理多把密钥。</p>}</Card>
      {editor && <KeyEditor editor={editor} busy={busy} save={write} cancel={() => setEditor(null)} />}
      {pendingDelete?.row && <Card role="alertdialog" aria-label="确认删除共享 Key"><h2 className="font-semibold">删除「{pendingDelete.row.label}」？</h2>
        <p className="my-3 text-sm">新的请求将无法使用这把 Key，历史费用仍保留在用户账单中。</p>
        <div className="flex gap-2"><Button variant="danger" disabled={busy} onClick={() => void write({ action: "remove", id: pendingDelete.row!.id }, pendingDelete.version)}>确认删除</Button>
          <Button autoFocus variant="secondary" disabled={busy} onClick={() => setPendingDelete(null)}>取消</Button></div></Card>}
      {!pool.keys.length && <Card>尚无共享 Key。添加后即可配置费用上限和调度顺序。</Card>}
      {pool.keys.map((row, index) => <Card key={row.id} aria-label={row.label} role="region">
        <div className="flex flex-wrap items-baseline justify-between gap-2"><h2 className="min-w-0 break-all font-semibold">{index + 1}. {row.label}</h2>
          <span className="text-sm">{!row.enabled ? "已禁用" : row.upstream_exhausted ? "上游额度已耗尽" : row.limit_cents != null && row.spent_usd >= row.limit_cents / 100 ? "已达费用上限"
            : row.limit_cents != null && row.spent_usd + row.held_usd >= row.limit_cents / 100 ? "剩余额度已预留" : "已启用"} · {row.source === "environment" ? "部署环境" : "管理员配置"}</span></div>
        <dl className="my-4 grid gap-3 text-sm sm:grid-cols-3">{[["已结算", dollars.format(row.spent_usd)], ["已预留", dollars.format(row.held_usd)],
          ["累计上限", row.limit_cents == null ? "不限额" : dollars.format(row.limit_cents / 100)]].map(([title, value]) =>
          <div key={title}><dt className="text-muted-foreground">{title}</dt><dd className="mt-1 font-medium tabular-nums">{value}</dd></div>)}</dl>
        <div className="flex flex-wrap gap-2">
          <Button variant="secondary" disabled={locked || index === 0} onClick={() => move(pool, index, -1)}><ArrowUp size={14} />上移</Button>
          <Button variant="secondary" disabled={locked || index === pool.keys.length - 1} onClick={() => move(pool, index, 1)}><ArrowDown size={14} />下移</Button>
          <Button variant="secondary" disabled={locked} onClick={() => { setError(""); setMessage(""); setEditor({ row, version: pool.version }); }}>编辑</Button>
          <Button variant="secondary" disabled={locked} onClick={() => void write({ action: "set_enabled", id: row.id, enabled: !row.enabled }, pool.version)}>{row.enabled ? "禁用" : "解禁"}</Button>
          {row.enabled && row.upstream_exhausted && <Button variant="secondary" disabled={locked} onClick={() => void write({ action: "set_enabled", id: row.id, enabled: true }, pool.version)}>恢复使用</Button>}
          <Button variant="ghost" disabled={locked} onClick={() => setPendingDelete({ row, version: pool.version })}>删除</Button>
        </div></Card>)}
      <p className="text-xs text-muted-foreground">单 Key 费用自管理员首次保存配置起统计，金额仅包含经本平台发出的共享调用。</p>
    </>}
  </div>;
}
