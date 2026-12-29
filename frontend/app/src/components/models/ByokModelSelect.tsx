import { RefreshCw } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { getAPIErrorCode } from "@/api/client";
import { useBindByokModel, useRefreshByokConnection } from "@/api/hooks/byok";
import { modelChoices, modelDisplayName, providerDisplayName, sortByName } from "@/lib/modelPresentation";
import type { ByokConnection, ExpertConfig, ReasoningEffort } from "@/types";

type Locale = "zh-CN" | "en-US";

const PLATFORM_SHARED_KEY = "platform-shared";
export const unreadableKeyMessage: [string, string] = [
  "无法读取这条连接的密钥，请重新保存密钥。",
  "The saved key for this connection could not be read. Save the key again.",
];

const selectStyle = "h-10 w-full min-w-0 rounded-md border bg-background px-2 text-sm focus-visible:ring-2 focus-visible:ring-primary/30 disabled:opacity-60";

export function byokConnectionLabel(connection: ByokConnection) {
  return connection.display_name || providerDisplayName(connection.provider_type);
}

export function byokError(error: unknown, locale: Locale) {
  const zh = locale === "zh-CN";
  switch (getAPIErrorCode(error)) {
    case "provider_credentials_unavailable":
      return unreadableKeyMessage[zh ? 0 : 1];
    case "byok_model_not_listed":
      return zh ? "该模型已不在目录中，请刷新模型后重选。" : "This model is no longer in the catalog. Refresh and choose again.";
    case "byok_model_endpoint_unsupported":
      return zh ? "当前官方接口不支持此模型。请选择其他模型。" : "This model is unavailable on the official endpoint. Choose another model.";
    case "byok_model_invalid":
      return zh ? "模型 ID 格式无效，请核对后重试。" : "Enter a valid model ID.";
    case "byok_effort_unsupported":
      return zh ? "该模型不支持所选档位，请重新选择。" : "This model does not support that effort. Choose again.";
    case "byok_model_disabled":
      return zh ? "该模型配置已停用，请选择其他模型。" : "This model configuration is disabled. Choose another model.";
    case "expert_default_replacement_required":
      return zh ? "请先选用另一个默认模型，再移除此连接。" : "Choose another default model before removing this connection.";
    case "custom_provider_endpoints_disabled":
      return zh ? "当前环境未启用自定义服务。" : "Custom endpoints are disabled in this environment.";
    default:
      return zh ? "操作失败，请检查连接后重试。" : "Could not complete this action. Check the connection and retry.";
  }
}

export function byokCatalogLabel(status: ByokConnection["catalog_status"], locale: Locale) {
  const zh = locale === "zh-CN";
  switch (status) {
    case "ready":
      return zh ? "目录已获取" : "Catalog loaded";
    case "partial":
      return zh ? "目录不完整，可手填模型 ID" : "Partial catalog. You can enter a model ID.";
    case "denied":
      return zh ? "无法读取模型列表。请检查密钥，或输入模型 ID。" : "Access denied. Check your key or enter a model ID.";
    case "timeout":
      return zh ? "目录查询超时，可手填模型 ID" : "Catalog request timed out. You can enter a model ID.";
    case "rate_limited":
      return zh ? "目录查询暂受限，可手填模型 ID" : "Catalog request limited. You can enter a model ID.";
    default:
      return zh ? "目录不可用，可手填模型 ID" : "Catalog unavailable. You can enter a model ID.";
  }
}

export const effortLabels: Record<ReasoningEffort, [string, string]> = {
  none: ["关闭", "Off"],
  minimal: ["极低", "Minimal"],
  low: ["低", "Low"],
  medium: ["中", "Medium"],
  high: ["高", "High"],
  xhigh: ["很高", "Extra high"],
  max: ["最高", "Maximum"],
};

export function SharedReasoningSelect({ selected, experts, locale, disabled, onChange }: {
  selected?: ExpertConfig; experts: ExpertConfig[]; locale: Locale; disabled?: boolean; onChange: (id: string) => void;
}) {
  const group = selected?.shared_model_group_id;
  if (!group) return null;
  const options = experts.filter(expert => expert.enabled && expert.shared_model_group_id === group);
  const zh = locale === "zh-CN";
  return <label className="grid min-w-0 gap-1 text-xs">{zh ? "推理强度" : "Reasoning effort"}
    <select className={selectStyle} disabled={disabled || options.length < 2} value={selected.provider_id} onChange={event => onChange(event.target.value)}>
      {options.map(option => <option key={option.provider_id} value={option.provider_id}>
        {option.reasoning_effort ? effortLabels[option.reasoning_effort][zh ? 0 : 1] : (zh ? "默认" : "Default")}
      </option>)}
    </select>
  </label>;
}

