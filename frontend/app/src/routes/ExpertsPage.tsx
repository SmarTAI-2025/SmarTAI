import { useDraftProtection } from "@/hooks/useDraftProtection";
import { useDraftOwner } from "@/hooks/useDraftProtection";
import { rememberImageReturn } from "@/lib/imageRecoveryNavigation";
import {
  AlertTriangle,
  ArrowLeft,
  CheckCircle2,
  ChevronDown,
  ScanText,
  ExternalLink,
  Loader2,
  Pencil,
  Plus,
  Power,
  RefreshCw,
  ShieldCheck,
  Star,
  Trash2,
} from "lucide-react";
import { ModelQuotaCard } from "@/components/ModelQuotaCard";
import { useEffect, useState, type FormEvent } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { toast } from "sonner";
import { getAPIErrorCode, normalizeAPIError } from "@/api/client";
import {
  useBaiduOCRConfiguration,
  useDeleteBaiduOCRCredentials,
  useExperts,
  useProviderCatalog,
  useRemoveExpert,
  useSelectExpert,
  useSetDefaultExpert,
  useUpdateExpert,
  useSaveBaiduOCRCredentials,
  useVerifyBaiduOCRCredentials,
  useVerifyExpert,
  useVerifyExpertImage,
} from "@/api/hooks";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { removeByokConnection } from "@/api/experts";
import { expertKeys } from "@/api/hooks/keys";
import { useByokConnections, useRefreshByokConnection, useSaveByokConnection } from "@/api/hooks/byok";
import { ApiKeyCard } from "@/components/models/ApiKeyCard";
import { byokCatalogLabel, byokConnectionLabel, byokError } from "@/components/models/ByokModelSelect";
import { LibraryDialog } from "@/components/knowledge-base/LibraryDialog";
import { StageProviderSelect } from "@/components/models/StageProviderSelect";
import { ProviderIcon } from "@/components/models/ProviderIcon";
import { Button } from "@/components/ui/Button";
import { Field } from "@/components/ui/Field";
import { Input } from "@/components/ui/Input";
import { useI18n } from "@/i18n/I18nProvider";
import { cn } from "@/lib/cn";
import {
  modelChoices, modelDisplayName,
  modelSecondaryLabel,
  sortByName, sortByProvider,
} from "@/lib/modelPresentation";
import type {
  ByokConnection,
  ExpertConfig,
  ProviderCatalogItem,
  ProviderType,
  UpdateExpertRequest,
  WireProtocol,
} from "@/types";

const providerOptions: Array<{ value: ProviderType; label: string; defaultModel: string }> = [
  { value: "gemini", label: "Google Gemini", defaultModel: "gemini-3.5-flash-lite" },
  { value: "openai", label: "GPT (OpenAI)", defaultModel: "gpt-6-luna" },
  { value: "anthropic", label: "Anthropic Claude", defaultModel: "claude-sonnet-5-5" },
  { value: "xai", label: "xAI Grok", defaultModel: "grok-4.7" },
  { value: "deepseek", label: "DeepSeek", defaultModel: "deepseek-flash" },
  { value: "zhipu", label: "Zhipu (智谱)", defaultModel: "glm-5.3-flash" },
  { value: "moonshot", label: "Kimi (Moonshot)", defaultModel: "kimi-k3" },
  { value: "qwen", label: "Qwen (通义千问)", defaultModel: "qwen3.8-flash" },
  { value: "tencent", label: "腾讯混元 (TokenHub)", defaultModel: "hy3" },
  { value: "doubao", label: "豆包 (火山方舟)", defaultModel: "doubao-seed-2-1-lite-260915" },
  { value: "minimax", label: "MiniMax", defaultModel: "MiniMax-M3" },
];

type EditorTarget =
  | { mode: "add" }
  | { mode: "edit"; expert: ExpertConfig }
  | { mode: "connection"; connection: ByokConnection };

type Confirmation =
  | { kind: "verify" | "verifyImage"; expert: ExpertConfig }
  | { kind: "delete"; expert: ExpertConfig };

interface ExpertFormValue {
  provider: ProviderType;
  apiKey: string;
  model: string;
  baseUrl: string;
  wireProtocol: WireProtocol | null;
  displayName: string;
  rpm: number;
}

function isSharedModel(expert: ExpertConfig) {
  return expert.is_shared || expert.scope === "shared" || expert.provider_type === "platform";
}

