export interface ModelPresentationSource {
  provider_id: string;
  provider_type: string;
  model: string;
  display_name?: string | null;
  configured_display_name?: string | null;
  resolved_display_name?: string | null;
  endpoint_descriptor?: string | null;
  is_shared?: boolean;
  reasoning_effort?: string | null;
}

const OPAQUE_PROVIDER_LABEL = /^(?:[a-f0-9]{24,}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}|(?:cfg|config|provider)[_-][a-z0-9_-]{12,})$/i;

const PROVIDER_NAMES: Record<string, string> = {
  anthropic: "Claude (Anthropic)",
  gemini: "Google Gemini",
  openai: "GPT (OpenAI)",
  xai: "xAI Grok",
  zhipu: "Zhipu (智谱)",
  deepseek: "DeepSeek",
  moonshot: "Kimi (Moonshot)",
  qwen: "Qwen (通义千问)",
  tencent: "Tencent (TokenHub)",
  doubao: "Doubao (火山方舟)",
  minimax: "MiniMax",
};

export function providerDisplayName(providerType: string): string {
  const normalized = providerType.trim().toLowerCase();
  return PROVIDER_NAMES[normalized] ?? (providerType.trim() || "Model provider");
}

export function hasFriendlyModelName(expert: ModelPresentationSource): boolean {
  const displayName = (
    "configured_display_name" in expert
      ? expert.configured_display_name
      : expert.display_name
  )?.trim();
  if (!displayName) return false;
  if (displayName === expert.provider_id.trim()) return false;
  return !OPAQUE_PROVIDER_LABEL.test(displayName);
}

export function modelDisplayName(expert: ModelPresentationSource): string {
  if (expert.is_shared && expert.provider_type === "platform") {
    return expert.reasoning_effort ? `${expert.model} · ${expert.reasoning_effort}` : expert.model;
  }
  const resolved = expert.resolved_display_name?.trim();
  if (resolved) return resolved;
  if (hasFriendlyModelName(expert)) return expert.display_name!.trim();
  return expert.model.trim() || providerDisplayName(expert.provider_type);
}

export function modelSecondaryLabel(expert: ModelPresentationSource): string {
  if (expert.is_shared && expert.provider_type === "platform") return "";
  const provider = providerDisplayName(expert.provider_type);
  const model = expert.model.trim();
  const endpoint = expert.endpoint_descriptor?.trim();
  const identity = hasFriendlyModelName(expert) && model
    ? `${provider} · ${model}`
    : provider;
  return endpoint ? `${identity} · ${endpoint}` : identity;
}

const nameOrder = new Intl.Collator("zh-CN", { numeric: true, sensitivity: "base" });

export function sortByName<T>(items: readonly T[], label: (item: T) => string): T[] {
  return [...items].sort((a, b) => nameOrder.compare(label(a), label(b)));
}

export function modelChoices<T extends ModelPresentationSource & { shared_model_group_id?: string | null }>(
  models: readonly T[],
): T[] {
  const choices = models.filter(model => !model.shared_model_group_id || model.provider_id === model.shared_model_group_id);
  // Keep personal entries in place and the original reasoning variants in provider order.
  const shared = (model: T) => model.is_shared || model.provider_type === "platform" || model.shared_model_group_id;
  const ordered = sortByName(choices.filter(shared), modelDisplayName);
  let index = 0;
  return choices.map(model => shared(model) ? ordered[index++] : model);
}

// Model availability comes from the user's registry. Only recognition stages can use dedicated OCR.
export function enabledStageProviders<T extends { enabled: boolean; provider_kind?: string }>(
  providers: readonly T[] | undefined, stage: "recognition" | "llm",
): T[] {
  return (providers ?? []).filter(provider => provider.enabled && (stage === "recognition" || provider.provider_kind !== "ocr"));
}

// Stable within each provider; sorting must not change the selected/default model.
export const PROVIDER_ORDER = [
  "gemini", "openai", "anthropic", "xai", "deepseek", "zhipu",
  "moonshot", "qwen", "tencent", "doubao", "minimax", "platform", "baidu_unlimited_ocr",
] as const;

export function sortByProvider<T extends { provider_type?: string | null }>(items: readonly T[]): T[] {
  const rank = (item: T) => {
    const index = PROVIDER_ORDER.findIndex((provider) => provider === item.provider_type);
    return index < 0 ? PROVIDER_ORDER.length : index;
  };
  return [...items].sort((a, b) => rank(a) - rank(b));
}