export type ModelChoice = { model: string; effort: ReasoningEffort | ""; manual?: boolean };

export function ModelFields({ connection, choice, experts, locale, onChoose, onRefresh, refreshPending }: {
  connection: ByokConnection; choice: ModelChoice; experts: ExpertConfig[]; locale: Locale;
  onChoose: (choice: ModelChoice, complete: boolean) => void; onRefresh?: () => void; refreshPending?: boolean;
}) {
  const zh = locale === "zh-CN";
  const model = choice.model.trim();
  const listed = connection.models.find(entry => entry.id === model);
  const canType = connection.catalog_status !== "ready";
  const manual = canType && (connection.models.length === 0 || choice.manual || Boolean(model && !listed));
  const known = experts.filter(e => e.byok_connection_id === connection.id && e.model === model);
  const options = listed?.reasoning_efforts ?? [...new Set([...(connection.manual_model_efforts?.[model] ?? []),
    ...known.flatMap(e => e.enabled && e.reasoning_effort ? [e.reasoning_effort] : [])])];
  const invalid = Boolean(connection.unavailable_model_ids?.includes(model)
    || (!listed && known.some(e => e.verification_error_code === "byok_model_not_listed"
      || e.verification_error_code === "byok_model_endpoint_unsupported")));
  return <>
    <div className="min-w-0">
      <div className="mb-1 flex items-center justify-between text-xs">
        <span className="model-field-label">{zh ? "模型 ID" : "Model ID"}</span>
        {onRefresh && <button type="button" onClick={onRefresh} disabled={refreshPending} className="inline-flex items-center gap-1 text-primary disabled:opacity-60">
          <RefreshCw size={12} aria-hidden />{zh ? "刷新" : "Refresh"}</button>}
      </div>
      {manual ? <input aria-label={zh ? "模型 ID" : "Model ID"} className={selectStyle} value={choice.model} maxLength={200}
        onChange={e => onChoose({model:e.target.value, effort:"", manual:true}, false)}
        onBlur={() => {if (model && !invalid) onChoose({...choice, model}, true);}}
        onKeyDown={e => {if (e.key === "Enter") {e.preventDefault(); e.currentTarget.blur();}}} />
      : <select aria-label={zh ? "模型 ID" : "Model ID"} className={selectStyle} value={choice.model}
          onChange={e => onChoose({model:e.target.value, effort:""}, Boolean(e.target.value))}>
          <option value="">{zh ? "选择模型" : "Choose a model"}</option>
          {choice.model && !listed && <option disabled value={choice.model}>{choice.model}</option>}
          {sortByName(connection.models, m => m.id).map(m => <option key={m.id}>{m.id}</option>)}
        </select>}
      {invalid && <span role="alert" className="text-xs text-danger">{zh ? "此模型已不在可用目录中。" : "Model unavailable in this catalog."}</span>}
      {canType && connection.models.length > 0 && <button type="button" className="mt-1 text-xs text-primary underline"
        onClick={() => onChoose({model:"", effort:"", manual:!manual},false)}>
        {manual ? (zh ? "从目录选择" : "Choose from catalog") : (zh ? "输入模型 ID" : "Enter ID")}</button>}
    </div>
    <label className="grid min-w-0 content-start gap-1 text-xs">{zh ? "推理强度" : "Reasoning effort"}
      <select className={selectStyle} value={choice.effort} disabled={!model || !options.length || invalid}
        onChange={e => onChoose({...choice, effort:e.target.value as ModelChoice["effort"]},true)}>
        <option value="">{zh ? "服务商默认" : "Provider default"}</option>
        {options.map(e => <option key={e} value={e}>{effortLabels[e][zh ? 0 : 1]}</option>)}
      </select>
    </label>
  </>;
}

interface Props {
  id: string; locale: Locale; connections: ByokConnection[]; experts?: ExpertConfig[]; value?: string;
  disabled?: boolean; allowEmpty?: boolean; placeholder?: string;
  excludedProviderIds?: string[];
  beforeApply?: (providerId: string) => Promise<void>;
  onApplyingChange?: (pending:boolean) => void;
  onChange: (id:string) => void | Promise<void>;
}

type Selection = ModelChoice & { mode:"key"|"preset"; connectionId:string; presetId:string };
function initialSelection(selected?:ExpertConfig, fallbackId = ""):Selection {
  return {mode:selected?.byok_saved_preset === false ? "key" : "preset",
    connectionId:selected?.byok_connection_id ?? "", presetId:selected?.provider_id ?? fallbackId,
    model:selected?.model ?? "", effort:selected?.reasoning_effort ?? ""};
}

