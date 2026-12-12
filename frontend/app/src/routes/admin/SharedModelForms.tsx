import { useRef, useState, type FormEvent } from "react";
import type { ReasoningEffort } from "@/types";
import { Button } from "@/components/ui/Button";
import { Card } from "@/components/ui/Card";
import { Input } from "@/components/ui/Input";
import type {
  Connection, KeyCommand, PlatformModel, PlatformProvider, SharedKey, Tariff, TariffRates, TariffTier, WireProtocol,
} from "@/api/adminSharedKeys";

type Actions = { busy: boolean; submit: (command: KeyCommand) => void; cancel: () => void };
const selectClass = "w-full rounded-md border bg-background p-2";
const protocols: Record<WireProtocol, string> = {
  openai_chat_completions: "OpenAI Chat Completions", anthropic_messages: "Anthropic Messages", gemini_generate_content: "Gemini generateContent",
};

export function ConnectionForm({ providers, busy, submit, cancel, demo = false }: Actions & {
  providers: PlatformProvider[]; demo?: boolean;
}) {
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
    {demo && <p className="text-sm text-muted-foreground">自定义地址的服务商会收到该连接的 Key 和 Demo 模型请求。</p>}
    <div className="flex gap-2"><Button type="submit" disabled={busy || !label.trim()}>保存连接</Button><Button variant="secondary" disabled={busy} onClick={cancel}>取消</Button></div>
  </form></Card>;
}

const rates = [
  ["input_rate", "普通输入"], ["cached_rate", "缓存读取"], ["write_rate", "通用缓存写入"], ["output_rate", "输出（含思考）"],
] as const;
const cacheLifetimes = [["5m", "5 分钟"], ["30m", "30 分钟"], ["1h", "1 小时"], ["12h", "12 小时"]] as const;
const maxTiers = 12;

function optionalNumber(fields: FormData, name: string) {
  const value = fields.get(name);
  return value === "" || value === null ? undefined : Number(value);
}

function readRates(fields: FormData, prefix: string): TariffRates {
  const tokenRate = (name: string) => Math.round(Number(fields.get(`${prefix}-${name}`)) * 10_000) / 10;
  const cacheWriteRates: NonNullable<TariffRates["cache_write_rates"]> = {};
  for (const [lifetime] of cacheLifetimes) {
    const value = optionalNumber(fields, `${prefix}-${lifetime}`);
    if (value !== undefined) cacheWriteRates[lifetime] = Math.round(value * 10_000) / 10;
  }
  const requestFee = optionalNumber(fields, `${prefix}-request-fee`);
  return {
    input_rate: tokenRate("input_rate"),
    cached_rate: tokenRate("cached_rate"),
    write_rate: tokenRate("write_rate"),
    output_rate: tokenRate("output_rate"),
    cache_write_rates: cacheWriteRates,
    request_fee_nano_usd: requestFee === undefined ? undefined : Math.round(requestFee * 1_000_000_000),
  };
}

