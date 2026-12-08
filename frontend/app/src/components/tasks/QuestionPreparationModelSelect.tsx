import { useEffect, useState } from "react";
import { useDraftProtection } from "@/hooks/useDraftProtection";
import { ReviewSaveButton } from "./ReviewConfirmation";
import { Link, useParams } from "react-router-dom";
import { getAPIErrorCode } from "@/api/client";
import { ByokModelSelect } from "@/components/models/ByokModelSelect";
import { useByokConnections } from "@/api/hooks/byok";
import { useStageProviders } from "@/api/hooks/experts";
import { enabledStageProviders, modelDisplayName, sortByProvider } from "@/lib/modelPresentation";

const MODEL_ERRORS = new Set([
  "no_provider_configured", "recognition_provider_not_enabled", "provider_not_enabled",
  "provider_auth_failed", "provider_permission_denied", "provider_credentials_unavailable", "provider_credentials_required",
  "provider_quota_exceeded", "provider_zero_quota", "provider_daily_quota_exceeded", "shared_pool_daily_limit_reached", "shared_pool_sol_daily_limit_reached",
  "shared_pool_weekly_limit_reached", "shared_pool_budget_pending", "shared_pool_usage_unavailable", "shared_pool_billing_unavailable", "shared_pool_request_too_large",
  "provider_model_not_found", "provider_model_or_endpoint_not_found", "provider_request_failed", "provider_upstream_unavailable",
]);
export const isQuestionModelError = (error: unknown) => MODEL_ERRORS.has(getAPIErrorCode(error) ?? "");

export function QuestionPreparationModelSelect({ locale, value, onChange, disabled, onApplyingChange }: {
  locale: string; value?: string | null; onChange: (value: string) => void | Promise<void>; disabled: boolean; onApplyingChange?: (pending: boolean) => void;
}) {
  const providers = useStageProviders();
  const connections = useByokConnections().data?.filter((connection) => connection.enabled !== false);
  const zh = locale === "zh-CN";
  const models = sortByProvider(enabledStageProviders(providers.data, "llm"));
  const selected = (value?.startsWith("ocr:") ? null : value) || models.find(model => model.is_default)?.provider_id || "";
  const [candidate, setCandidate] = useState<string | null>(null);
  const [binding, setBinding] = useState(false);
  const choice = candidate ?? selected;
  const dirty = choice !== selected;
  const draft = useDraftProtection({ scope: `question-model:${useParams().taskId}`, value: { providerId: choice },
    baseline: { providerId: selected }, version: selected, busy: disabled || binding,
    onRestore: restored => setCandidate(restored.providerId === selected ? null : restored.providerId) });
  useEffect(() => {
    onApplyingChange?.(binding || dirty || draft.formalPending);
    return () => onApplyingChange?.(false);
  }, [binding, dirty, draft.formalPending, onApplyingChange]);
  async function save() {
    try {
      if (await draft.runFormal(() => Promise.resolve(onChange(choice)), { providerId: choice })) setCandidate(null);
    } catch { /* The parent displays the actionable provider error and retains the selection. */ }
  }
  return <div className="flex min-w-0 flex-wrap items-center gap-2" id="question-model-control">
    {connections?.length || models.some(model => model.shared_model_group_id || (model.scope === "owner" && model.editable)) ? <div className="grid w-full min-w-0 gap-2">
      <span className="text-sm font-medium">{zh ? "题目准备模型" : "Question preparation model"}</span>
      <ByokModelSelect onApplyingChange={setBinding} id="question-preparation-model" locale={zh ? "zh-CN" : "en-US"}
        connections={connections ?? []} experts={models} value={choice} onChange={setCandidate}
        disabled={disabled || providers.isPending} />
    </div> : <>
      <label htmlFor="question-preparation-model" className="text-sm font-medium">{zh ? "题目准备模型" : "Question preparation model"}</label>
      <select id="question-preparation-model" value={choice} onChange={event => setCandidate(event.target.value)}
        disabled={disabled || providers.isPending || !models.length}
        className="h-10 max-w-full rounded-md border bg-background px-3 text-sm outline-none focus:border-primary focus:ring-2 focus:ring-primary/20 sm:max-w-72">
        {!models.some(model => model.provider_id === selected) ? <option value={selected} disabled>{zh ? "选择模型" : "Choose a model"}</option> : null}
        {models.map(model => <option key={model.provider_id} value={model.provider_id}>{modelDisplayName(model)}</option>)}
      </select>
    </>}
    <ReviewSaveButton locale={locale} dirty={dirty} pending={draft.formalPending} disabled={disabled || binding || Boolean(draft.conflict)} onClick={() => void save()} />
    <Link to="/settings/byok" className="text-xs text-primary underline">{zh ? "管理模型" : "Manage models"}</Link>
    {providers.isError ? <button type="button" onClick={() => void providers.refetch()} className="text-xs text-primary underline">{zh ? "重新加载" : "Reload"}</button> : null}
  </div>;
}