export function ExpertsPage({ student = false }: { student?: boolean }) {
  const location = useLocation();
  const navigate = useNavigate();
  const { locale } = useI18n();
  const zh = locale === "zh-CN";
  const expertsQuery = useExperts(true, 15_000);
  const catalogQuery = useProviderCatalog();
  const connectionsQuery = useByokConnections();
  const saveConnection = useSaveByokConnection();
  const [expandedKeys, setExpandedKeys] = useState<string[]>([]);
  const [editPreset, setEditPreset] = useState<ExpertConfig>();
  const queryClient = useQueryClient();
  const refreshConnection = useRefreshByokConnection();
  const removeConnection = useMutation({
    mutationFn: removeByokConnection,
    onSuccess: () => queryClient.invalidateQueries({ queryKey: expertKeys.all }),
  });
  const [confirmConnection, setConfirmConnection] = useState<ByokConnection | null>(null);
  const [connectionErrors, setConnectionErrors] = useState<Record<string, string | undefined>>({});
  function setConnectionError(id: string, message?: string) {
    setConnectionErrors(previous => ({ ...previous, [id]: message }));
  }
  const updateExpert = useUpdateExpert();
  const selectExpert = useSelectExpert();
  const setDefaultExpert = useSetDefaultExpert();
  const verifyExpert = useVerifyExpert();
  const verifyImage = useVerifyExpertImage();
  const recoveryParams = new URLSearchParams(location.search);
  const recovery = recoveryParams.get("imageRecovery") === "1";
  const targetId = recoveryParams.get("providerId");
  const [returnModel, setReturnModel] = useState(targetId ?? "");
  const [applyingReturnModel, setApplyingReturnModel] = useState(false);
  const owner = useDraftOwner();
  function chooseReturnModel(model: string) {
    setReturnModel(model);
    const path = safeExpertsReturnTo(recoveryParams.get("returnTo"));
    if (recovery && path) rememberImageReturn(owner, path, model);
  }
  useEffect(() => {
    if (targetId) Array.from(document.querySelectorAll<HTMLElement>("[data-image-provider]"))
      .find(element => element.dataset.imageProvider === targetId && element.getClientRects().length > 0)
      ?.scrollIntoView?.({ block: "center" });
  }, [targetId, expertsQuery.data]);
  const removeExpert = useRemoveExpert();
  const [editor, setEditor] = useState<EditorTarget | null>(null);
  const [confirmation, setConfirmation] = useState<Confirmation | null>(null);

  // The list holds each model's last pass. Only overlay a current unsuccessful attempt.
  const allExperts = sortByProvider(expertsQuery.data ?? []).map(expert => {
    const result = verifyImage.variables === expert.provider_id ? verifyImage.data : undefined;
    if (!result || result.image_capability_status === "passed") return expert;
    const previousPass = expert.image_capability_status === "passed" ? expert.image_checked_at : null;
    if (previousPass && result.image_checked_at && Date.parse(previousPass) > Date.parse(result.image_checked_at)) return expert;
    return { ...expert, previousPass, image_capability_status: result.image_capability_status,
      image_checked_at: result.image_checked_at, image_reason: result.image_reason };
  });
  const experts = modelChoices(allExperts).filter(e => !e.byok_connection_id || e.byok_saved_preset !== false);
  const sharedModels = experts.filter(e => isSharedModel(e) && e.enabled);
  const standalonePersonalModels = experts.filter(e => !isSharedModel(e) && !e.byok_connection_id);
  const enabledCount = experts.filter((expert) => expert.enabled).length;
  const verifiedCount = experts.filter(
    (expert) => expert.verification_status === "verified",
  ).length;
  const failedCheckCount = experts.filter(
    (expert) => expert.verification_status === "failed",
  ).length;
  const returnTo = safeExpertsReturnTo(new URLSearchParams(location.search).get("returnTo"));
  const controlsPending =
    saveConnection.isPending ||
    refreshConnection.isPending ||
    removeConnection.isPending ||
    updateExpert.isPending ||
    selectExpert.isPending ||
    setDefaultExpert.isPending ||
    removeExpert.isPending;
  const verificationPending = verifyExpert.isPending || verifyImage.isPending;

  async function handleSave(value: ExpertFormValue) {
    if (!editor) return;
    try {
      if (editor.mode !== "edit") {
        const saved = await saveConnection.mutateAsync({
          id: editor.mode === "connection" ? editor.connection.id : undefined,
          request: {
            provider_type: value.provider, api_key: value.apiKey,
            base_url: value.baseUrl || null, wire_protocol: value.wireProtocol,
            display_name: value.displayName || null,
          },
        });
        setConnectionError(saved.id);
        setExpandedKeys(keys => [...new Set([...keys, saved.id])]);
        toast.success(zh ? "API 密钥已保存" : "API key saved", {
          description: byokCatalogLabel(saved.catalog_status, locale),
        });
      } else {
        const request: UpdateExpertRequest = {
          api_key: value.apiKey || null,
          model: value.model,
          base_url: value.baseUrl || null,
          wire_protocol: value.wireProtocol,
          display_name: value.displayName || null,
          rpm: value.rpm,
        };
        await updateExpert.mutateAsync({
          providerId: editor.expert.provider_id,
          request,
        });
        toast.success(zh ? "模型配置已更新" : "Model configuration updated", {
          description: value.displayName || value.model,
        });
      }
      verifyImage.reset();
      setEditor(null);
    } catch (error) {
      const message = getAPIErrorCode(error)?.startsWith("byok_") ? byokError(error, locale) : safeExpertError(error, locale);
      toast.error(
        editor.mode === "add"
          ? zh
            ? "添加失败"
            : "Unable to add configuration"
          : zh
            ? "保存失败"
            : "Unable to save configuration",
        { description: message },
      );
      throw error;
    }
  }

  async function handleToggle(expert: ExpertConfig) {
    if (isSharedModel(expert) || (expert.editable === false && !expert.byok_connection_id)) {
      toast.info(zh ? "平台托管模型为只读配置。" : "Platform-managed models are read-only.");
      return;
    }
    try {
      const enabled = !expert.enabled;
      await selectExpert.mutateAsync({ providerId: expert.provider_id, enabled });
      toast.success(
        enabled
          ? zh
            ? "配置已启用"
            : "Configuration enabled"
          : zh
            ? "配置已停用"
            : "Configuration disabled",
        { description: modelDisplayName(expert) },
      );
    } catch (error) {
      toast.error(zh ? "无法更新启用状态" : "Unable to update status", {
        description: safeExpertError(error, locale),
      });
    }
  }

  async function handleSetDefault(expert: ExpertConfig) {
    if (!expert.enabled || expert.is_default) return;
    try {
      await setDefaultExpert.mutateAsync(expert.provider_id);
      if (recovery) chooseReturnModel(expert.provider_id);
      toast.success(zh ? "默认模型已更新" : "Default model updated", {
        description: modelDisplayName(expert),
      });
    } catch (error) {
      toast.error(zh ? "无法设置默认模型" : "Unable to set default model", {
        description: safeExpertError(error, locale),
      });
    }
  }

  async function handleConfirm() {
    if (!confirmation) return;
    const target = confirmation;
    setConfirmation(null);
    if (target.kind === "delete") {
      try {
        await removeExpert.mutateAsync(target.expert.provider_id);
        toast.success(zh ? "模型配置已删除" : "Model configuration deleted", {
          description: modelDisplayName(target.expert),
        });
      } catch (error) {
        toast.error(zh ? "删除失败" : "Unable to delete configuration", {
          description: safeExpertError(error, locale),
        });
      }
      return;
    }

    if (target.kind === "verifyImage") {
      try {
        await verifyImage.mutateAsync(target.expert.provider_id);
      } catch (error) {
        toast.error(safeExpertError(error, locale));
      }
      return;
    }

    try {
      await verifyExpert.mutateAsync(target.expert.provider_id);
      toast.success(zh ? "连通性验证通过" : "Connectivity check passed", {
        description: modelDisplayName(target.expert),
      });
    } catch (error) {
      toast.error(zh ? "验证未通过" : "Verification did not pass", {
        description: safeExpertError(error, locale),
      });
    }
  }

  function renderModels(rows: ExpertConfig[], shared = false) {
    return (
<>
            <div className="hidden overflow-x-auto sm:block">
              <table className="w-full min-w-[980px] table-fixed border-collapse text-left text-sm">
                <colgroup>
                  <col className="w-[28%]" />
                  <col className="w-[9%]" />
                  <col className="w-[16%]" />
                  <col className="w-[16%]" />
                  <col className="w-[13%]" />
                  <col className="w-[18%]" />
                </colgroup>
                <thead className="h-10 bg-slate-50 text-xs text-slate-500 dark:bg-slate-900/45 dark:text-slate-400">
                  <tr>
                    <th className="px-5 align-middle font-medium">
                      {shared ? (zh ? "模型" : "Model") : (zh ? "服务商与模型" : "Provider & model")}
                    </th>
                    <th className="px-3 text-center align-middle font-medium">
                      {zh ? "配置状态" : "Configuration"}
                    </th>
                    <th className="px-3 text-center align-middle font-medium">
                      {zh ? "文本测试" : "Text test"}
                    </th>
                    <th className="px-3 text-center align-middle font-medium">
                      {zh ? "图像测试" : "Image test"}
                    </th>
                    <th className="px-3 text-center align-middle font-medium">
                      {zh ? "调用限制" : "Limits"}
                    </th>
                    <th className="px-5 text-center align-middle font-medium">
                      {zh ? "操作" : "Actions"}
                    </th>
                  </tr>
                </thead>
                <tbody>
                  {rows.map((expert) => (
                    <ExpertTableRow
                      key={expert.provider_id}
                      expert={expert}
                      locale={locale}
                      disabled={controlsPending}
                      verificationDisabled={controlsPending || verificationPending}
                      onEdit={() => expert.byok_connection_id ? setEditPreset(expert) : setEditor({ mode: "edit", expert })}
                      onToggle={() => void handleToggle(expert)}
                      onVerify={() => setConfirmation({ kind: "verify", expert })}
                      onVerifyImage={() => setConfirmation({ kind: "verifyImage", expert })}
                      onSetDefault={() => void handleSetDefault(expert)}
                      onDelete={() => setConfirmation({ kind: "delete", expert })}
                    />
                  ))}
                </tbody>
              </table>
            </div>
            <div className="divide-y sm:hidden">
              {rows.map((expert) => (
                <ExpertMobileRow
                  key={expert.provider_id}
                  expert={expert}
                  locale={locale}
                  disabled={controlsPending}
                  verificationDisabled={controlsPending || verificationPending}
                  onEdit={() => expert.byok_connection_id ? setEditPreset(expert) : setEditor({ mode: "edit", expert })}
                  onToggle={() => void handleToggle(expert)}
                  onVerify={() => setConfirmation({ kind: "verify", expert })}
                  onVerifyImage={() => setConfirmation({ kind: "verifyImage", expert })}
                  onSetDefault={() => void handleSetDefault(expert)}
                  onDelete={() => setConfirmation({ kind: "delete", expert })}
                />
              ))}
            </div>
          </>
    );
  }

  return (
    <div className="grid min-w-0 grid-cols-1 gap-5">
      <header className="flex flex-col gap-4 border-b pb-4 sm:flex-row sm:items-end sm:justify-between">
        <div>
          <h1 className="text-[26px] font-semibold tracking-tight">
            {zh ? "模型与 BYOK" : "Models & BYOK"}
          </h1>
          <p className="mt-1 max-w-3xl text-sm leading-6 text-muted-foreground">
            {zh
              ? "查看免费共享模型，或添加自己的 API 密钥。"
              : "Browse free shared models or add your own API keys."}
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          {returnTo ? (
            <Button
              type="button"
              variant="secondary"
              disabled={recovery && applyingReturnModel}
              onClick={() => navigate(returnTo, { state: { ...location.state, ...(recovery ? { imageRecoveryModel: returnModel } : {}) } })}
            >
              <ArrowLeft aria-hidden="true" size={16} />
              {recovery ? (zh ? "返回上传页面继续识别" : "Return to upload and continue") : zh ? "返回任务" : "Back to task"}
            </Button>
          ) : null}
          <Button
            type="button"
            disabled={catalogQuery.isLoading || catalogQuery.isError}
            onClick={() => setEditor({ mode: "add" })}
          >
            <Plus aria-hidden="true" size={16} />
            {zh ? "添加 API 密钥" : "Add API key"}
          </Button>
        </div>
      </header>

      {recovery && returnTo ? <div className="mb-5 rounded-lg border bg-card p-4">
        <p className="mb-3 text-sm">{zh ? "验证或选择模型后，返回上传页面并主动点击原有下一步识别。暂存的文件和填写内容会恢复。" : "After verifying or choosing a model, return and click the original recognition action. Saved files and fields will be restored."}</p>
        <StageProviderSelect allowByok onApplyingChange={setApplyingReturnModel} id="recovery-model" label={zh ? "继续识别所用模型" : "Model for continuing"} experts={allExperts} hint={zh ? "保留最新选择，返回后不自动识别。" : "Keeps your latest selection; no automatic recognition."} locale={locale} value={returnModel} onChange={chooseReturnModel} disabled={controlsPending} />
      </div> : null}
      <section
        aria-label={zh ? "模型配置概览" : "Model configuration overview"}
        className="grid grid-cols-2 gap-3 lg:grid-cols-4"
      >
        <SummaryMetric
          label={zh ? "全部配置" : "Configurations"}
          value={expertsQuery.isLoading ? "—" : String(experts.length)}
          tone="primary"
        />
        <SummaryMetric
          label={zh ? "已启用" : "Enabled"}
          value={expertsQuery.isLoading ? "—" : String(enabledCount)}
          tone="accent"
        />
        <SummaryMetric
          label={zh ? "文本测试通过" : "Text tests passed"}
          value={expertsQuery.isLoading ? "—" : String(verifiedCount)}
          tone="success"
        />
        <SummaryMetric
          label={zh ? "文本测试失败" : "Text tests failed"}
          value={expertsQuery.isLoading ? "—" : String(failedCheckCount)}
          tone={failedCheckCount > 0 ? "warning" : "neutral"}
        />
      </section>

      <section aria-labelledby="free-shared-models" className="min-w-0 overflow-hidden rounded-[10px] border bg-card">
        <div className="flex items-center justify-between gap-3 border-b px-4 py-3.5">
          <h2 id="free-shared-models" className="text-xl font-semibold">{zh ? "免费共享模型" : "Free shared models"}</h2>
          <button type="button" className="inline-flex items-center gap-1.5 rounded px-2 py-1 text-muted-foreground hover:bg-muted"
            disabled={expertsQuery.isFetching}
            onClick={() => {
              void expertsQuery.refetch();
              void queryClient.invalidateQueries({ queryKey: ["model-quota"] });
            }}>
            <RefreshCw size={14} aria-hidden="true" className={expertsQuery.isFetching ? "animate-spin" : undefined} />
            {zh ? "刷新" : "Refresh"}
          </button>
        </div>
        {expertsQuery.isError ? (
          <div className="p-4"><InlineError message={safeExpertError(expertsQuery.error, locale)} /></div>
        ) : expertsQuery.isLoading ? (
          <p role="status" className="p-4 text-sm text-muted-foreground">{zh ? "正在加载共享模型…" : "Loading shared models…"}</p>
        ) : sharedModels.length ? renderModels(sharedModels, true) : (
          <p role="status" className="px-4 py-6 text-sm text-muted-foreground">
            {zh ? "暂时没有可用的免费共享模型，敬请期待后续活动。" : "No free shared models are available right now. Stay tuned for upcoming events."}
          </p>
        )}
      </section>
      <section aria-labelledby="my-api-keys" className="min-w-0 overflow-hidden rounded-[10px] border bg-card">
        <h2 id="my-api-keys" className="px-4 py-3.5 text-xl font-semibold">{zh ? "我的 API 密钥" : "My API keys"}</h2>
        {connectionsQuery.isError && <InlineError message={zh ? "暂时无法读取个人密钥。" : "Could not load your API keys."} />}
        {sortByName(connectionsQuery.data ?? [], byokConnectionLabel).map(key => {
          const rows = allExperts.filter(e => !isSharedModel(e) && e.byok_connection_id === key.id);
          const presets = sortByName(rows.filter(e => e.byok_saved_preset !== false), modelDisplayName);
          const error = connectionErrors[key.id];
          return <ApiKeyCard key={key.id} connection={key} experts={rows} locale={locale}
            feedback={error && <InlineError message={error} />}
            expanded={expandedKeys.includes(key.id) || Boolean(targetId && rows.some(e => e.provider_id === targetId))}
            disabled={controlsPending} onToggle={() => setExpandedKeys(keys => keys.includes(key.id)
              ? keys.filter(k => k !== key.id) : [...keys, key.id])}
            onEdit={() => setEditor({mode:"connection",connection:key})} onDelete={() => setConfirmConnection(key)}
            editPreset={editPreset?.byok_connection_id === key.id ? editPreset : undefined} onCloseEdit={()=>setEditPreset(undefined)}
            onRefresh={async () => {
              setConnectionError(key.id);
              try { await refreshConnection.mutateAsync(key.id); }
              catch (error) { setConnectionError(key.id, byokError(error, locale)); }
            }}>
            {presets.length > 0 && renderModels(presets)}
          </ApiKeyCard>;
        })}
        {standalonePersonalModels.length > 0 && renderModels(standalonePersonalModels)}
        {!student && <details className="group border-t">
          <summary className="flex cursor-pointer list-none items-center gap-3 px-4 py-3 hover:bg-muted/40 [&::-webkit-details-marker]:hidden">
            <ScanText aria-hidden="true" size={20} className="text-primary" />
            <span className="grow text-lg font-semibold">{zh ? "百度 Unlimited-OCR" : "Baidu Unlimited-OCR"}</span>
            <ChevronDown aria-hidden="true" size={16} className="group-open:rotate-180" />
          </summary>
          <BaiduOCRSettings locale={locale} />
        </details>}
      </section>

      {confirmConnection ? <LibraryDialog
        title={zh ? "删除 API 密钥" : "Delete API key"}
        description={byokConnectionLabel(confirmConnection)}
        closeLabel={zh ? "关闭" : "Close"}
        onClose={() => setConfirmConnection(null)}
        footer={<>
          <Button type="button" variant="secondary" disabled={removeConnection.isPending} onClick={() => setConfirmConnection(null)}>{zh ? "取消" : "Cancel"}</Button>
          <Button type="button" disabled={removeConnection.isPending} onClick={async () => {
            setConnectionError(confirmConnection.id);
            try { await removeConnection.mutateAsync(confirmConnection.id); }
            catch (error) { setConnectionError(confirmConnection.id, byokError(error, locale)); }
            setConfirmConnection(null);
          }}>{zh ? "确认删除" : "Delete connection"}</Button>
        </>}
      ><p className="text-sm">{zh ? "此连接下的模型将无法继续调用。" : "Models from this connection will no longer be available."}</p></LibraryDialog> : null}

      <ModelQuotaCard />
      <OfficialProviderLinks student={student}
        catalog={catalogQuery.data ?? []}
        loading={catalogQuery.isLoading}
        error={catalogQuery.isError}
        locale={locale}
        onRetry={() => void catalogQuery.refetch()}
      />

      {editor ? (
        <ExpertEditorDialog
          key={editor.mode === "edit" ? editor.expert.provider_id : editor.mode === "connection" ? editor.connection.id : "add"}
          target={editor}
          locale={locale}
          pending={saveConnection.isPending || updateExpert.isPending}
          catalog={catalogQuery.data ?? []}
          onClose={() => setEditor(null)}
          onSave={handleSave}
        />
      ) : null}

      {confirmation ? (
        <ConfirmationDialog
          confirmation={confirmation}
          locale={locale}
          pending={confirmation.kind === "delete" ? removeExpert.isPending : verificationPending}
          onClose={() => setConfirmation(null)}
          onConfirm={() => void handleConfirm()}
        />
      ) : null}
    </div>
  );
}

