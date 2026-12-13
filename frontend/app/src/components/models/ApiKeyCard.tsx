import { useState, type ReactNode } from "react";
import { ChevronDown, ChevronRight, KeyRound, Pencil, Plus, Trash2 } from "lucide-react";
import { useBindByokModel } from "@/api/hooks/byok";
import { byokCatalogLabel, byokConnectionLabel, byokError, ModelFields, type ModelChoice } from "./ByokModelSelect";
import type { ByokConnection, ExpertConfig } from "@/types";

type Props = { connection:ByokConnection; experts:ExpertConfig[]; locale:"zh-CN"|"en-US"; expanded:boolean;
  disabled:boolean; onToggle:()=>void; onEdit:()=>void; onDelete:()=>void; onRefresh:()=>void;
  children:ReactNode; feedback?:ReactNode; editPreset?:ExpertConfig; onCloseEdit:()=>void };
const smallButton = "inline-flex h-8 min-w-8 items-center justify-center gap-1 rounded-md px-2 text-xs font-medium text-muted-foreground hover:bg-muted hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring";
const inputClass = "h-9 w-full rounded-md border bg-background px-2 text-sm";

export function ApiKeyCard({connection,experts,locale,expanded,disabled,onToggle,onEdit,onDelete,onRefresh,children,feedback,editPreset,onCloseEdit}:Props) {
  const zh=locale==="zh-CN";
  const [adding,setAdding]=useState(false);
  const btnEdit=zh?"编辑密钥":"Edit key", btnDel=zh?"删除密钥":"Delete key";
  return <article className="min-w-0 border-t">
    <div className="flex items-center gap-2 px-4 py-3">
      <button type="button" aria-expanded={expanded} aria-controls={"models-"+connection.id} onClick={onToggle}
        className="flex min-w-0 flex-1 items-center gap-3 rounded-md text-left focus-visible:ring-2 focus-visible:ring-ring">
        <span className="rounded-lg bg-blue-50 p-2 text-primary dark:bg-blue-950"><KeyRound size={17} /></span>
        <span className="min-w-0"><strong className="block truncate text-lg">{byokConnectionLabel(connection)}</strong>
          <span className="block break-all text-xs text-muted-foreground">{connection.endpoint_identity}</span></span>
        <span className="ml-auto whitespace-nowrap text-xs text-muted-foreground">{experts.filter(e=>e.byok_saved_preset!==false).length} {zh?"个配置":"presets"}</span>
        {expanded?<ChevronDown size={16}/>:<ChevronRight size={16}/>}
      </button>
      <button type="button" title={btnEdit} aria-label={btnEdit} className={smallButton} disabled={disabled} onClick={onEdit}><Pencil size={15}/></button>
      <button type="button" title={btnDel} aria-label={btnDel} className={smallButton+" hover:text-danger"} disabled={disabled} onClick={onDelete}><Trash2 size={15}/></button>
    </div>
    {feedback}
    {expanded && <div id={"models-"+connection.id} className="min-w-0 border-t bg-muted/15 px-3 py-3 sm:px-4">
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <span className="text-xs text-muted-foreground">{connection.catalog_status === "ready" ? (zh ? `${connection.models.length} 个可选模型` : `${connection.models.length} ${connection.models.length === 1 ? "model" : "models"} available`) : byokCatalogLabel(connection.catalog_status,locale)}</span>
        <button type="button" className={smallButton+" border bg-card text-primary"} disabled={disabled} onClick={()=>{onCloseEdit();setAdding(true);}}>
          <Plus size={14}/>{zh?"添加模型配置":"Add model preset"}</button>
      </div>
      {(adding||editPreset) && <PresetForm key={editPreset?.provider_id ?? "new"} connection={connection} experts={experts}
        locale={locale} existing={editPreset} onRefresh={onRefresh} onClose={()=>{setAdding(false);onCloseEdit();}} />}
      {children}
    </div>}
  </article>;
}