export function ByokModelSelect({id, locale, connections, experts=[], value, disabled, allowEmpty,
  placeholder, onChange, onApplyingChange, excludedProviderIds = [], beforeApply}: Props) {
  const zh = locale === "zh-CN";
  const selected = experts.find(e => e.provider_id === value);
  const presets = experts.filter(e => e.enabled && !excludedProviderIds.includes(e.provider_id)
    && (!e.byok_connection_id || e.byok_saved_preset !== false));
  const shared = presets.filter(expert => expert.shared_model_group_id);
  const sharedModels = modelChoices(shared);
  const hasKeys = sharedModels.length > 0 || connections.length > 0;
  const defaultMode = presets.length || !hasKeys ? "preset" : "key";
  const [draft,setDraft] = useState<Selection>(() => selected ? initialSelection(selected)
    : {...initialSelection(undefined, value), mode:value ? "preset" : defaultMode});
  const [error,setError] = useState<string|null>(null);
  const [saving,setSaving] = useState(false);
  const version = useRef(0);
  const applied = useRef(value);
  const previous = useRef(value);
  const changed = useRef(false);
  const writer = useRef(Promise.resolve());
  const pending = useRef(onApplyingChange);
  pending.current = onApplyingChange;
  useEffect(() => () => {version.current++; pending.current?.(false);},[]);
  useEffect(() => {
    if (value === previous.current && (changed.current || !selected)) return;
    previous.current = value;
    if (value === applied.current && changed.current) return;
    version.current++;
    applied.current = value;
    changed.current = false;
    setDraft(initialSelection(selected, value)); setSaving(false); setError(null); pending.current?.(false);
  },[value, selected?.provider_id]);
  useEffect(() => {
    if (value || changed.current) return;
    setDraft(current => current.mode === defaultMode ? current : { ...initialSelection(), mode: defaultMode });
  }, [value, defaultMode]);
  const bind = useBindByokModel();
  const refresh = useRefreshByokConnection();
  const connection = connections.find(c => c.id === draft.connectionId);
  const fixed = experts.find(e => e.provider_id === draft.presetId);
  function change(next:Selection, complete=false, direct?:string) {
    changed.current = true;
    const rev = ++version.current;
    setDraft(next); setError(null); setSaving(false);
    pending.current?.(true);
    if (!complete) return;
    setSaving(true);
    async function apply() {
      try {
        const match = experts.find(e => e.enabled && e.byok_connection_id === next.connectionId && e.model === next.model
          && (e.reasoning_effort || "") === next.effort);
        const result = direct ?? match?.provider_id ?? (await bind.mutateAsync({connectionId:next.connectionId,
          model:next.model.trim(), effort:next.effort || null})).provider_id;
        if (rev !== version.current) return;
        if (excludedProviderIds.includes(result)) {
          setError(zh ? "该模型配置已在另一行使用，请选择其他配置。" : "Another row already uses this model configuration. Choose a different one.");
          return;
        }
        if (beforeApply) {
          await beforeApply(result);
          if (rev !== version.current) return;
        }
        const update = writer.current.catch(() => {}).then(async () => {
          if (rev !== version.current) return;
          applied.current = result;
          await onChange(result);
        });
        writer.current = update;
        await update;
        if (rev === version.current) pending.current?.(false);
      } catch (e) {
        if (rev === version.current) setError(byokError(e,locale));
      } finally {
        if (rev === version.current) setSaving(false);
      }
    }
    void apply();
  }
  const selectingSharedKey = draft.mode === "key" && draft.connectionId === PLATFORM_SHARED_KEY;
  function chooseShared(id: string) {
    const option = shared.find(preset => preset.provider_id === id);
    if (!option) return;
    const next = initialSelection(option);
    change(selectingSharedKey ? { ...next, mode: "key", connectionId: PLATFORM_SHARED_KEY } : next, true, id);
  }

  return <div className="model-fields @container min-w-0">
    <fieldset disabled={disabled} className="grid min-w-0 grid-cols-1 items-start gap-2 @min-[25rem]:grid-cols-2 @min-[50rem]:grid-cols-4">
      <label className="grid min-w-0 gap-1 text-xs">{zh ? "选择方式" : "Select by"}
        <select className={selectStyle} value={draft.mode} onChange={event => {
          const mode = event.target.value as Selection["mode"];
          change({ ...initialSelection(), mode }, mode === "preset" && allowEmpty, "");
        }}>
          <option value="key" disabled={!hasKeys}>{zh ? "API 密钥" : "API key"}</option>
          <option value="preset">{zh ? "模型配置" : "Model preset"}</option>
        </select>
      </label>
      <label className="grid min-w-0 gap-1 text-xs">{draft.mode === "key" ? (zh ? "密钥名称" : "Key name") : (zh ? "配置名称" : "Preset name")}
        <select id={id} className={selectStyle} disabled={draft.mode === "preset" && !presets.length && !draft.presetId}
          value={draft.mode === "key" ? draft.connectionId : (fixed?.shared_model_group_id ?? draft.presetId)}
          onChange={e => {const v=e.target.value;
            if (!v) {change({...initialSelection(),mode:draft.mode},Boolean(allowEmpty),"");return;}
            if (draft.mode==="key") {change({...initialSelection(),mode:"key",connectionId:v});return;}
            const item=presets.find(p=>p.provider_id===v);
            if (item) change({...initialSelection(item),mode:"preset"},true,v);
          }}>
          <option value="" disabled={!allowEmpty}>{placeholder ?? (zh ? "请选择" : "Choose")}</option>
          {draft.mode === "preset" && draft.presetId && !fixed && <option value={draft.presetId} disabled>
            {zh ? "原模型不可用，请重新选择" : "Previous model unavailable; choose again"}
          </option>}
          {draft.mode === "key" ? <>
            {sharedModels.length > 0 && <option value={PLATFORM_SHARED_KEY}>{zh ? "平台共享" : "Platform shared"}</option>}
            {sortByName(connections, byokConnectionLabel).map(c => <option key={c.id} value={c.id} disabled={c.enabled === false}>
              {byokConnectionLabel(c)}{connections.filter(x => byokConnectionLabel(x) === byokConnectionLabel(c)).length > 1 ? " · " + c.id.slice(-6) : ""}
            </option>)}
          </> : modelChoices(presets).map(p => <option key={p.provider_id} value={p.provider_id}>
            {p.shared_model_group_id ? (zh ? "平台共享 · " : "Platform shared · ") : ""}{modelDisplayName(p)}
          </option>)}
        </select>
      </label>
      {connection ? <ModelFields locale={locale} connection={connection} choice={draft} experts={experts}
        onChoose={(choice,complete) => {
          const leavesPreset = draft.mode === "preset" && (choice.model !== fixed?.model || choice.effort !== (fixed.reasoning_effort ?? ""));
          change(leavesPreset ? { ...draft, ...choice, mode: "key", presetId: "" } : { ...draft, ...choice }, complete);
        }}
        onRefresh={() => refresh.mutate(connection.id)} refreshPending={refresh.isPending} /> : <>
        <label className="grid min-w-0 gap-1 text-xs">{zh ? "模型 ID" : "Model ID"}
          {selectingSharedKey ?
            <select className={selectStyle} value={fixed?.shared_model_group_id ?? ""} onChange={event => chooseShared(event.target.value)}>
              <option value="" disabled>{zh ? "选择模型" : "Choose a model"}</option>
              {sharedModels.map(model => <option key={model.provider_id} value={model.provider_id}>{model.model}</option>)}
            </select> :
            <input className={selectStyle} value={fixed?.model ?? ""} disabled={!fixed} readOnly />}
        </label>
        {fixed?.shared_model_group_id ?
          <SharedReasoningSelect selected={fixed} experts={shared} locale={locale} onChange={chooseShared} /> :
          <label className="grid min-w-0 gap-1 text-xs">{zh ? "推理强度" : "Reasoning effort"}
            <select className={selectStyle} disabled={!fixed} value={fixed?.provider_id ?? ""} onChange={event => {
              const preset = presets.find(item => item.provider_id === event.target.value);
              if (preset) change(initialSelection(preset), true, preset.provider_id);
            }}>
              {!fixed && <option value="">{zh ? "默认" : "Default"}</option>}
              {fixed && presets.filter(preset => preset.provider_id === fixed.provider_id ||
                (fixed.is_shared && preset.is_shared && preset.model === fixed.model)).map(preset =>
                <option key={preset.provider_id} value={preset.provider_id}>
                  {preset.reasoning_effort ? effortLabels[preset.reasoning_effort][zh ? 0 : 1] : (zh ? "服务商默认" : "Provider default")}
                </option>)}
            </select>
          </label>}
      </>}
    </fieldset>
    {connection && refresh.variables === connection.id && (
      refresh.isPending ? <span role="status" className="text-xs text-muted-foreground">{zh ? "正在刷新模型目录…" : "Refreshing model catalog…"}</span>
        : refresh.isError ? <p role="alert" className="mt-1 text-xs text-danger">{byokError(refresh.error, locale)}</p>
        : refresh.data && <span role="status" className="text-xs text-muted-foreground">{byokCatalogLabel(connection.catalog_status, locale)}</span>
    )}
    {saving && <span role="status" className="text-xs text-muted-foreground">{zh?"正在选择模型…":"Selecting model…"}</span>}
    {error && <p role="alert" className="mt-1 text-xs text-danger">{error}</p>}
  </div>;
}