function BaiduOCRSettings({ locale }: { locale: "zh-CN" | "en-US" }) {
  const zh = locale === "zh-CN";
  const configuration = useBaiduOCRConfiguration();
  const saveCredentials = useSaveBaiduOCRCredentials();
  const verifyCredentials = useVerifyBaiduOCRCredentials();
  const deleteCredentials = useDeleteBaiduOCRCredentials();
  const [apiKey, setApiKey] = useState("");
  const [secretKey, setSecretKey] = useState("");
  const [formError, setFormError] = useState<string | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<string | null>(null);
  const metadata = configuration.data;
  const deleteArmed = !!deleteTarget && deleteTarget === metadata?.credential_id;
  const configured = Boolean(metadata?.credentials_configured && metadata.credential_id);
  const pending = saveCredentials.isPending
    || verifyCredentials.isPending
    || deleteCredentials.isPending;

  const credentialProtection = useDraftProtection({ scope: "credential:baidu", value: { apiKey, secretKey }, baseline: { apiKey: "", secretKey: "" }, secret: true, busy: pending, onRestore: (draft) => { setApiKey(draft.apiKey); setSecretKey(draft.secretKey); } });
  async function handleSave(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setDeleteTarget(null);
    const request = {
      api_key: apiKey.trim(),
      secret_key: secretKey.trim(),
    };
    setApiKey("");
    setSecretKey("");
    setFormError(null);
    if (!request.api_key || !request.secret_key) {
      setFormError(zh ? "请同时填写 API Key 和 Secret Key。" : "Enter both API Key and Secret Key.");
      return;
    }
    try {
      await saveCredentials.mutateAsync(request);
      await credentialProtection.clear();
      toast.success(
        configured
          ? zh ? "百度 OCR 凭据已替换" : "Baidu OCR credentials replaced"
          : zh ? "百度 OCR 凭据已保存" : "Baidu OCR credentials saved",
      );
    } catch (error) {
      setFormError(safeExpertError(error, locale));
    }
  }

  async function handleVerify() {
    if (!metadata?.credential_id) return;
    setDeleteTarget(null);
    setFormError(null);
    try {
      await verifyCredentials.mutateAsync(metadata.credential_id);
      toast.success(
        zh ? "API Key / Secret Key 验证通过" : "API Key / Secret Key verification passed",
        {
          description: zh
            ? "凭据验证通过。使用前请确认已开通 OCR 服务且额度充足。"
            : "Credentials verified. Before use, check that OCR service access and quota are available.",
        },
      );
    } catch (error) {
      setFormError(safeExpertError(error, locale));
    }
  }

  async function handleDelete() {
    if (!metadata?.credential_id) return;
    if (!deleteArmed) {
      setDeleteTarget(metadata.credential_id);
      return;
    }
    const credentialId = metadata.credential_id;
    setDeleteTarget(null);
    setFormError(null);
    try {
      await deleteCredentials.mutateAsync(credentialId);
      toast.success(zh ? "百度 OCR 凭据已删除" : "Baidu OCR credentials deleted");
    } catch (error) {
      setFormError(safeExpertError(error, locale));
    }
  }

  const verificationLabel = metadata?.verification_status === "credentials_verified"
    ? zh ? "API Key / Secret Key 已验证" : "API Key / Secret Key verified"
    : metadata?.verification_status === "failed"
      ? zh ? "最近验证失败" : "Last verification failed"
      : configured
        ? zh ? "尚未验证" : "Not verified"
        : zh ? "尚未配置" : "Not configured";

  return (
    <section className="model-fields bg-muted/15 px-4 pb-4 pt-2 sm:px-5" aria-label={zh ? "百度 OCR 凭据" : "Baidu OCR credentials"}>
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div>
          <p className="mt-1 max-w-3xl text-xs leading-5 text-muted-foreground">
            {zh
              ? "使用你自己的百度 OCR 凭据识别题目与作答，仅供当前账号使用。"
              : "Use your own Baidu OCR credentials to recognize questions and submissions. Credentials are private to your account."}
          </p>
        </div>
        <span className={cn(
          "inline-flex w-fit rounded-full px-3 py-1 text-xs font-semibold",
          metadata?.verification_status === "credentials_verified"
            ? "bg-emerald-50 text-emerald-700 dark:bg-emerald-950/50 dark:text-emerald-200"
            : metadata?.verification_status === "failed"
              ? "bg-rose-50 text-rose-700 dark:bg-rose-950/50 dark:text-rose-200"
              : "bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-200",
        )}>
          {configuration.isLoading ? (zh ? "读取中…" : "Loading…") : verificationLabel}
        </span>
      </div>

      {configuration.isError ? (
        <div className="mt-3"><InlineError message={safeExpertError(configuration.error, locale)} /></div>
      ) : null}

      {configured ? (
        <dl className="mt-3 grid gap-2 rounded-lg bg-slate-50 px-3 py-3 text-xs dark:bg-slate-900/40 sm:grid-cols-3">
          <div>
            <dt className="text-muted-foreground">{zh ? "凭据状态" : "Credential status"}</dt>
            <dd className="mt-1 break-all font-mono text-[11px]">{zh ? "已保存" : "Saved"}</dd>
          </div>
          <div>
            <dt className="text-muted-foreground">{zh ? "最近检查" : "Last checked"}</dt>
            <dd className="mt-1 font-medium">{metadata?.last_checked_at ? formatCheckedAt(metadata.last_checked_at, locale) : "—"}</dd>
          </div>
          <div>
            <dt className="text-muted-foreground">{zh ? "最近错误" : "Last error"}</dt>
            <dd className="mt-1 break-all font-medium">{metadata?.verification_error_code ? expertErrorMessage(metadata.verification_error_code, locale) ?? (zh ? "验证未通过，请重试" : "Verification failed; try again") : "—"}</dd>
          </div>
        </dl>
      ) : null}

      <form className="mt-4 grid gap-3" onSubmit={handleSave}>
        <div className="grid gap-3 sm:grid-cols-2">
          <Field label={configured ? (zh ? "替换 API Key" : "Replace API Key") : "API Key"}>
            <Input
              type="password"
              autoComplete="new-password"
              value={apiKey}
              maxLength={512}
              disabled={pending}
              placeholder="••••••••"
              onChange={(event) => setApiKey(event.target.value)}
            />
          </Field>
          <Field label={configured ? (zh ? "替换 Secret Key" : "Replace Secret Key") : "Secret Key"}>
            <Input
              type="password"
              autoComplete="new-password"
              value={secretKey}
              maxLength={512}
              disabled={pending}
              placeholder="••••••••"
              onChange={(event) => setSecretKey(event.target.value)}
            />
          </Field>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button type="submit" disabled={pending || configuration.isLoading}>
            {saveCredentials.isPending ? <Loader2 aria-hidden="true" className="animate-spin" size={16} /> : <ShieldCheck aria-hidden="true" size={16} />}
            {configured ? (zh ? "替换凭据" : "Replace credentials") : zh ? "保存凭据" : "Save credentials"}
          </Button>
          {configured ? (
            <>
              <Button type="button" variant="secondary" disabled={pending} onClick={() => void handleVerify()}>
                {verifyCredentials.isPending ? <Loader2 aria-hidden="true" className="animate-spin" size={16} /> : <CheckCircle2 aria-hidden="true" size={16} />}
                {zh ? "验证 API Key / Secret Key" : "Verify API Key / Secret Key"}
              </Button>
              <Button type="button" variant="danger" disabled={pending} onClick={() => void handleDelete()}>
                <Trash2 aria-hidden="true" size={16} />
                {deleteArmed ? (zh ? "再次点击确认删除" : "Click again to delete") : zh ? "删除凭据" : "Delete credentials"}
              </Button>
            </>
          ) : null}
        </div>
        <p className="text-[11px] leading-4 text-muted-foreground">
          {zh
            ? "保存后可在任务中选择百度 OCR。"
            : "After saving, you can select Baidu OCR in your tasks."}
        </p>
        {formError ? <InlineError message={formError} /> : null}
      </form>
    </section>
  );
}

