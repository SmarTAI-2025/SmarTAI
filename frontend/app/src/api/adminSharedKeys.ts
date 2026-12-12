import type { ReasoningEffort } from "@/types";
import { apiClient } from "./client";

export interface SharedKey {
  id: string;
  connection_id?: string | null;
  catalog_status?: string; catalog?: { id: string; reasoning_efforts: ReasoningEffort[] }[];
  models?: PlatformModel[];
  label: string;
  enabled: boolean;
  upstream_exhausted: boolean;
  source: "admin";
  limit_cents: number | null;
  spent_usd: number;
  held_usd: number;
}
export type WireProtocol = "openai_chat_completions" | "anthropic_messages" | "gemini_generate_content";
export type CacheLifetime = "5m" | "30m" | "1h" | "12h";
export interface TariffRates {
  input_rate: number; cached_rate: number; write_rate: number; output_rate: number;
  cache_write_rates?: Partial<Record<CacheLifetime, number>>;
  request_fee_nano_usd?: number;
}
export interface TariffTier extends TariffRates {
  max_input_tokens?: number;
  max_output_tokens?: number;
}
export interface Tariff extends TariffRates {
  served_model?: string | null;
  context_tiers?: TariffTier[];
}
export interface PlatformModel {
  id: string; model: string; public_name: string; tariff: Tariff;
  allow_user_effort: boolean; reasoning_effort: ReasoningEffort | null;
  enabled: boolean; unavailable: boolean; effort_unavailable?: boolean;
}
export interface Connection {
  id: string; label: string; provider_type: string; endpoint_identity: string; wire_protocol: WireProtocol;
  official: boolean; manual_efforts: Record<string, ReasoningEffort[]>;
}
export interface PlatformProvider {
  provider_type: string; display_name: string; default_base_url: string; wire_protocol: WireProtocol; base_url_editable: boolean;
}
export type KeyMode = "sequential" | "round_robin";
export interface PublishedModel {
  id: string;
  public_name: string;
  visible: boolean;
  custom_order: boolean;
  sources: { key_id: string; label: string; connection_label: string; models: string[];
    available: boolean; efforts: ReasoningEffort[] }[];
}
export interface KeyPool {
  version: number;
  mode: KeyMode;
  pool_enabled: boolean;
  quota_mode: string;
  keys: SharedKey[];
  connections?: Connection[];
  providers?: PlatformProvider[];
  published_models?: PublishedModel[];
  demo_model?: string;
  demo_managed?: boolean;
  demo_environment_key_configured?: boolean;
  copy_source_version?: number;
  copy_sources?: { id: string; public_name: string; model: string; key_label: string; connection_label: string }[];
}
export type KeyCommand =
  | { action: "create_connection"; label: string; provider_type: string; base_url: string | null; wire_protocol: WireProtocol }
  | { action: "remove_connection"; connection_id: string }
  | { action: "refresh_models"; connection_id: string; key_id: string }
  | { action: "publish"; connection_id: string; key_id: string; model: string; public_name: string; offer_id?: string; allow_user_effort: boolean; reasoning_effort: ReasoningEffort | null; tariff: Tariff }
  | { action: "set_offer"; id: string; model_id: string; enabled: boolean }
  | { action: "unpublish"; id: string; key_id: string }
  | { action: "add"; connection_id: string; label: string; secret: string; limit_cents: number | null }
  | { action: "edit"; id: string; label: string; secret?: string; connection_id?: string; limit_cents: number | null }
  | { action: "set_enabled"; id: string; enabled: boolean }
  | { action: "reset_billing"; id: string }
  | { action: "remove"; id: string }
  | { action: "mode"; mode: KeyMode }
  | { action: "reorder_model"; public_name: string; key_ids: string[] | null }
  | { action: "reorder"; ids: string[] }
  | { action: "copy_model"; offer_id: string; source_version: number };

export async function loadSharedKeys(signal?: AbortSignal, demo = false) {
  return (await apiClient.get<KeyPool>("/admin/platform-pool", { signal, params: demo ? { scope: "demo" } : undefined })).data;
}

export async function changeSharedKeys(command: KeyCommand, version: number, demo = false) {
  const response = await apiClient.post<{ version: number; catalog_status?: string }>(
    "/admin/platform-pool", { expected_version: version, command },
    { headers: { "Idempotency-Key": crypto.randomUUID() }, params: demo ? { scope: "demo" } : undefined },
  );
  return response.data;
}
