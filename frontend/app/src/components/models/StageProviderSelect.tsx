import { useByokConnections } from "@/api/hooks/byok";
import { ByokModelSelect, SharedReasoningSelect } from "@/components/models/ByokModelSelect";
import { ProviderIcon } from "@/components/models/ProviderIcon";
import { cn } from "@/lib/cn";
import { enabledStageProviders, modelChoices, modelDisplayName, modelSecondaryLabel, sortByProvider } from "@/lib/modelPresentation";
import type { ExpertConfig } from "@/types";

function FixedStageProviderSelect({
  id,
  label,
  hint,
  experts,
  value,
  disabled = false,
  locale,
  onChange,
  className,
  placeholder,
  allowEmpty = false,
}: {
  id: string;
  label: string;
  hint: string;
  experts: ExpertConfig[];
  value: string;
  disabled?: boolean;
  locale: "zh-CN" | "en-US";
  onChange: (providerId: string) => void;
  className?: string;
  placeholder?: string;
  allowEmpty?: boolean;
}) {
  const selected = experts.find((expert) => expert.provider_id === value);
  const zh = locale === "zh-CN";

  return (
    <section className={cn("model-fields rounded-[10px] border bg-card px-4 py-3", className)}>
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div className="min-w-0">
          <label htmlFor={id} className="text-sm font-semibold text-foreground">
            {label}
          </label>
          <p className="mt-1 text-xs leading-5 text-muted-foreground">{hint}</p>
        </div>
        <div className="flex w-full min-w-0 items-center gap-2 sm:w-[360px]">
          {selected ? <ProviderIcon providerType={selected.provider_type || "unknown"} /> : null}
          <select
            id={id}
            value={selected?.shared_model_group_id ?? value}
            disabled={disabled || experts.length === 0}
            onChange={(event) => onChange(event.target.value)}
            className="h-10 min-w-0 flex-1 rounded-[7px] border bg-background px-3 text-sm font-semibold text-foreground outline-none focus:border-primary focus:ring-2 focus:ring-primary/15 disabled:cursor-not-allowed disabled:opacity-60"
          >
            {(!value || allowEmpty) && experts.length > 0 ? <option value="" disabled={!allowEmpty}>{placeholder ?? (zh ? "正在选择默认模型…" : "Selecting the default model…")}</option> : null}
            {value && !selected ? <option value={value} disabled>{zh ? "原模型不可用，请重新选择" : "Previous model unavailable; choose again"}</option> : null}
            {experts.length === 0 ? (
              <option value="">{allowEmpty && placeholder ? placeholder : (zh ? "暂无已启用模型" : "No enabled model")}</option>
            ) : null}
            {sortByProvider(modelChoices(experts)).map((expert) => (
              <option key={expert.provider_id} value={expert.provider_id}>
                {safeModelDisplayName(expert)}{!expert.is_shared ? ` · ${safeModelSecondaryLabel(expert)}` : ""}
                {expert.provider_kind === "ocr" ? " · OCR" : ""}
                {expert.is_default ? (zh ? " · 默认" : " · Default") : ""}
              </option>
            ))}
          </select>
          <SharedReasoningSelect selected={selected} experts={experts} locale={locale} disabled={disabled} onChange={onChange} />
        </div>
      </div>
    </section>
  );
}

function safeModelDisplayName(expert: ExpertConfig) {
  return modelDisplayName({
    ...expert,
    provider_type: expert.provider_type || "unknown",
    model: expert.model || expert.provider_id,
  });
}

function safeModelSecondaryLabel(expert: ExpertConfig) {
  return modelSecondaryLabel({
    ...expert,
    provider_type: expert.provider_type || "unknown",
    model: expert.model || expert.provider_id,
  });
}


type StageProviderSelectProps = Parameters<typeof FixedStageProviderSelect>[0] & { allowByok?: boolean; onApplyingChange?: (pending: boolean) => void };

export function StageProviderSelect({ experts, ...props }: StageProviderSelectProps) {
  const enabled = enabledStageProviders(experts, "recognition");
  return props.allowByok ? <StageConnectionSelect {...props} experts={enabled} /> : <FixedStageProviderSelect {...props} experts={enabled} />;
}

function StageConnectionSelect(props: StageProviderSelectProps) {
  const byok = useByokConnections();
  const connections = byok.data?.filter((connection) => connection.enabled !== false) ?? [];
  if (!connections.length && !props.experts.some(expert => expert.shared_model_group_id || (expert.scope === "owner" && expert.editable))) {
    return <FixedStageProviderSelect {...props} />;
  }
  return <section className={cn("grid min-w-0 gap-3 rounded-[10px] border bg-card px-4 py-3", props.className)}>
    <div className="min-w-0">
      <h3 className="text-lg font-semibold">{props.label}</h3>
      {props.hint ? <p className="mt-1 text-xs leading-5 text-muted-foreground">{props.hint}</p> : null}
    </div>
    <ByokModelSelect
      id={props.id}
      locale={props.locale}
      connections={connections}
      experts={sortByProvider(props.experts)}
      value={props.value}
      disabled={props.disabled}
      onChange={props.onChange}
      onApplyingChange={props.onApplyingChange}
      allowEmpty={props.allowEmpty}
      placeholder={props.placeholder}
    />
  </section>;
}