function PresetForm({connection,experts,locale,existing,onRefresh,onClose}:Pick<Props,"connection"|"experts"|"locale"|"onRefresh"> &
    {existing?:ExpertConfig; onClose:()=>void}) {
  const zh=locale==="zh-CN";
  const [choice,setChoice]=useState<ModelChoice>({model:existing?.model??"",effort:existing?.reasoning_effort??""});
  const [name,setName]=useState(existing?.configured_display_name??"");
  const [rpm,setRpm]=useState<string | null>(existing?.rpm?String(existing.rpm):"");
  const [limit,setLimit]=useState<string | null>(existing?.concurrency_limit?String(existing.concurrency_limit):"");
  const [error,setError]=useState("");
  const bind=useBindByokModel();
  const limits = [
    { id: "rpm", label: "RPM", value: rpm, setValue: setRpm, max: 10000 },
    { id: "concurrency", label: zh ? "最大并发" : "Maximum concurrency", value: limit, setValue: setLimit, max: 50 },
  ].map(field => ({
    ...field,
    invalid: field.value !== "" && (field.value === null || !/^\d+$/.test(field.value) ||
      Number(field.value) < 1 || Number(field.value) > field.max),
  }));
  const invalidLimits = limits.some(field => field.invalid);
  function pick(next:ModelChoice) {
    if(next.model!==choice.model) {
      const known=experts.find(e=>e.model===next.model);
      setRpm(known?.rpm?String(known.rpm):"");setLimit(known?.concurrency_limit?String(known.concurrency_limit):"");
    }
    setChoice(next);
  }
  return <form className="model-fields mb-3 grid gap-3 rounded-lg border bg-card p-3 sm:grid-cols-2 lg:grid-cols-3"
    onSubmit={async e=>{e.preventDefault();setError("");
      if (invalidLimits) return;
      try {await bind.mutateAsync({connectionId:connection.id,model:choice.model.trim(),effort:choice.effort||null,
        preset:{name,rpm:Number(rpm),concurrencyLimit:Number(limit)}});onClose();}
      catch(cause){setError(byokError(cause,locale));}
    }}>
    <label className="grid gap-1 text-xs">{zh?"配置名称":"Preset name"}<input maxLength={120} className={inputClass}
      value={name} placeholder={zh?"选填，例如「代数精批」":"Optional, e.g. Algebra grading"} onChange={e=>setName(e.target.value)} /></label>
    {existing ? <div className="self-end rounded-md border bg-muted/30 px-3 py-2 text-sm sm:col-span-2">{existing.model} · {existing.reasoning_effort ?? (zh?"服务商默认":"Provider default")}</div>
      : <ModelFields connection={connection} choice={choice} experts={experts} locale={locale} onChoose={pick} onRefresh={onRefresh}/>}
    {limits.map(({ id, label, value, setValue, max, invalid }) => {
      const inputId = `model-limit-${connection.id}-${id}`;
      return <div key={id} className="grid gap-1">
        <div className="flex flex-wrap items-baseline gap-x-2">
          <label htmlFor={inputId}>{label}</label>
          <span id={inputId + "-hint"} className={`text-xs ${invalid ? "text-danger" : "text-muted-foreground"}`}>
            {zh ? `${invalid ? "请输入 " : ""}1–${max} 的整数`
              : `${invalid ? "Enter a whole number" : "Whole numbers"} from 1 to ${max}`}
          </span>
        </div>
        <input id={inputId} className={inputClass} type="number" min={1} max={max} step={1} inputMode="numeric"
          placeholder={zh ? "自动" : "Automatic"} value={value ?? ""} aria-invalid={invalid}
          aria-describedby={inputId + "-hint"} onInput={e => {
            const input = e.currentTarget;
            // An unfinished number (e.g. "-") and an empty field both expose an empty value.
            setValue(input.validity.badInput ? null : input.value);
          }}/>
      </div>;
    })}
    <p className="self-end text-xs leading-5 text-muted-foreground">{zh?"同一模型的各档推理强度共用这两个上限。留空即可自动调节。":"These limits apply at every reasoning level. Leave either field blank to adjust it automatically."}</p>
    {error && <p role="alert" className="text-xs text-danger">{error}</p>}
    <div className="col-span-full flex justify-end gap-2">
      <button type="button" className={smallButton} onClick={onClose}>{zh?"取消":"Cancel"}</button>
      <button type="submit" disabled={invalidLimits || bind.isPending || !choice.model.trim() || Boolean(connection.unavailable_model_ids?.includes(choice.model.trim()))} className="rounded-md bg-primary px-3 py-1.5 text-sm font-semibold text-white disabled:opacity-50">
        {existing?(zh?"保存配置":"Save preset"):(zh?"添加配置":"Add preset")}</button>
    </div>
  </form>;
}