function SummaryMetric({
  label,
  value,
  tone,
}: {
  label: string;
  value: string;
  tone: "primary" | "accent" | "success" | "warning" | "neutral";
}) {
  const toneClass = {
    primary: "text-blue-600",
    accent: "text-teal-600",
    success: "text-emerald-600",
    warning: "text-amber-600",
    neutral: "text-slate-600 dark:text-slate-300",
  }[tone];
  return (
    <div className="min-h-[92px] rounded-[10px] border bg-card px-4 py-3.5 sm:px-5">
      <p className="text-xs font-medium text-muted-foreground">{label}</p>
      <p className={cn("mt-1 text-[25px] font-semibold leading-none", toneClass)}>{value}</p>
    </div>
  );
}

function ExpertTableRow({
  expert,
  locale,
  disabled,
  verificationDisabled,
  onEdit,
  onToggle,
  onVerify,
  onVerifyImage,
  onSetDefault,
  onDelete,
}: ExpertRowProps) {
  const zh = locale === "zh-CN";
  return (
    <tr className="h-[76px] border-t first:border-t-0">
      <td className="max-w-[330px] px-5 align-middle">
        <div className="flex min-w-0 items-center gap-3">
          <ProviderIcon providerType={isSharedModel(expert) ? "platform" : expert.provider_type} />
          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <span className="truncate font-semibold">{modelDisplayName(expert)}</span>
              {expert.is_shared ? (
                <span className="shrink-0 rounded-full bg-blue-50 px-2 py-0.5 text-[10px] font-semibold text-blue-700 dark:bg-blue-950/50 dark:text-blue-200">
                  {zh ? "平台" : "Platform"}
                </span>
              ) : null}
              {expert.is_default ? <DefaultBadge locale={locale} /> : null}
            </div>
            {!isSharedModel(expert) && <p className="mt-1 truncate text-xs text-muted-foreground" title={modelSecondaryLabel(expert)}>
              {modelSecondaryLabel(expert)}
            </p>}
          </div>
        </div>
      </td>
      <td className="px-3 text-center align-middle">
        <EnabledBadge enabled={expert.enabled} locale={locale} />
      </td>
      <td className="px-3 text-center align-middle">
        <VerificationBadge expert={expert} locale={locale} />
        <RowAction label={zh ? "验证（可选）" : "Verify (optional)"} onClick={onVerify} disabled={verificationDisabled}><ShieldCheck aria-hidden="true" size={14} /></RowAction>
      </td>
      <td className="px-3 text-center align-middle">
        <ImageVerification expert={expert} locale={locale} disabled={verificationDisabled} onVerifyImage={onVerifyImage} />
      </td>
      <td className="px-3 text-center align-middle text-xs text-muted-foreground">
        <span className="block">RPM {expert.rpm > 0 ? expert.rpm : "—"}</span>
        <span className="mt-1 block">
          {expert.concurrency_limit ? (zh ? "最大并发 " : "Max concurrency ") + expert.concurrency_limit : (zh ? "并发自动" : "Automatic concurrency")}
        </span>
      </td>
      <td className="px-5 align-middle">
        <ExpertActions
          expert={expert}
          locale={locale}
          disabled={disabled}
          verificationDisabled={verificationDisabled}
          onEdit={onEdit}
          onToggle={onToggle}
          onVerify={onVerify}
          onVerifyImage={onVerifyImage}
          onSetDefault={onSetDefault}
          onDelete={onDelete}
        />
      </td>
    </tr>
  );
}

interface ExpertRowProps {
  expert: ExpertConfig & { previousPass?: string | null };
  locale: "zh-CN" | "en-US";
  disabled: boolean;
  verificationDisabled: boolean;
  onEdit: () => void;
  onToggle: () => void;
  onVerify: () => void;
  onVerifyImage: () => void;
  onSetDefault: () => void;
  onDelete: () => void;
}

function ExpertMobileRow(props: ExpertRowProps) {
  const { expert, locale } = props;
  const zh = locale === "zh-CN";
  return (
    <article className="grid min-w-0 grid-cols-1 gap-3 px-4 py-4">
      <div className="flex items-start justify-between gap-3">
        <div className="flex min-w-0 items-center gap-3">
          <ProviderIcon providerType={isSharedModel(expert) ? "platform" : expert.provider_type} />
          <div className="min-w-0">
            <div className="flex min-w-0 items-center gap-2">
              <p className="truncate font-semibold">{modelDisplayName(expert)}</p>
              {expert.is_shared ? <span className="shrink-0 text-xs text-blue-700">{zh ? "平台" : "Platform"}</span> : null}
              {expert.is_default ? <DefaultBadge locale={locale} /> : null}
            </div>
            {!isSharedModel(expert) && <p className="mt-1 truncate text-xs text-muted-foreground">
              {modelSecondaryLabel(expert)}
            </p>}
          </div>
        </div>
        <EnabledBadge enabled={expert.enabled} locale={locale} />
      </div>
      <div className="grid grid-cols-2 items-start gap-3 text-center text-xs text-muted-foreground">
        <div><p>{zh ? "文本测试" : "Text test"}</p><VerificationBadge expert={expert} locale={locale} />
          <RowAction label={zh ? "验证（可选）" : "Verify (optional)"} onClick={props.onVerify} disabled={props.verificationDisabled}><ShieldCheck aria-hidden="true" size={14} /></RowAction>
        </div>
        <div><p>{zh ? "图像测试" : "Image test"}</p><ImageVerification expert={expert} locale={locale} disabled={props.verificationDisabled} onVerifyImage={props.onVerifyImage} /></div>
      </div>
      <div className="text-xs text-muted-foreground">
        <span>
          RPM {expert.rpm > 0 ? expert.rpm : "—"} · {expert.concurrency_limit ? (zh ? "最大并发 " : "Max concurrency ") + expert.concurrency_limit : (zh ? "并发自动" : "Automatic concurrency")}
        </span>
      </div>
      <ExpertActions {...props} />
    </article>
  );
}

function ExpertActions({
  expert,
  locale,
  disabled,
  onEdit,
  onToggle,
  onVerify,
  onVerifyImage,
  onSetDefault,
  onDelete,
}: ExpertRowProps) {
  const zh = locale === "zh-CN";
  if (isSharedModel(expert) || (expert.editable === false && !expert.byok_connection_id)) {
    return (
      <div className="flex min-w-0 flex-col items-center gap-1 text-center">
        <span className="inline-flex rounded-full bg-blue-50 px-3 py-1 text-xs font-semibold text-blue-700 dark:bg-blue-950/50 dark:text-blue-200">
          {zh ? "平台托管" : "Platform managed"}
        </span>
        <span className="text-[10px] text-muted-foreground">{zh ? "不可编辑修改" : "Cannot be edited"}</span>
      </div>
    );
  }
  return (
    <div className="flex min-w-0 flex-wrap items-center justify-center gap-1">
      <RowAction label={zh ? "编辑" : "Edit"} onClick={onEdit} disabled={disabled}>
        <Pencil aria-hidden="true" size={14} />
      </RowAction>
      {!expert.is_default && expert.enabled ? (
        <RowAction label={zh ? "设为默认" : "Set default"} onClick={onSetDefault} disabled={disabled}>
          <Star aria-hidden="true" size={14} />
        </RowAction>
      ) : null}
      <RowAction
        label={expert.enabled ? (zh ? "停用" : "Disable") : zh ? "启用" : "Enable"}
        onClick={onToggle}
        disabled={disabled}
      >
        <Power aria-hidden="true" size={14} />
      </RowAction>
      <RowAction
        label={zh ? "删除" : "Delete"}
        onClick={onDelete}
        disabled={disabled}
        danger
      >
        <Trash2 aria-hidden="true" size={14} />
      </RowAction>
    </div>
  );
}

function ImageVerification({ expert, locale, disabled, onVerifyImage }: Pick<ExpertRowProps, "expert" | "locale" | "disabled" | "onVerifyImage">) {
  const zh = locale === "zh-CN";
  const status = expert.image_capability_status ?? "unverified";
  const tone = status === "passed" ? "bg-emerald-50 text-emerald-700 dark:bg-emerald-950/50 dark:text-emerald-200"
    : status === "unsupported" ? "bg-rose-50 text-rose-700 dark:bg-rose-950/50 dark:text-rose-200"
      : "bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-200";
  return <div data-image-provider={expert.provider_id} className="min-w-0 text-xs">
    <div className="flex min-h-[45px] flex-col items-center justify-center">
      <span className={cn("inline-flex rounded-full px-3 py-1 font-semibold", tone)} title={expert.image_reason ? imageReasonLabel(expert.image_reason, zh) : undefined}>{imageCapabilityLabel(expert, zh)}</span>
      {expert.image_checked_at ? <p className="mt-1 text-[10px] text-muted-foreground">{formatCheckedAt(expert.image_checked_at, locale)}</p> : null}
      {expert.previousPass && <p className="mt-1 text-[10px] text-muted-foreground">
        {zh ? "上次通过" : "Last passed"} {formatCheckedAt(expert.previousPass, locale)}
      </p>}
    </div>
    <RowAction label={zh ? "验证视觉能力" : "Verify vision capability"} onClick={onVerifyImage} disabled={disabled}><ShieldCheck aria-hidden="true" size={14} /></RowAction>
    {expert.image_reason && status !== "passed" ? <VerificationReason reason={expert.image_reason} zh={zh} detail={imageReasonLabel(expert.image_reason, zh)} className="text-muted-foreground" /> : null}
  </div>;
}