function RateInputs({ prefix, existing, wire }: { prefix: string; existing?: TariffRates; wire: WireProtocol }) {
  const values = existing?.cache_write_rates;
  const visibleLifetimes = cacheLifetimes.filter(([lifetime]) =>
    wire === "openai_chat_completions" || (wire === "anthropic_messages" && (lifetime === "5m" || lifetime === "1h"))
    || values?.[lifetime] !== undefined,
  );
  const displayRate = (value?: number) => value === undefined ? "" : Math.round(value * 10) / 10_000;
  return <>
    <div className="grid gap-3 sm:grid-cols-2">
      {rates.map(([name, label]) => <label className="grid gap-1" key={name}>{label}（USD/百万）
        <Input required name={`${prefix}-${name}`} type="number" min="0" max="10000" step="0.0001"
          defaultValue={displayRate(existing?.[name])} />
      </label>)}
    </div>
    {visibleLifetimes.length > 0 && <p className="text-sm text-muted-foreground">回执只提供缓存写入总量时，按通用缓存写入价结算。若约定默认按某一时长计费，可填写该时长的单价。</p>}
    <details open={!!(Object.keys(values ?? {}).length || existing?.request_fee_nano_usd) || undefined}
      onInvalid={event => { event.currentTarget.open = true; }}>
      <summary className="cursor-pointer text-sm text-primary">{visibleLifetimes.length ? "缓存写入时长与按次费用" : "按次费用"}</summary>
      <div className="mt-2 grid gap-3 sm:grid-cols-2">
        {visibleLifetimes.map(([lifetime, label]) => <label className="grid gap-1" key={lifetime}>
          {label}缓存写入（USD/百万）
          <Input name={`${prefix}-${lifetime}`} type="number" min="0" max="10000" step="0.0001"
            defaultValue={displayRate(values?.[lifetime])} />
        </label>)}
        <label className="grid gap-1">每次固定费用（USD）
          <Input name={`${prefix}-request-fee`} type="number" min="0" max="10000" step="0.000000001"
            defaultValue={existing?.request_fee_nano_usd === undefined ? "" : existing.request_fee_nano_usd / 1_000_000_000} />
        </label>
      </div>
      {visibleLifetimes.length > 0 && <p className="mt-2 text-sm text-muted-foreground">回执提供缓存保留时长明细时，按各时长的写入量分别计价。单价留空的时长沿用通用缓存写入价。</p>}
    </details>
  </>;
}

