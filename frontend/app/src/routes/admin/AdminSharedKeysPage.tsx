import { useRef, useState, type FormEvent } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowDown, ArrowUp } from "lucide-react";
import { loadSharedKeys, changeSharedKeys, type KeyCommand, type KeyPool, type SharedKey, type Connection, type PlatformModel, type PublishedModel } from "@/api/adminSharedKeys";
import { ConnectionForm, ModelForm } from "./SharedModelForms";
import { ModelOrderEditor, SharedModelRouting } from "./SharedModelRouting";
import { normalizeAPIError } from "@/api/client";
import { Button } from "@/components/ui/Button";
import { Card, SectionHeader } from "@/components/ui/Card";
import { Input } from "@/components/ui/Input";
import { useDraftProtection } from "@/hooks/useDraftProtection";

const dollars = new Intl.NumberFormat("en-US", {
  style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: 9,
});
type Editor = { version: number; row?: SharedKey; connection?: Connection; kind?: "connection" | "model" | "removeConnection" | "modelOrder" | "copy" | "reset"; model?: PlatformModel; publicModel?: PublishedModel };

function KeyEditor({ editor, busy, save, cancel, demo, connections }: {
  editor: Editor; busy: boolean; save: (command: KeyCommand, version: number) => Promise<void>; cancel: () => void; demo: boolean;
  connections: Connection[];
}) {
  const { row } = editor;
  const [label, setLabel] = useState(row?.label ?? "");
  const [limit, setLimit] = useState(row?.limit_cents != null ? (row.limit_cents / 100).toFixed(2) : "");
  const [secret, setSecret] = useState("");
  const [destination, setDestination] = useState(row?.connection_id ?? "");
  const moving = demo && !!row && destination !== row.connection_id;
  useDraftProtection({ scope: "admin-shared-key", secret: true, busy, value: { label, limit, secret, destination }, onRestore: cancel });

  async function submit(event: FormEvent) {
    event.preventDefault();
    const values = { label: label.trim(), limit_cents: limit === "" ? null : Math.round(Number(limit) * 100) };
    if (!row && !editor.connection) return;
    const command: KeyCommand = row
      ? { action: "edit", id: row.id, ...values, ...(secret && { secret }), ...(moving && { connection_id: destination }) }
      : { action: "add", ...values, secret, connection_id: editor.connection!.id };
    await save(command, editor.version);
  }
  return <Card><h2 className="mb-4 font-semibold">{row ? "编辑共享 Key" : "添加共享 Key"}</h2>
    {editor.connection && <p className="mb-3 text-sm">{editor.connection.label} · {editor.connection.endpoint_identity}</p>}
    <form className="grid max-w-xl gap-4" onSubmit={submit}>
      <label className="grid gap-1 text-sm">名称<Input value={label} onChange={e => setLabel(e.target.value)} required maxLength={80} autoFocus /></label>
      {demo && row && editor.connection && <label className="grid gap-1 text-sm">连接
        <select value={destination} className="rounded-md border bg-background p-2" onChange={e => { setDestination(e.target.value); setSecret(""); }}>
          {connections.filter(c => c.provider_type === editor.connection!.provider_type && c.wire_protocol === editor.connection!.wire_protocol)
            .map(c => <option key={c.id} value={c.id}>{c.label} · {c.endpoint_identity}</option>)}
        </select><span className="text-muted-foreground">如需使用新地址，请先添加连接，再为该地址填写 Key。</span></label>}
      <label className="grid gap-1 text-sm">{!row || moving ? "API Key" : demo ? "替换密钥（留空保留原值）" : "替换密钥（留空保留原值，替换后需重新开放模型）"}<Input type="password" autoComplete="new-password"
        value={secret} onChange={e => setSecret(e.target.value)} required={!row || moving} maxLength={4096} pattern="[!-~]+" /></label>
      <label className="grid gap-1 text-sm">累计费用上限（USD）<Input type="number" min="0" max="1000000" step="0.01" placeholder="留空不限额"
        value={limit} onChange={e => setLimit(e.target.value)} /></label>
      <p className="text-sm text-muted-foreground">达到上限后切换到其他可用 Key。修改上限或替换密钥会保留已结算和已预留金额。</p>
      <div className="flex gap-2"><Button type="submit" disabled={busy || !label.trim()}>{busy ? "正在保存…" : "保存"}</Button>
        <Button variant="secondary" onClick={cancel} disabled={busy}>取消</Button></div>
    </form></Card>;
}

