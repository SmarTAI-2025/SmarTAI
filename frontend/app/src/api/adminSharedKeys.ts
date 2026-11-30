import { apiClient } from "./client";

export interface SharedKey {
  id: string;
  label: string;
  enabled: boolean;
  upstream_exhausted: boolean;
  source: "admin" | "environment";
  limit_cents: number | null;
  spent_usd: number;
  held_usd: number;
}
export type KeyMode = "sequential" | "round_robin";
export interface KeyPool {
  version: number;
  mode: KeyMode;
  pool_enabled: boolean;
  quota_mode: string;
  keys: SharedKey[];
}
export type KeyCommand =
  | { action: "add"; label: string; secret: string; limit_cents: number | null }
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