function VerificationReason({ reason, zh, detail, className }: { reason: string; zh: boolean; detail: string; className: string }) {
  return (
    <details className={cn("mt-1 w-full min-w-0 text-xs", className)}>
      <summary className="cursor-pointer truncate rounded-sm underline decoration-dotted underline-offset-2 outline-none focus-visible:ring-2 focus-visible:ring-ring" title={detail}>
        {verificationReasonSummary(reason, zh)}
      </summary>
      <p className="mt-1 whitespace-normal break-words text-left leading-5">{detail}</p>
    </details>
  );
}

function DefaultBadge({ locale }: { locale: "zh-CN" | "en-US" }) {
  return (
    <span className="inline-flex shrink-0 items-center gap-1 rounded-full bg-amber-50 px-2 py-0.5 text-[10px] font-semibold text-amber-700 dark:bg-amber-950/40 dark:text-amber-200">
      <Star aria-hidden="true" className="h-3 w-3 fill-current" />
      {locale === "zh-CN" ? "默认" : "Default"}
    </span>
  );
}

function RowAction({
  label,
  children,
  danger = false,
  ...props
}: React.ButtonHTMLAttributes<HTMLButtonElement> & {
  label: string;
  danger?: boolean;
}) {
  return (
    <button
      type="button"
      className={cn(
        "inline-flex h-8 items-center gap-1.5 rounded-md px-2 text-xs font-semibold outline-none hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-40",
        danger ? "text-danger hover:bg-danger/10" : "text-muted-foreground hover:text-foreground",
      )}
      {...props}
    >
      {children}
      {label}
    </button>
  );
}

function EnabledBadge({
  enabled,
  locale,
}: {
  enabled: boolean;
  locale: "zh-CN" | "en-US";
}) {
  return (
    <span
      className={cn(
        "inline-flex min-w-[72px] justify-center rounded-full px-3 py-1 text-xs font-semibold",
        enabled
          ? "bg-emerald-50 text-emerald-700 dark:bg-emerald-950/50 dark:text-emerald-200"
          : "bg-slate-100 text-slate-500 dark:bg-slate-800 dark:text-slate-300",
      )}
    >
      {enabled ? (locale === "zh-CN" ? "已启用" : "Enabled") : locale === "zh-CN" ? "已停用" : "Disabled"}
    </span>
  );
}

function VerificationBadge({
  expert,
  locale,
}: {
  expert: ExpertConfig;
  locale: "zh-CN" | "en-US";
}) {
  const zh = locale === "zh-CN";
  const status = expert.verification_status ?? "unverified";
  const statuses = {
    verified: {
      label: zh ? "验证通过" : "Verified",
      className: "bg-emerald-50 text-emerald-700 dark:bg-emerald-950/50 dark:text-emerald-200",
    },
    failed: {
      label: zh ? "验证失败" : "Failed",
      className: "bg-rose-50 text-rose-700 dark:bg-rose-950/50 dark:text-rose-200",
    },
    unverified: {
      label: zh ? "未验证" : "Unchecked",
      className: "bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-200",
    },
  };
  const meta = statuses[status === "platform_managed" ? "unverified" : status] ?? statuses.unverified;
  return (
    <div className="flex min-h-[45px] flex-col items-center justify-center">
      <span className={cn("inline-flex rounded-full px-3 py-1 text-xs font-semibold", meta.className)}>
        {meta.label}
      </span>
      {expert.last_checked_at ? (
        <p className="mt-1 text-[10px] text-muted-foreground">
          {formatCheckedAt(expert.last_checked_at, locale)}
        </p>
      ) : null}
      {status === "failed" && expert.verification_error_code ? (
        <VerificationReason
          reason={expert.verification_error_code}
          zh={zh}
          detail={expertErrorMessage(expert.verification_error_code, locale)
            ?? expertErrorMessage("expert_verification_provider_error", locale)!}
          className="text-danger"
        />
      ) : null}
    </div>
  );
}

function OfficialProviderLinks({ student,
  catalog,
  loading,
  error,
  locale,
  onRetry,
}: {
  student: boolean;
  catalog: ProviderCatalogItem[];
  loading: boolean;
  error: boolean;
  locale: "zh-CN" | "en-US";
  onRetry: () => void;
}) {
  const zh = locale === "zh-CN";
  return (
    <section className="rounded-[10px] border bg-card px-4 py-4 sm:px-5">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h2 className="text-sm font-semibold">{zh ? "服务商官方入口" : "Official provider links"}</h2>
          <p className="mt-1 text-xs leading-5 text-muted-foreground">
            {zh
              ? "用量与余额以服务商官网为准；SmarTAI 不读取或估算账户余额。"
              : "Usage and balance come from each provider. SmarTAI does not read or estimate account balances."}
          </p>
        </div>
        {loading ? (
          <Loader2 aria-label={zh ? "正在读取官方入口" : "Loading official links"} className="animate-spin text-muted-foreground" size={16} />
        ) : null}
        {error ? (
          <button type="button" className="text-xs font-semibold text-primary" onClick={onRetry}>
            {zh ? "重新加载" : "Retry"}
          </button>
        ) : null}
      </div>
      {catalog.length ? (
        <div className="mt-3 grid auto-rows-fr gap-2 md:grid-cols-2 xl:grid-cols-4">
          {sortByProvider(student ? catalog : [...catalog, {
            provider_type: "baidu_unlimited_ocr",
            display_name: zh ? "百度 Unlimited-OCR" : "Baidu Unlimited-OCR",
            console_url: "https://console.bce.baidu.com/ai-engine/ocr/overview/index",
            docs_url: "https://ai.baidu.com/ai-doc/OCR/fmr1p39gb",
            usage_url: undefined,
          }]).map((provider) => (
            <div
              key={provider.provider_type}
              className="flex min-w-0 flex-wrap items-center justify-between gap-2 rounded-lg bg-slate-50 px-3 py-2.5 dark:bg-slate-900/45"
            >
              <span className="text-xs font-semibold">{provider.display_name}</span>
              <div className="flex shrink-0 items-center gap-2 text-[11px] font-semibold text-primary">
                <OfficialLink href={provider.console_url!} label={provider.provider_type === "baidu_unlimited_ocr" ? (zh ? "控制台" : "Console") : (zh ? "密钥" : "Keys")} />
                {provider.usage_url ? <OfficialLink href={provider.usage_url} label={zh ? "用量" : "Usage"} /> : null}
                <OfficialLink href={provider.docs_url!} label={zh ? "文档" : "Docs"} />
              </div>
            </div>
          ))}
        </div>
      ) : null}
    </section>
  );
}

function OfficialLink({ href, label }: { href: string; label: string }) {
  return (
    <a
      href={href}
      target="_blank"
      rel="noreferrer"
      className="inline-flex items-center gap-0.5 rounded outline-none hover:underline focus-visible:ring-2 focus-visible:ring-ring"
    >
      {label}
      <ExternalLink aria-hidden="true" size={10} />
    </a>
  );
}