export function AdminSharedKeysPage({ demo = false }: { demo?: boolean }) {
  const queryClient = useQueryClient();
  const queryKey = ["admin-shared-keys", demo];
  const query = useQuery({ queryKey, queryFn: ({ signal }) => loadSharedKeys(signal, demo),
    refetchOnWindowFocus: false, retry: false });
  const [editor, setEditor] = useState<Editor | null>(null);
  const [pendingDelete, setPendingDelete] = useState<Editor | null>(null);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const writing = useRef(false);
  const pool = query.data;
  const [selectedId, setSelectedId] = useState("");
  const selected = pool?.connections?.find(c => c.id === selectedId) ?? pool?.connections?.[0];
  async function write(command: KeyCommand, version: number) {
    if (writing.current) return;
    writing.current = true;
    setBusy(true); setError(""); setMessage("");
    try {
      const result = await changeSharedKeys(command, version, demo);
      setEditor(null); setPendingDelete(null);
      if (command.action === "reset_billing") {
        // Discard the old balances even if reloading the server totals fails.
        await queryClient.resetQueries({ queryKey, exact: true });
        setMessage("该 Key 的计费已清零，后续调用重新累计。");
        return;
      }
      if (command.action !== "refresh_models") setMessage("配置已保存。");
      else if (result.catalog_status === "ready") setMessage("连接测试通过，已刷新模型目录。");
      else if (result.catalog_status === "partial") setMessage("连接可用，已刷新可读取的模型目录。");
      else if (result.catalog_status === "empty") setMessage("连接测试通过，本次目录未返回可用模型。");
      else setError("本次连接测试未能读取模型目录，已有配置已保留。");
      await query.refetch();
    } catch (reason) {
      const problem = normalizeAPIError(reason);
      setError(problem.status === 409 ? "配置已变化。请取消当前编辑并刷新列表后重试。"
        : problem.status === 422 ? (typeof problem.payload?.detail === "string" ? problem.payload.detail : "请检查连接、模型、密钥和费用设置。")
        : problem.status === 429 && command.action === "refresh_models" ? "连接测试暂时受限，请稍后再试。"
        : problem.status === 503 ? "服务端暂时无法保存密钥，请检查凭据加密配置。"
        : "无法确认操作结果。请刷新列表核对。");
    } finally { writing.current = false; setBusy(false); }
  }
  function move(pool: KeyPool, index: number, delta: number) {
    const ids = pool.keys.map(row => row.id);
    [ids[index], ids[index + delta]] = [ids[index + delta], ids[index]];
    void write({ action: "reorder", ids }, pool.version);
  }
  const locked = busy || !!editor || !!pendingDelete || query.isFetching || query.isError || (!demo && pool?.quota_mode !== "weekly_usd");
  return <div className="space-y-5"><SectionHeader title={demo ? "Demo API 密钥" : "共享 API 密钥"}
    description={demo ? "为免登录 Demo 配置独立的共享模型、连接和密钥。" : "为正式用户配置共享模型与密钥。已结算费用按平台记录累计，预留金额包含处理中和用量待确认的调用。"}
    action={<Button variant="secondary" disabled={busy || query.isFetching || !!editor || !!pendingDelete} onClick={() => { setError(""); setMessage(""); void query.refetch(); }}>刷新列表</Button>} />
    {query.isLoading && <p>正在加载密钥列表…</p>}
    {(error || query.isError) && <p role="alert" className="text-sm text-danger">{error || "密钥列表加载失败，请刷新重试。"}</p>}
    {message && <p role="status" className="text-sm">{message}</p>}
    {pool && <>
      <Card><div className="flex flex-wrap items-center justify-between gap-3">
        <label className="grid gap-2 text-sm font-semibold">默认调度方式<select className="rounded-md border bg-background p-2 font-normal" value={pool.mode} disabled={locked}
          onChange={e => void write({ action: "mode", mode: e.target.value as KeyPool["mode"] }, pool.version)}>
          <option value="sequential">按顺序使用</option><option value="round_robin">多 Key 轮询</option></select></label>
        <div className="flex flex-wrap gap-2">
          {demo && <Button variant="secondary" disabled={locked || !pool.copy_sources?.length}
            onClick={() => setEditor({ version: pool.version, kind: "copy" })}>复制正式共享模型</Button>}
          <Button variant="secondary" disabled={locked} onClick={() => setEditor({ version: pool.version, kind: "connection" })}>添加连接</Button>
        </div>
      </div><p className="mt-3 text-sm text-muted-foreground">{demo
        ? (pool.mode === "sequential" ? "同名模型按 Key 的顺序调用，遇到明确拒绝或暂时繁忙时尝试下一把。" : "同名模型在可用的 Key 间轮询，遇到明确拒绝或暂时繁忙时尝试其他 Key。")
        : (pool.mode === "sequential" ? "未单独排序的模型按可用 Key 的全局顺序调度。" : "未单独排序的模型在各自可用的 Key 间轮询。")}</p>
      {demo && <p className="mt-2 text-sm">{pool.demo_managed
        ? (pool.published_models?.some(row => row.visible) ? "使用管理员发布的 Demo 模型。" : "请发布或启用可用的 Demo 模型。")
        : pool.demo_environment_key_configured ? `当前使用服务器配置的 ${pool.demo_model}。发布第一个 Demo 模型后切换。` : "请发布或复制一个 Demo 模型。"}</p>}
      {!pool.pool_enabled && <p className="mt-2 text-sm">{demo ? "部署环境中的 Demo 开关已关闭。" : "部署环境中的共享池开关已关闭。"}</p>}
      {!demo && pool.quota_mode !== "weekly_usd" && <p className="mt-2 text-sm">启用美元额度模式后可管理多把密钥。</p>}</Card>
      <SharedModelRouting models={pool.published_models ?? []} locked={locked} demo={demo}
        edit={publicModel => setEditor({ version: pool.version, kind: "modelOrder", publicModel })} />
      {editor?.kind === "copy" && <Card><form className="grid max-w-xl gap-3" onSubmit={event => {
        event.preventDefault();
        const offer_id = String(new FormData(event.currentTarget).get("offer") ?? "");
        if (offer_id && pool.copy_source_version !== undefined) {
          void write({ action: "copy_model", offer_id, source_version: pool.copy_source_version }, editor.version);
        }
      }}>
        <label className="grid gap-1">正式共享模型
          <select required name="offer" className="rounded-md border bg-background p-2" defaultValue="">
            <option value="" disabled>请选择模型和来源</option>
            {pool.copy_sources?.map(source => <option key={source.id} value={source.id}>
              {source.public_name} · {source.key_label} · {source.connection_label} · {source.model}
            </option>)}
          </select></label>
        <p className="text-sm text-muted-foreground">复制该来源的连接、Key、名称和价格。所选服务商会接收 Demo 模型请求。后续可在此单独修改。</p>
        <div className="flex gap-2"><Button type="submit" disabled={busy}>确认复制</Button>
          <Button variant="secondary" disabled={busy} onClick={() => setEditor(null)}>取消</Button></div>
      </form></Card>}
      {editor?.publicModel && <ModelOrderEditor key={editor.publicModel.id} model={editor.publicModel} busy={busy}
        cancel={() => setEditor(null)}
        save={key_ids => void write({ action: "reorder_model", public_name: editor.publicModel!.public_name, key_ids }, editor.version)} />}
      {!!pool.connections?.length && <Card className="grid gap-3"><label className="grid gap-1">供应商连接
        <select className="w-full rounded-md border bg-background p-2" value={selected?.id} disabled={locked} onChange={e => setSelectedId(e.target.value)}>
          {pool.connections.map(c => <option key={c.id} value={c.id}>{c.label} · {c.endpoint_identity}</option>)}
        </select></label>
        {selected && <><p className="text-sm break-all">{selected.wire_protocol}</p>
          <div className="flex flex-wrap gap-2"><Button disabled={locked} onClick={() => setEditor({ version: pool.version, connection: selected })}>添加 Key</Button>

          <Button variant="ghost" disabled={locked || pool.keys.some(k => k.connection_id === selected.id)} onClick={() => setEditor({kind: "removeConnection", connection: selected, version: pool.version})}>删除连接</Button></div></>}
      </Card>}
      {editor?.kind === "connection" && <ConnectionForm providers={pool.providers ?? []} demo={demo} busy={busy} cancel={() => setEditor(null)} submit={command => void write(command, editor.version)} />}
      {editor?.kind === "model" && editor.connection && editor.row && <ModelForm row={editor.row} connection={editor.connection} existing={editor.model} demo={demo}
        busy={busy} cancel={() => setEditor(null)} submit={command => void write(command, editor.version)} />}
      {editor?.kind === "removeConnection" && editor.connection && <Card><p>删除连接「{editor.connection.label}」？</p><div className="mt-2 flex gap-2">
        <Button variant="danger" disabled={busy} onClick={() => void write({action: "remove_connection", connection_id: editor.connection!.id}, editor.version)}>确认删除连接</Button>
        <Button variant="secondary" disabled={busy} onClick={() => setEditor(null)}>取消</Button></div></Card>}
      {editor && !editor.kind && <KeyEditor editor={editor} demo={demo} connections={pool.connections ?? []} busy={busy} save={write} cancel={() => setEditor(null)} />}
      {pendingDelete?.row && !pendingDelete.model && <Card role="alertdialog" aria-label="确认删除共享 Key"><h2 className="font-semibold">删除「{pendingDelete.row.label}」？</h2>
        <p className="my-3 text-sm">{demo ? "删除后，新的 Demo 请求只会使用其他可用的 Key。" : "新的请求将无法使用这把 Key，历史费用仍保留在用户账单中。部署变量由运维清理，凭据可在供应商控制台撤销。"}</p>
        <div className="flex gap-2"><Button variant="danger" disabled={busy} onClick={() => void write({ action: "remove", id: pendingDelete.row!.id }, pendingDelete.version)}>确认删除</Button>
          <Button autoFocus variant="secondary" disabled={busy} onClick={() => setPendingDelete(null)}>取消</Button></div></Card>}
      {!pool.keys.length && <Card>{demo ? "尚未添加 Demo Key。" : "尚无共享 Key。添加后即可配置费用上限和调度顺序。"}</Card>}
      {pool.keys.map((row, index) => {
        const connection = pool.connections?.find(c => c.id === row.connection_id);
        return <Card key={row.id} aria-label={row.label} role="region">
        <div className="flex flex-wrap items-baseline justify-between gap-2"><h2 className="min-w-0 break-all font-semibold">{index + 1}. {row.label}</h2>
          <span className="text-sm">{!row.enabled ? "已禁用" : row.limit_cents != null && row.spent_usd >= row.limit_cents / 100 ? "已达费用上限"
            : row.limit_cents != null && row.spent_usd + row.held_usd >= row.limit_cents / 100 ? "剩余额度已预留" : "已启用"} · 管理员配置</span></div>
        <p className="mt-2 break-all text-sm">{connection ? connection.label + " · " + connection.endpoint_identity : "旧部署凭据 · 尚未开放模型"}</p>
        {connection && <div className="my-3 grid gap-2"><h3 className="text-sm font-semibold">此 Key 的模型</h3>
          {!row.models?.some(m => m.enabled && !m.unavailable && !m.effort_unavailable) && <p className="text-sm text-muted-foreground">{demo ? "请添加一个模型以启用这把 Key。" : "尚无开放组合，教师无法使用这把 Key。"}</p>}
          {row.models?.map(m => <div key={m.id} className="grid gap-2 text-sm">
            <div className="flex flex-wrap items-center gap-2">
              <label><input type="checkbox" checked={m.enabled} disabled={locked || (m.unavailable || m.effort_unavailable) && !m.enabled} onChange={e => void write({action: "set_offer", id: row.id, model_id: m.id, enabled: e.target.checked}, pool.version)}/> {m.public_name} · {m.model} · {m.allow_user_effort ? "用户可选强度" : m.reasoning_effort || "固定默认"}{m.unavailable && "（目录已下架）"}{m.effort_unavailable && "（推理档位需更新）"}</label>
              <Button variant="ghost" disabled={locked || m.unavailable} onClick={() => setEditor({ version: pool.version, kind: "model", connection, row, model: m })}>{demo ? "编辑名称与价格" : "编辑价格与档位"}</Button>
              <Button variant="ghost" disabled={locked} onClick={() => setPendingDelete({ row, model: m, version: pool.version })}>删除模型</Button>
            </div>
            {pendingDelete?.model?.id === m.id && <div role="alertdialog" aria-label="确认删除模型" className="grid gap-2 rounded-md border p-3">
              <p>从「{row.label}」删除模型「{m.public_name}」？已产生的费用会保留。</p>
              <div className="flex gap-2">
                <Button variant="danger" disabled={busy} onClick={() => void write({ action: "unpublish", id: m.id, key_id: row.id }, pendingDelete.version)}>确认删除模型</Button>
                <Button autoFocus variant="secondary" disabled={busy} onClick={() => setPendingDelete(null)}>取消</Button>
              </div>
            </div>}
          </div>)}
          <p className="text-xs text-muted-foreground">此 Key 的模型目录 · {row.catalog?.length ?? 0} 项（{row.catalog_status ?? "unavailable"}）</p>
          <div className="flex flex-wrap gap-2"><Button variant="secondary" disabled={locked} onClick={() => void write({action:"refresh_models", connection_id:connection.id, key_id:row.id}, pool.version)}>测试连接并获取目录</Button>
          <Button variant="secondary" disabled={locked} onClick={() => setEditor({version: pool.version, kind: "model", row, connection})}>添加模型</Button></div></div>}
        <dl className="my-4 grid gap-3 text-sm sm:grid-cols-3">{[["已结算", dollars.format(row.spent_usd)], ["已预留", dollars.format(row.held_usd)],
          ["累计上限", row.limit_cents == null ? "不限额" : dollars.format(row.limit_cents / 100)]].map(([title, value]) =>
          <div key={title}><dt className="text-muted-foreground">{title}</dt><dd className="mt-1 font-medium tabular-nums">{value}</dd></div>)}</dl>
        <div className="flex flex-wrap gap-2">
          <Button variant="secondary" disabled={locked || index === 0} onClick={() => move(pool, index, -1)}><ArrowUp size={14} />上移</Button>
          <Button variant="secondary" disabled={locked || index === pool.keys.length - 1} onClick={() => move(pool, index, 1)}><ArrowDown size={14} />下移</Button>
          <Button variant="secondary" disabled={locked} onClick={() => { setError(""); setMessage(""); setEditor({ row, connection: demo ? connection : undefined, version: pool.version }); }}>编辑</Button>
          <Button variant="secondary" disabled={locked} onClick={() => void write({ action: "set_enabled", id: row.id, enabled: !row.enabled }, pool.version)}>{row.enabled ? "禁用" : "解禁"}</Button>
          <Button variant="ghost" disabled={locked} onClick={() => { setError(""); setMessage(""); setEditor({ kind: "reset", row, version: pool.version }); }}>计费清零</Button>
          <Button variant="ghost" disabled={locked} onClick={() => setPendingDelete({ row, version: pool.version })}>删除</Button>
        </div>
        {editor?.kind === "reset" && editor.row?.id === row.id && <div role="alertdialog" aria-label="确认计费清零" className="mt-3 grid gap-2 rounded-md border p-3 text-sm">
          <p>将「{row.label}」的已结算和已预留金额全部清零？累计上限不变。清零前的请求即使稍后结算，也不会计入新金额。</p>
          <p>此操作无法撤销，不影响其他 Key、用户账单或供应商账单。</p>
          <div className="flex gap-2">
            <Button variant="danger" disabled={busy} onClick={() => void write({ action: "reset_billing", id: row.id }, editor.version)}>{busy ? "正在清零…" : "确认清零"}</Button>
            <Button autoFocus variant="secondary" disabled={busy} onClick={() => setEditor(null)}>取消</Button>
          </div>
        </div>}</Card>; })}
      <p className="text-xs text-muted-foreground">后台保存的 Key 加密存放在数据库。金额仅包含经本平台发出的共享调用。</p>
    </>}
  </div>;
}