export function ModelForm({ connection, row, existing, busy, submit, cancel, demo = false }: Actions & {
  connection: Connection; row: SharedKey; existing?: PlatformModel; demo?: boolean;
}) {
  const [model, setModel] = useState(existing?.model ?? "");
  const [policy, setPolicy] = useState(existing ? (existing.allow_user_effort ? "user" : existing.reasoning_effort ?? "default") : "");
  const [tiers, setTiers] = useState<{ id: number; existing?: TariffTier }[]>(() =>
    (existing?.tariff.context_tiers ?? []).map((tier, id) => ({ id, existing: tier })),
  );
  const nextTier = useRef(tiers.length);
  const [tierError, setTierError] = useState("");
  const catalog = row.catalog ?? [];
  const modelId = model.trim();
  const efforts = catalog.find(entry => entry.id === modelId)?.reasoning_efforts ?? connection.manual_efforts[modelId] ?? [];
  const canOfferChoices = connection.official && efforts.length > 0;
  const selectedPolicy = policy || (canOfferChoices ? "user" : "default");
  const validPolicy = selectedPolicy === "default" || (selectedPolicy === "user" && canOfferChoices)
    || efforts.some(level => level === selectedPolicy);
  function save(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (!validPolicy) return;
    const fields = new FormData(e.currentTarget);
    const contextTiers = tiers.map(({ id }) => ({
      ...readRates(fields, `tier-${id}`),
      max_input_tokens: optionalNumber(fields, `tier-${id}-input-limit`),
      max_output_tokens: optionalNumber(fields, `tier-${id}-output-limit`),
    }));
    for (const [index, tier] of contextTiers.entries()) {
      if (tier.max_input_tokens === undefined && tier.max_output_tokens === undefined) {
        setTierError(`请填写第 ${index + 1} 档的输入或输出 token 上限。`);
        return;
      }
      if (contextTiers.slice(0, index).some(earlier =>
        (earlier.max_input_tokens ?? Infinity) >= (tier.max_input_tokens ?? Infinity) &&
        (earlier.max_output_tokens ?? Infinity) >= (tier.max_output_tokens ?? Infinity),
      )) {
        setTierError(`第 ${index + 1} 档已被前面的档位覆盖，请调整档位范围。`);
        return;
      }
    }
    setTierError("");
    const tariff: Tariff = {
      ...readRates(fields, "base"),
      served_model: String(fields.get("served_model")).trim() || null,
      context_tiers: contextTiers,
    };
    submit({ action: "publish", connection_id: connection.id, key_id: row.id, model: modelId, public_name: String(fields.get("public_name")).trim(), offer_id: existing?.id,
      allow_user_effort: selectedPolicy === "user",
      reasoning_effort: selectedPolicy === "user" || selectedPolicy === "default" ? null : selectedPolicy as ReasoningEffort,
      tariff });
  }
  return <Card><form className="grid max-w-xl gap-3" onSubmit={save}>
    <h2 className="font-semibold">{row.label} · 开放模型</h2>
    <label>模型 ID{row.catalog_status === "ready"
      ? <select className={selectClass} aria-label="模型 ID" required value={model} disabled={!!existing} onChange={e => { setModel(e.target.value); setPolicy(""); }}>
        <option value="">选择模型</option>{catalog.map(m => <option key={m.id}>{m.id}</option>)}</select>
      : <Input list="shared-catalog" required value={model} disabled={!!existing} maxLength={200} onChange={e => { setModel(e.target.value); setPolicy(""); }} />}
    </label><datalist id="shared-catalog">{catalog.map(m => <option key={m.id} value={m.id}/>)}</datalist>
    <label>{demo ? "Demo 可见模型名称" : "教师可见模型名称"}<Input required name="public_name" defaultValue={existing?.public_name} maxLength={200} placeholder="仅填模型名称，隐藏内部站点或部署别名" /></label>
    <p className="text-sm text-muted-foreground">不同 Key 上的同名模型在{demo ? " Demo " : "教师端"}只显示一次，可使用各自的模型 ID 和价格。</p>
    <label>推理强度<select aria-label="推理强度" className={selectClass} value={validPolicy ? selectedPolicy : ""} required onChange={e => setPolicy(e.target.value)}>
      {!validPolicy && <option value="" disabled>原档位不可用，请重新选择</option>}
      {canOfferChoices && <option value="user">由用户选择（不固定）</option>}
      <option value="default">固定为服务商默认</option>
      {efforts.map(level => <option key={level} value={level}>固定为 {level}</option>)}
    </select></label>
    <label>上游返回的模型 ID（与请求一致可留空）<Input name="served_model" defaultValue={existing?.tariff.served_model ?? ""} maxLength={200} /></label>
    <p className="text-sm text-muted-foreground">按这把 Key 的实际计费合同填写美元价格。分档按顺序匹配，命中档位的费率用于整次调用。</p>
    {tiers.map(({ id, existing: tier }, index) => <fieldset className="grid gap-3 rounded-md border p-3" key={id}>
      <legend className="px-1 font-medium">第 {index + 1} 档</legend>
      <div className="grid gap-3 sm:grid-cols-2">
        <label className="grid gap-1">完整输入 token 上限（含）
          <Input name={`tier-${id}-input-limit`} type="number" min="1" max="2147483647" step="1"
            defaultValue={tier?.max_input_tokens} />
        </label>
        <label className="grid gap-1">输出 token 上限（含）
          <Input name={`tier-${id}-output-limit`} type="number" min="1" max="2147483647" step="1"
            defaultValue={tier?.max_output_tokens} />
        </label>
      </div>
      <RateInputs prefix={`tier-${id}`} existing={tier} wire={connection.wire_protocol} />
      <Button className="justify-self-start" variant="ghost" disabled={busy} onClick={() => {
        setTiers(prev => prev.filter(item => item.id !== id));
        setTierError("");
      }}>删除此档</Button>
    </fieldset>)}
    <fieldset className="grid gap-3 rounded-md border p-3">
      <legend className="px-1 font-medium">{tiers.length ? "其他请求的价格" : "模型价格"}</legend>
      <RateInputs prefix="base" existing={existing?.tariff} wire={connection.wire_protocol} />
    </fieldset>
    <Button className="justify-self-start" variant="secondary" disabled={busy || tiers.length >= maxTiers}
      onClick={() => {
        const id = nextTier.current++;
        setTiers(prev => [...prev, { id }]);
      }}>添加 token 计费档位</Button>
    {tierError && <p role="alert" className="text-sm text-danger">{tierError}</p>}
    <div className="flex gap-2"><Button type="submit" disabled={busy}>{existing ? "保存" : "保存并开放"}</Button><Button variant="secondary" disabled={busy} onClick={cancel}>取消</Button></div>
  </form></Card>;
}