function ExpertEditorDialog({
  target,
  locale,
  pending,
  catalog,
  onClose,
  onSave,
}: {
  target: EditorTarget;
  locale: "zh-CN" | "en-US";
  pending: boolean;
  catalog: ProviderCatalogItem[];
  onClose: () => void;
  onSave: (value: ExpertFormValue) => Promise<void>;
}) {
  const zh = locale === "zh-CN";
  const initialProvider =
    target.mode === "edit" && isProviderType(target.expert.provider_type)
      ? target.expert.provider_type
      : target.mode === "connection" ? target.connection.provider_type : "deepseek";
  const initialCatalogEntry = catalog.find(
    (item) => item.provider_type === initialProvider,
  );
  const savedProtocol = target.mode === "connection" ? target.connection.wire_protocol
    : target.mode === "edit" ? target.expert.wire_protocol : undefined;
  const initialWireProtocol = savedProtocol && savedProtocol !== initialCatalogEntry?.wire_protocol ? savedProtocol : "";
  const [provider, setProvider] = useState<ProviderType>(initialProvider);
  const [apiKey, setApiKey] = useState("");
  const [model, setModel] = useState(
    target.mode === "edit" ? target.expert.model : "",
  );
  const [baseUrl, setBaseUrl] = useState(
    target.mode === "edit"
      ? target.expert.base_url ?? providerDefaultBaseUrl(initialProvider, catalog)
      : target.mode === "connection" ? target.connection.endpoint_identity : providerDefaultBaseUrl(initialProvider, catalog),
  );
  const [wireProtocol, setWireProtocol] = useState<WireProtocol | "">(
    initialWireProtocol,
  );
  const [advancedOpen, setAdvancedOpen] = useState(initialWireProtocol !== "");
  const [displayName, setDisplayName] = useState(
    target.mode === "edit"
      ? target.expert.configured_display_name?.trim() ?? ""
      : target.mode === "connection" ? target.connection.display_name ?? "" : "",
  );
  const [rpm, setRpm] = useState(
    target.mode === "edit" && target.expert.rpm > 0 ? String(target.expert.rpm)
      : "",
  );
  const [formError, setFormError] = useState<string | null>(null);
  const credentialProtection = useDraftProtection({ scope: "credential:expert", value: { provider, apiKey, model, baseUrl, wireProtocol, displayName, rpm }, secret: true, busy: pending, onRestore: (draft) => { setProvider(draft.provider); setApiKey(draft.apiKey); setModel(draft.model); setBaseUrl(draft.baseUrl); setWireProtocol(draft.wireProtocol); setDisplayName(draft.displayName); setRpm(draft.rpm); } });
  const providerCatalog = catalog.find((item) => item.provider_type === provider);
  const baseUrlEditable = Boolean(
    providerCatalog?.custom_base_url_supported &&
      providerCatalog.custom_base_url_enabled,
  );
  const hasBaseUrl = Boolean(providerCatalog);
  const providerChoices = catalog.length
    ? sortByProvider(catalog).map((item) => ({
        value: item.provider_type,
        label: item.display_name,
      }))
    : providerOptions.map(({ value, label }) => ({ value, label }));

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setFormError(null);
    const nextModel = model.trim();
    const nextKey = apiKey.trim();
    const nextRpm = Number(rpm);
    if ((target.mode === "edit" && !nextModel) || (target.mode === "add" && !nextKey)) {
      setFormError(
        zh ? "请填写必填字段。" : "Complete the required fields.",
      );
      return;
    }
    if (!Number.isInteger(nextRpm) || nextRpm < 0 || nextRpm > 10_000) {
      setFormError(zh ? "RPM 需要是 0–10000 的整数。" : "RPM must be an integer from 0 to 10000.");
      return;
    }
    if (!providerCatalog || !hasBaseUrl) {
      setFormError(
        zh
          ? "服务商网络配置尚未加载，请关闭后重试。"
          : "Provider network metadata is not available. Close this dialog and retry.",
      );
      return;
    }
    const normalizedBaseUrl = baseUrl.trim().replace(/\/+$/, "");
    const normalizedDefaultUrl = (providerCatalog.default_base_url ?? "")
      .trim()
      .replace(/\/+$/, "");
    if (wireProtocol && normalizedBaseUrl === normalizedDefaultUrl) {
      setFormError(
        zh
          ? "只有中转站协议与所选厂商不同时才需要覆盖 API 协议；请先填写中转站 URL，或改回“跟随厂商”。"
          : "A protocol override is only for a relay that differs from the selected provider. Enter a relay URL or choose Follow provider.",
      );
      return;
    }
    try {
      await onSave({
        provider,
        apiKey: nextKey,
        model: nextModel,
        baseUrl: hasBaseUrl
          ? baseUrl.trim() || providerCatalog?.default_base_url || ""
          : "",
        wireProtocol: wireProtocol || null,
        displayName: displayName.trim(),
        rpm: nextRpm,
      });
    } catch (error) {
      setApiKey("");
      setFormError(getAPIErrorCode(error)?.startsWith("byok_") ? byokError(error, locale) : safeExpertError(error, locale));
    }
  }

  return (
    <LibraryDialog
      title={
        target.mode === "add"
          ? zh
            ? "添加 API 密钥"
            : "Add model configuration"
          : zh
            ? "编辑模型配置"
            : "Edit model configuration"
      }
      description={
        target.mode === "add"
          ? zh
            ? "保存时自动获取模型目录。"
            : "Saving automatically fetches the model catalog."
          : zh
            ? "API key 留空保留原密钥，可按需重新测试。"
            : "Leave the API key blank to keep it. Test again if needed."
      }
      closeLabel={zh ? "关闭" : "Close"}
      onClose={onClose}
      footer={
        <>
          <Button type="button" variant="secondary" disabled={pending} onClick={onClose}>
            {zh ? "取消" : "Cancel"}
          </Button>
          <Button type="submit" form="expert-editor-form" disabled={pending}>
            {pending ? <Loader2 aria-hidden="true" className="animate-spin" size={16} /> : <CheckCircle2 aria-hidden="true" size={16} />}
            {pending ? (zh ? "保存中…" : "Saving…") : zh ? "保存配置" : "Save configuration"}
          </Button>
        </>
      }
    >
      <form id="expert-editor-form" className="model-fields grid gap-4" onSubmit={handleSubmit}>
        <div className="grid gap-4 sm:grid-cols-2">
          <Field label={zh ? "服务商" : "Provider"}>
            <select
              value={provider}
              disabled={pending || target.mode !== "add"}
              className="h-9 rounded-md border bg-background px-3 text-sm outline-none focus:border-primary focus:ring-2 focus:ring-primary/15 disabled:opacity-60"
              onChange={(event) => {
                const next = event.target.value as ProviderType;
                setProvider(next);
                setBaseUrl(providerDefaultBaseUrl(next, catalog));
                setWireProtocol("");
              }}
            >
              {providerChoices.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          </Field>
          <Field
            label={target.mode === "edit" ? (zh ? "配置名称（可选）" : "Configuration name (optional)") : (zh ? "密钥名称" : "Key name")}
            hint={
              target.mode === "edit"
                ? zh ? "留空时显示服务商和模型。" : "Defaults to the provider and model."
                : zh ? "留空时显示服务商名称。" : "Defaults to the provider name."
            }
          >
            <Input
              value={displayName}
              disabled={pending}
              maxLength={120}
              placeholder={zh ? "例如：高数批改" : "Example: Calculus grading"}
              onChange={(event) => setDisplayName(event.target.value)}
            />
          </Field>
        </div>
        {target.mode === "edit" ? <Field label={zh ? "模型名称" : "Model name"}>
          <Input
            value={model}
            disabled={pending}
            maxLength={200}
            onChange={(event) => setModel(event.target.value)}
          />
        </Field> : null}
        <Field
          label={target.mode === "add" ? "API key" : zh ? "替换 API key（可选）" : "Replace API key (optional)"}
          hint={
            target.mode === "add"
              ? zh
                ? "保存后不再显示完整密钥。"
                : "The full key is not displayed after saving."
              : zh
                ? "留空保留现有密钥。"
                : "Leave blank to keep the current key."
          }
        >
          <Input
            value={apiKey}
            disabled={pending}
            type="password"
            autoComplete="new-password"
            maxLength={512}
            placeholder={target.mode === "add" ? "••••••••" : zh ? "留空不修改" : "Leave blank to keep"}
            onChange={(event) => setApiKey(event.target.value)}
          />
        </Field>
        {hasBaseUrl ? (
          <Field
            label="API Base URL"
            hint={
              baseUrlEditable
                ? zh
                  ? "默认使用厂商地址，可填写公网 HTTPS 中转地址；保留 /v1 等前缀，不要加 /chat/completions。"
                  : "Use the official API or a public HTTPS relay. Keep prefixes such as /v1; omit /chat/completions."
                : zh
                  ? "当前环境仅允许厂商官网地址。"
                  : "This environment currently allows only the official endpoint."
            }
          >
            <Input
              value={baseUrl}
              disabled={pending || !baseUrlEditable || target.mode === "connection"}
              type="url"
              placeholder={providerCatalog?.default_base_url ?? "https://relay.example.com/v1"}
              onChange={(event) => setBaseUrl(event.target.value)}
            />
          </Field>
        ) : null}
        {provider === "qwen" ? (
          <p className="text-xs leading-5 text-muted-foreground">
            {zh
              ? "默认地址适用于百炼北京区。其他地域或业务空间，请从百炼控制台复制与 API Key 匹配的地址。"
              : "The default endpoint is for Beijing. For another region or workspace, copy the address matching your API key from the Bailian console."}
          </p>
        ) : null}
        {hasBaseUrl ? (
          <details
            className="rounded-lg border bg-slate-50/70 px-3 py-2.5 dark:bg-slate-900/35"
            open={advancedOpen}
            onToggle={(event) => setAdvancedOpen(event.currentTarget.open)}
          >
            <summary className="cursor-pointer text-sm font-semibold">
              {zh ? "接入协议" : "Connection protocol"}
            </summary>
            <div className="mt-3">
              <Field
                label={zh ? "API 协议" : "API protocol"}
                hint={
                  zh
                    ? "通常保持“跟随厂商”。仅当中转站文档明确说明接口协议与所选厂商不同才修改。"
                    : "Keep Follow provider unless the relay documentation explicitly uses a different API protocol."
                }
              >
                <select
                  value={wireProtocol}
                  disabled={pending || !baseUrlEditable || target.mode === "connection"}
                  className="h-9 rounded-md border bg-background px-3 text-sm outline-none focus:border-primary focus:ring-2 focus:ring-primary/15 disabled:opacity-60"
                  onChange={(event) =>
                    setWireProtocol(event.target.value as WireProtocol | "")
                  }
                >
                  <option value="">
                    {zh
                      ? `跟随厂商（${wireProtocolLabel(providerCatalog?.wire_protocol, locale)}）`
                      : `Follow provider (${wireProtocolLabel(providerCatalog?.wire_protocol, locale)})`}
                  </option>
                  <option value="openai_chat_completions">OpenAI Chat Completions</option>
                  <option value="anthropic_messages">Anthropic Messages</option>
                  <option value="gemini_generate_content">Gemini generateContent</option>
                </select>
              </Field>
            </div>
          </details>
        ) : null}
        {target.mode === "edit" && <div className="grid gap-4 sm:grid-cols-2">
          <Field
            label="RPM"
            hint={zh ? "有厂商额度时填写；留空或填 0，系统会自动调整并复用发送速度。" : "Enter the provider's limit if known; otherwise leave blank or enter 0 to automatically adjust and reuse a sending pace."}
          >
            <Input
              value={rpm}
              disabled={pending}
              type="number"
              inputMode="numeric"
              min={0}
              max={10_000}
              onChange={(event) => setRpm(event.target.value)}
            />
          </Field>
          <div className="grid content-start gap-1.5 text-sm">
            <span className="font-medium">{zh ? "并发" : "Concurrency"}</span>
            <span className="flex h-9 items-center rounded-md border bg-muted/40 px-3">
              {zh ? "自动" : "Automatic"}
            </span>
            <p className="text-xs leading-5 text-muted-foreground">
              {zh
                ? "系统会记住稳定的发送间隔和并发数；持续限流时再调整。"
                : "The system remembers a stable sending interval and concurrency, adjusting after repeated rate limits."}
            </p>
          </div>
        </div>}
        {formError ? <InlineError message={formError} /> : null}
      </form>
    </LibraryDialog>
  );
}

