import { useState, type FormEvent } from "react";
import { Button } from "@/components/ui/Button";
import { Card } from "@/components/ui/Card";
import { Input } from "@/components/ui/Input";
import type { Connection, KeyCommand, PlatformModel, PlatformProvider, SharedKey, Tariff, WireProtocol } from "@/api/adminSharedKeys";

type Actions = { busy: boolean; submit: (command: KeyCommand) => void; cancel: () => void };
const selectClass = "w-full rounded-md border bg-background p-2";
const protocols: Record<WireProtocol, string> = {
  openai_chat_completions: "OpenAI Chat Completions", anthropic_messages: "Anthropic Messages", gemini_generate_content: "Gemini generateContent",
};

export function ConnectionForm({ providers, busy, submit, cancel }: Actions & { providers: PlatformProvider[] }) {
  const [label, setLabel] = useState("");
  const [type, setType] = useState(providers[0]?.provider_type ?? "");
  const [address, setAddress] = useState("");
  const [wire, setWire] = useState<WireProtocol | "">("");
  const provider = providers.find(p => p.provider_type === type);
  function save(e: FormEvent) {
    e.preventDefault();
    if (provider) submit({ action: "create_connection", label, provider_type: type, base_url: address.trim() || null, wire_protocol: wire || provider.wire_protocol });
  }
  return <Card><form onSubmit={save} className="grid max-w-xl gap-3"><h2 className="font-semibold">添加供应商连接</h2>
    <label>连接名称<Input required maxLength={80} value={label} onChange={e => setLabel(e.target.value)} /></label>
    <label>厂商<select aria-label="厂商" className={selectClass} value={type} onChange={e => { setType(e.target.value); setWire(""); setAddress(""); }}>
      {providers.map(p => <option key={p.provider_type} value={p.provider_type}>{p.display_name}</option>)}</select></label>
    <label>API 地址<Input disabled={!provider?.base_url_editable} type="url" maxLength={512} placeholder={provider?.default_base_url} value={address} onChange={e => setAddress(e.target.value)} /></label>
    <label>接口协议<select disabled={!provider?.base_url_editable} className={selectClass} value={wire || provider?.wire_protocol} onChange={e => setWire(e.target.value as WireProtocol)}>
      {Object.entries(protocols).map(([k,v]) => <option key={k} value={k}>{v}</option>)}</select></label>
    <p className="text-sm text-muted-foreground">留空使用官方地址。更换站点请新建连接，并为该站点添加 Key。</p>
    <div className="flex gap-2"><Button type="submit" disabled={busy || !label.trim()}>保存连接</Button><Button variant="secondary" disabled={busy} onClick={cancel}>取消</Button></div>
  </form></Card>;
}

const rates = [
  ["input_rate","普通输入"], ["cached_rate","缓存读取"], ["write_rate","缓存写入"], ["output_rate","输出（含思考）"],
] as const;

export function ModelForm({ connection, row, existing, busy, submit, cancel }: Actions & { connection: Connection; row: SharedKey; existing?: PlatformModel }) {
  const [model, setModel] = useState(existing?.model ?? "");
  const [effort, setEffort] = useState(existing?.reasoning_effort ?? "");
  const catalog = row.catalog ?? [];
  const listed = catalog.find(m => m.id === model);
  const efforts = listed?.reasoning_efforts ?? connection.manual_efforts[model] ?? [];
  function save(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const fields = new FormData(e.currentTarget);
    const tariff: Tariff = {
      input_rate: 0, cached_rate: 0, write_rate: 0, output_rate: 0,
      max_input: Number(fields.get("max_input")), max_output: Number(fields.get("max_output")),
      served_model: String(fields.get("served_model")).trim() || null,
    };
    for (const [name] of rates) tariff[name] = Math.round(Number(fields.get(name)) * 1000);
    submit({ action: "publish", connection_id: connection.id, key_id: row.id, model: model.trim(), public_name: String(fields.get("public_name")).trim(), reasoning_effort: effort || null, tariff });
  }
  return <Card><form className="grid max-w-xl gap-3" onSubmit={save}>
    <h2 className="font-semibold">{row.label} · 开放模型</h2>
    <label>模型 ID{row.catalog_status === "ready"
      ? <select className={selectClass} required value={model} disabled={!!existing} onChange={e => { setModel(e.target.value); setEffort(""); }}>
        <option value="">选择模型</option>{catalog.map(m => <option key={m.id}>{m.id}</option>)}</select>
      : <Input list="shared-catalog" required value={model} disabled={!!existing} maxLength={200} onChange={e => { setModel(e.target.value); setEffort(""); }} />}
    </label><datalist id="shared-catalog">{catalog.map(m => <option key={m.id} value={m.id}/>)}</datalist>
    <label>教师可见模型名称<Input required name="public_name" defaultValue={existing?.public_name} maxLength={200} placeholder="仅填模型名称，隐藏内部站点或部署别名" /></label>
    <label>思考强度<select aria-label="思考强度" className={selectClass} value={effort} disabled={!!existing} onChange={e => setEffort(e.target.value)}>
      <option value="">厂商默认</option>{efforts.map(level => <option key={level}>{level}</option>)}</select></label>
    <label>上游返回的模型 ID（与请求一致可留空）<Input name="served_model" defaultValue={existing?.tariff.served_model ?? ""} maxLength={200} /></label>
    <p className="text-sm text-muted-foreground">按此部署合同填写每百万 token 的美元单价，各上下文长度和缓存写入时长须适用同一组价格。价格适用于此连接的同一模型及档位。</p>
    <div className="grid gap-3 sm:grid-cols-2">{rates.map(([name, label]) => <label key={name}>{label}（USD/百万）
      <Input required name={name} type="number" min="0" max="10000" step="0.001" defaultValue={existing ? existing.tariff[name] / 1000 : ""}/></label>)}</div>
    <label>上游强制输入上限（token）<Input required name="max_input" type="number" min="1" max="10000000" defaultValue={existing?.tariff.max_input} /></label>
    <label>单次输出上限（token）<Input required name="max_output" type="number" min="16" max="32768" defaultValue={existing?.tariff.max_output} /></label>
    <p className="text-sm text-muted-foreground">请填写上游真实强制的输入上限并核实合同单价。平台按此上限预留，还会拒绝输入字节数（含图片编码）超过该数值的请求。</p>
    <div className="flex gap-2"><Button type="submit" disabled={busy}>保存并开放</Button><Button variant="secondary" disabled={busy} onClick={cancel}>取消</Button></div>
  </form></Card>;
}
