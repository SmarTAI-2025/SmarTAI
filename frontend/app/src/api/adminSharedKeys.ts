import { apiClient } from "./client";

export interface SharedKey {
  id: string;
  connection_id?: string | null;
  catalog_status?: string; catalog?: { id: string; reasoning_efforts: string[] }[]; unavailable?: string[];
  offers?: Record<string, boolean>;
  label: string;
  enabled: boolean;
  upstream_exhausted: boolean;
  source: "admin" | "environment";
  limit_cents: number | null;
  spent_usd: number;
  held_usd: number;
}
export type WireProtocol = "openai_chat_completions" | "anthropic_messages" | "gemini_generate_content";
export interface Tariff {
  input_rate: number; cached_rate: number; write_rate: number; output_rate: number;
  max_input: number; max_output: number; served_model?: string | null;
}
export interface PlatformModel {
  id: string; model: string; public_name: string; reasoning_effort: string | null; tariff: Tariff;
}
export interface Connection {
  id: string; label: string; provider_type: string; endpoint_identity: string; wire_protocol: WireProtocol;
  manual_efforts: Record<string, string[]>; models: PlatformModel[];
}
export interface PlatformProvider {
  provider_type: string; display_name: string; default_base_url: string; wire_protocol: WireProtocol; base_url_editable: boolean;
}
export type KeyMode = "sequential" | "round_robin";
export interface KeyPool {
  version: number;
  mode: KeyMode;
  pool_enabled: boolean;
  quota_mode: string;
  keys: SharedKey[];
  connections?: Connection[];
  providers?: PlatformProvider[];
}
export type KeyCommand =
  | { action: "create_connection"; label: string; provider_type: string; base_url: string | null; wire_protocol: WireProtocol }
  | { action: "remove_connection"; connection_id: string }
  | { action: "refresh_models"; connection_id: string; key_id: string }
  | { action: "publish"; connection_id: string; key_id: string; model: string; public_name: string; reasoning_effort: string | null; tariff: Tariff }
  | { action: "set_offer"; id: string; model_id: string; enabled: boolean }
  | { action: "unpublish"; id: string }
  | { action: "add"; connection_id?: string; label: string; secret: string; limit_cents: number | null }
  | { action: "edit"; id: string; label: string; secret?: string; limit_cents: number | null }
  | { action: "set_enabled"; id: string; enabled: boolean }
  | { action: "remove"; id: string }
  | { action: "mode"; mode: KeyMode }
  | { action: "reorder"; ids: string[] };

export async function loadSharedKeys(signal?: AbortSignal) {
  return (await apiClient.get<KeyPool>("/admin/shared-keys", { signal })).data;
}

export async function changeSharedKeys(command: KeyCommand, version: number) {
  await apiClient.post("/admin/shared-keys", { expected_version: version, command }, {
    headers: { "Idempotency-Key": crypto.randomUUID() },
  });
}