function ConfirmationDialog({
  confirmation,
  locale,
  pending,
  onClose,
  onConfirm,
}: {
  confirmation: Confirmation;
  locale: "zh-CN" | "en-US";
  pending: boolean;
  onClose: () => void;
  onConfirm: () => void;
}) {
  const zh = locale === "zh-CN";
  const verify = confirmation.kind !== "delete";
  const image = confirmation.kind === "verifyImage";
  return (
    <LibraryDialog
      title={
        image
            ? zh ? "验证模型视觉能力" : "Verify model vision capability"
            : verify
            ? zh ? "验证模型文本连通性" : "Verify model text connectivity"
            : zh ? "删除模型配置" : "Delete model configuration"
      }
      description={modelDisplayName(confirmation.expert)}
      closeLabel={zh ? "关闭" : "Close"}
      onClose={onClose}
      footer={
        <>
          <Button type="button" variant="secondary" disabled={pending} onClick={onClose}>
            {zh ? "取消" : "Cancel"}
          </Button>
          <Button type="button" variant={verify ? "primary" : "danger"} disabled={pending} onClick={onConfirm}>
            {pending ? <Loader2 aria-hidden="true" className="animate-spin" size={16} /> : verify ? <ShieldCheck aria-hidden="true" size={16} /> : <Trash2 aria-hidden="true" size={16} />}
            {pending
              ? zh
                ? "处理中…"
                : "Working…"
              : image
                ? zh ? "发起图像测试" : "Run image test"
                : verify
                ? zh ? "发起连通性验证" : "Run connectivity check"
                : zh
                  ? "确认删除"
                  : "Delete"}
          </Button>
        </>
      }
    >
      {verify ? (
        <div className="rounded-lg border border-amber-200 bg-amber-50 px-4 py-3 text-sm leading-6 text-amber-900 dark:border-amber-900 dark:bg-amber-950/35 dark:text-amber-100">
          {image
            ? zh
              ? "将用一张示例图片进行测试，会消耗模型额度并可能产生费用。"
              : "A sample image will be sent for testing. This uses model quota and may incur charges."
            : zh
            ? "将发送一条测试文本，会消耗模型额度并可能产生费用。"
            : "A test message will be sent. This uses model quota and may incur charges."}
        </div>
      ) : (
        <div className="flex items-start gap-3 rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-sm leading-6 text-rose-900 dark:border-rose-900 dark:bg-rose-950/35 dark:text-rose-100">
          <AlertTriangle aria-hidden="true" className="mt-1 shrink-0" size={17} />
          <p>
            {zh
              ? "删除后，后续任务不能再使用这项模型配置。"
              : "Future tasks will no longer be able to use this model configuration."}
          </p>
        </div>
      )}
    </LibraryDialog>
  );
}

function InlineError({ message }: { message: string }) {
  return (
    <div role="alert" className="flex items-start gap-2 rounded-md border border-danger/40 bg-danger/10 p-3 text-sm text-danger">
      <AlertTriangle aria-hidden="true" className="mt-0.5 shrink-0" size={16} />
      <p className="min-w-0 break-words">{message}</p>
    </div>
  );
}

function providerDefaultBaseUrl(
  providerType: ProviderType,
  catalog: ProviderCatalogItem[],
) {
  return catalog.find((item) => item.provider_type === providerType)?.default_base_url
    || "";
}

function wireProtocolLabel(
  protocol: WireProtocol | undefined,
  locale: "zh-CN" | "en-US",
) {
  if (!protocol) return locale === "zh-CN" ? "未加载" : "Unavailable";
  const labels: Record<WireProtocol, string> = {
    openai_chat_completions: "OpenAI Chat Completions",
    anthropic_messages: "Anthropic Messages",
    gemini_generate_content: "Gemini generateContent",
  };
  return labels[protocol];
}

function isProviderType(value: string): value is ProviderType {
  return providerOptions.some((option) => option.value === value);
}

function formatCheckedAt(value: string, locale: "zh-CN" | "en-US") {
  const timestamp = Date.parse(value);
  if (!Number.isFinite(timestamp)) return locale === "zh-CN" ? "最近已检查" : "Checked recently";
  return new Intl.DateTimeFormat(locale, {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  }).format(timestamp);
}

function safeExpertsReturnTo(value: string | null): string | null {
  if (!value || value.includes("\\") || value.includes("#")) return null;
  try {
    const parsed = new URL(value, window.location.origin);
    if (parsed.origin !== window.location.origin || !parsed.pathname.startsWith("/tasks/")) {
      return null;
    }
    return `${parsed.pathname}${parsed.search}`;
  } catch {
    return null;
  }
}

function safeExpertError(error: unknown, locale: "zh-CN" | "en-US") {
  const normalized = normalizeAPIError(error);
  const code = getAPIErrorCode(normalized);
  if (normalized.status === 0) {
    return locale === "zh-CN" ? "请求未能完成，请检查网络后重试。" : "The request could not complete. Check your connection and try again.";
  }
  const message = expertErrorMessage(code, locale);
  if (message) return message;
  if (code?.startsWith("provider_") || code?.startsWith("expert_verification_")) {
    return locale === "zh-CN" ? "请求未能完成，请检查配置或稍后重试。" : "The request could not complete. Check the configuration or try again later.";
  }
  return locale === "zh-CN" ? "请求失败，请稍后重试。" : "Request failed. Try again later.";
}

function expertErrorMessage(code: string | null | undefined, locale: "zh-CN" | "en-US") {
  const zh = locale === "zh-CN";
  const messages: Record<string, [string, string]> = {
    shared_pool_weekly_limit_reached: ["本期共享额度不足。请等待共享额度重置，或使用自己的 BYOK 模型。", "Insufficient shared allowance. Wait until the shared allowance resets or use your own BYOK model."],
    shared_pool_budget_pending: ["共享额度正在被其他请求占用。请等待正在运行的请求完成后重试，或使用自己的 BYOK 模型。", "Other requests are using the shared allowance. Wait for running requests to finish, then retry, or use your own BYOK model."],
    shared_pool_usage_unavailable: ["共享模型用量暂时无法结算，请使用自己的 BYOK 模型。", "Shared model usage could not be settled. Use your own BYOK model."],
    shared_pool_billing_unavailable: ["共享模型计费配置暂不可用，请使用自己的 BYOK 模型。", "Shared model billing is unavailable. Use your own BYOK model."],
    shared_pool_request_too_large: ["本次请求超过共享模型单次限制。请减少输入，或使用自己的 BYOK 模型。", "This request exceeds the shared model limit. Reduce the input or use your own BYOK model."],
    provider_api_key_invalid: ["API key 含有无法用于请求的字符（如中文、全角符号、换行或隐藏字符），请重新复制完整密钥后保存。", "The API key contains characters that cannot be sent in a request, such as non-ASCII or hidden characters. Copy the full key again and save."],
    expert_verification_encoding_error: ["验证请求包含无法编码的字符，请检查 API key 和配置内容。", "The verification request contains characters that cannot be encoded. Check the API key and configuration."],
    provider_model_access_denied: ["服务商或中转站以团队模型权限为由拒绝了本次请求。若该模型在其他调用中可用，请联系管理员核查本次请求。", "The provider or relay rejected this request due to team/model access. If the model works in other calls, ask the administrator to investigate this request."],
    expert_verification_auth_failed: ["密钥无效或没有调用权限。", "The key is invalid or lacks permission."],
    expert_verification_region_unsupported: ["服务商不支持当前网络出口所在地区。请确认网络和服务可用地区；更换密钥未必能解决。", "The provider does not support the current network region. Check network and regional availability; replacing the key may not help."],
    expert_verification_model_not_found: ["模型或接口地址未找到，请核对模型 ID 和 Base URL。", "The model or endpoint was not found. Check the model ID and Base URL."],
    expert_verification_rate_limited: ["服务商限制了本次请求，请稍后再试。", "The provider rate-limited this request. Try again later."],
    expert_verification_timeout: ["验证请求超时，配置已保留。请稍后重试。", "The verification request timed out. Your configuration is unchanged. Try again later."],
    expert_verification_connection_failed: ["无法连接服务商，请检查网络后重试。", "Unable to reach the provider. Check the network and retry."],
    expert_verification_provider_error: ["验证未能完成，请检查配置或稍后重试。", "Verification could not complete. Check the configuration or try again later."],
    expert_verification_stale: ["配置已在验证期间改变，请重新验证。", "The configuration changed during verification. Verify again."],
    expert_verification_superseded: ["本次验证结果已过期，请查看最新状态。", "This check was superseded. See the latest status."],
    expert_verification_empty_response: ["模型未返回可用文本，本次验证未通过。", "The model returned no usable text. Verification did not pass."],
    expert_verification_response_truncated: ["模型达到输出上限，测试响应未完成，本次验证未通过。", "The test response reached its output limit and was incomplete. Verification did not pass."],
    expert_verification_response_refused: ["模型拒绝了本次测试请求，本次验证未通过。", "The model refused the test request. Verification did not pass."],
    provider_base_url_not_allowed: ["该 Base URL 不符合当前服务商配置。", "The base URL is not valid for this provider configuration."],
    expert_provider_conflict: ["相同厂商、模型、URL 和协议的配置已经存在。", "A configuration with this provider, model, URL, and protocol already exists."],
    custom_provider_endpoints_disabled: ["自定义中转站功能目前未开放。", "Custom relay endpoints are currently disabled."],
    custom_provider_limit_reached: ["自定义服务配置已达到数量上限。", "The custom service configuration limit has been reached."],
    provider_endpoint_invalid: ["Base URL 无效；保留 /v1 等前缀，不要包含 /chat/completions 等接口路径、查询参数或片段。", "Invalid Base URL. Keep prefixes such as /v1; omit operation paths such as /chat/completions, query parameters and fragments."],
    provider_endpoint_https_required: ["自定义服务必须使用 HTTPS。", "Custom services must use HTTPS."],
    provider_endpoint_host_not_allowed: ["该域名不允许作为公网模型服务地址。", "This hostname is not allowed as a public model endpoint."],
    provider_endpoint_port_not_allowed: ["自定义服务只允许 HTTPS 443 端口。", "Custom services may use HTTPS port 443 only."],
    provider_endpoint_dns_failed: ["无法解析该服务域名，请稍后重试。", "The service hostname could not be resolved. Try again later."],
    provider_endpoint_non_public_address: ["该域名解析到内网或特殊地址，已拒绝连接。", "The hostname resolves to a private or special address and was blocked."],
    provider_endpoint_redirect_blocked: ["服务返回了重定向；为安全起见未继续请求。", "The service returned a redirect, which was not followed for safety."],
    provider_endpoint_tls_failed: ["HTTPS 安全连接失败，请稍后重试；若持续失败，请联系服务商或中转站管理员。", "The HTTPS secure connection failed. Try again later; if it persists, contact the provider or relay administrator."],
    provider_endpoint_protocol_mismatch: ["服务响应格式或通信协议异常，请核对接口配置或联系服务商。", "The response format or communication protocol was invalid. Check the endpoint configuration or contact the provider."],
    provider_endpoint_response_too_large: ["服务响应超过安全大小限制。", "The service response exceeded the safe size limit."],
    provider_endpoint_probe_rate_limited: ["操作过于频繁，请稍后重试。", "Too many endpoint checks. Try again shortly."],
    provider_wire_protocol_not_supported: ["所选 API 协议暂不支持。", "The selected API protocol is not supported."],
    provider_wire_protocol_requires_custom_endpoint: ["跨协议配置必须填写中转站 Base URL。", "A cross-protocol configuration requires a relay base URL."],
    provider_auth_failed: ["API key 无效或没有调用权限。", "The API key is invalid or lacks permission."],
    provider_credentials_unavailable: ["无法读取这条连接的密钥，请重新保存密钥。", "The saved key for this connection could not be read. Save the key again."],
    provider_model_or_endpoint_not_found: ["模型名称或中转站接口路径不存在。", "The model or relay endpoint was not found."],
    byok_model_not_listed: ["当前连接已无法使用这个模型，请重新选择模型。", "This connection no longer offers this model. Select another model."],
    byok_model_endpoint_unsupported: ["当前官方接口不支持此模型，请选择其他模型。", "This model is unavailable on the official endpoint. Choose another model."],
    byok_model_invalid: ["模型 ID 格式无效，请核对后重试。", "Enter a valid model ID."],
    byok_effort_unsupported: ["当前模型已不支持此思考强度，请重新选择档位。", "This model no longer supports the saved reasoning effort. Select another effort."],
    provider_rate_limited: ["模型服务触发限流，请稍后重试。", "The model service rate-limited this request. Try again later."],
    provider_timeout: ["模型服务响应超时；配置和任务数据均已保留。", "The model service timed out; your configuration and task data are preserved."],
    provider_unreachable: ["无法连接模型服务，请检查 URL、网络或服务状态。", "Unable to reach the model service. Check the URL, network, or service status."],
    provider_request_rejected: ["模型服务拒绝了请求，请检查模型名称和接口协议。", "The model service rejected the request. Check the model name and API protocol."],
    provider_upstream_unavailable: ["模型服务当前不可用，请稍后重试。", "The model service is unavailable. Try again later."],
    provider_response_invalid: ["模型服务返回了无法识别的响应。", "The model service returned an invalid response."],
    default_provider_not_enabled: ["只能把已启用的模型设为默认。", "Only an enabled model can be the default."],
    default_provider_replacement_required: ["请先把另一个已启用模型设为默认，再停用或删除当前默认模型。", "Set another enabled model as default before disabling or deleting the current default."],
  };
  if (code && messages[code]) return zh ? messages[code][0] : messages[code][1];
  return null;
}

function imageCapabilityLabel(expert: ExpertConfig, zh: boolean) {
  const labels = { unverified: ["未验证", "Unverified"], passed: ["已通过", "Passed"], unsupported: ["明确不支持", "Explicitly unsupported"], inconclusive: ["本次未能确认", "Inconclusive"] };
  return labels[expert.image_capability_status ?? "unverified"][zh ? 0 : 1];
}

function verificationReasonSummary(reason: string, zh: boolean) {
  const labels: Record<string, [string, string]> = {
    provider_api_key_invalid: ["密钥格式无效", "Key format error"],
    provider_credentials_unavailable: ["无法读取密钥", "Key unavailable"],
    expert_verification_encoding_error: ["请求字符编码异常", "Encoding error"],
    provider_model_access_denied: ["本次模型访问被拒", "Model denied"],
    expert_verification_auth_failed: ["密钥或权限异常", "Key/access error"],
    expert_verification_region_unsupported: ["当前地区不受支持", "Region blocked"],
    expert_verification_model_not_found: ["模型或接口未找到", "Model/API missing"],
    expert_verification_rate_limited: ["请求被限流", "Rate limited"],
    expert_verification_timeout: ["请求超时", "Request timed out"],
    expert_verification_connection_failed: ["网络连接失败", "Connection failed"],
    expert_verification_provider_error: ["验证未能完成", "Test incomplete"],
    expert_verification_stale: ["配置已变更", "Config changed"],
    expert_verification_superseded: ["本次验证已过期", "Check superseded"],
    expert_verification_empty_response: ["未返回文本", "No text returned"],
    expert_verification_response_truncated: ["测试响应未完成", "Response truncated"],
    expert_verification_response_refused: ["测试请求被拒绝", "Test refused"],
    provider_endpoint_invalid: ["接口地址格式无效", "Invalid Base URL"],
    provider_endpoint_https_required: ["地址须使用 HTTPS", "HTTPS required"],
    provider_endpoint_host_not_allowed: ["域名不允许使用", "Host blocked"],
    provider_endpoint_port_not_allowed: ["端口不允许使用", "Port blocked"],
    provider_endpoint_dns_failed: ["域名解析失败", "DNS lookup failed"],
    provider_endpoint_non_public_address: ["非公网地址被拦截", "Non-public URL"],
    provider_endpoint_redirect_blocked: ["接口重定向被拦截", "Redirect blocked"],
    provider_endpoint_tls_failed: ["安全连接失败", "TLS failed"],
    provider_endpoint_protocol_mismatch: ["响应或协议异常", "Response error"],
    provider_endpoint_response_too_large: ["响应内容过大", "Response too big"],
    provider_endpoint_probe_rate_limited: ["验证过于频繁", "Too many checks"],
    provider_wire_protocol_not_supported: ["接口协议不受支持", "Unsupported API"],
    provider_request_rejected: ["请求被拒绝", "Request rejected"],
    provider_upstream_unavailable: ["模型服务暂不可用", "Unavailable"],
    provider_response_invalid: ["响应格式异常", "Invalid response"],
    image_probe_answer_incorrect: ["测试答案不符", "Answer mismatch"],
    image_probe_response_truncated: ["测试响应未完成", "Response truncated"],
    provider_vision_not_supported: ["不支持图片", "No image support"],
    shared_pool_daily_limit_reached: ["今日共享额度用完", "Daily quota used"],
    shared_pool_sol_daily_limit_reached: ["Sol 今日半额已用完", "Sol daily half-allowance used"],
    shared_pool_weekly_limit_reached: ["本期共享额度不足", "Insufficient shared allowance"],
    shared_pool_budget_pending: ["共享调用结算中", "Shared calls settling"],
    shared_pool_usage_unavailable: ["调用用量待确认", "Usage unconfirmed"],
    shared_pool_billing_unavailable: ["共享计费暂不可用", "Shared billing unavailable"],
    shared_pool_request_too_large: ["输入超出共享限制", "Shared input limit exceeded"],
    shared_pool_disabled: ["共享模型已关闭", "Shared pool off"],
  };
  const aliases: Record<string, string> = {
    provider_auth_failed: "expert_verification_auth_failed",
    provider_model_or_endpoint_not_found: "expert_verification_model_not_found",
    provider_rate_limited: "expert_verification_rate_limited",
    provider_timeout: "expert_verification_timeout",
    provider_unreachable: "expert_verification_connection_failed",
  };
  return labels[aliases[reason] ?? reason]?.[zh ? 0 : 1] ?? (zh ? "验证未能完成" : "Test incomplete");
}

function imageReasonLabel(reason: string, zh: boolean) {
  const labels: Record<string, string[]> = {
    image_probe_answer_correct: ["测试图片答案正确", "Test image answer was correct"],
    image_probe_answer_incorrect: ["测试答案不正确，图片能力待确认", "Incorrect test answer; image support remains uncertain"],
    image_probe_response_truncated: ["模型达到本次测试的输出上限，答案尚未完成；图片能力仍未确认，可稍后重试。", "The model reached the test output limit before completing its answer. Image support remains unconfirmed; try again later."],
    provider_vision_not_supported: ["不支持图片，仍可处理文字资料", "Images unsupported; text sources can still be used"],
    expert_verification_timeout: ["图像测试超时，图片能力待确认。请稍后重试。", "Image test timed out; support is unconfirmed. Retry later."],
    expert_verification_rate_limited: ["上游限流，请稍后再试", "Upstream rate limit"],
    expert_verification_auth_failed: ["请求被拒绝，请检查密钥或该模型的调用权限。", "The request was denied. Check the key or access to this model."],
    expert_verification_connection_failed: ["网络连接失败", "Network connection failed"],
    expert_verification_model_not_found: ["模型或端点不存在", "Model or endpoint not found"],
    shared_pool_daily_limit_reached: ["共享模型日额度已用完，可等待重置或配置自己的模型", "Shared daily allowance exhausted; wait for reset or use BYOK"],
    shared_pool_sol_daily_limit_reached: ["Sol 今日半额已用完，可选择 Luna、Terra 或自己的模型", "Sol's daily half-allowance is exhausted; choose Luna, Terra or your own model"],
    shared_pool_weekly_limit_reached: ["本期共享额度不足，请等待共享额度重置或使用自己的 BYOK 模型", "Insufficient shared allowance. Wait until the shared allowance resets or use your own BYOK model"],
    shared_pool_budget_pending: ["其他共享调用正在结算，请稍后重试", "Other shared calls are settling. Retry shortly"],
    shared_pool_usage_unavailable: ["调用用量尚未确认，预留金额保留。请联系管理员或使用自己的 BYOK 模型", "Usage is unconfirmed and the reservation is held. Contact an administrator or use your own BYOK model"],
    shared_pool_billing_unavailable: ["共享模型计费暂不可用，请联系管理员或使用自己的 BYOK 模型", "Shared billing is unavailable. Contact an administrator or use your own BYOK model"],
    shared_pool_request_too_large: ["输入超出共享模型单次限制，请减少内容或使用自己的 BYOK 模型", "Input exceeds the shared request limit. Reduce it or use your own BYOK model"],
    shared_pool_disabled: ["平台共享模型当前关闭", "The shared model pool is disabled"],
  };
  return labels[reason]?.[zh ? 0 : 1] ?? expertErrorMessage(reason, zh ? "zh-CN" : "en-US")
    ?? (zh ? "图像测试未完成，图片能力待确认。请稍后重试。" : "Image test incomplete; support is unconfirmed. Retry later.");
}
