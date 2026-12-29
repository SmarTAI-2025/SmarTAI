import type { SharedQuotaPeriod } from "@/lib/sharedQuota";
import type { CacheLifetime } from "./adminSharedKeys";
import { apiClient } from "./client";

export type BusinessConfigKey = "registration_invite_mode" | "shared_pool_quota_period" | "shared_pool_valid_through" | "shared_pool_weekly_limit_cents" | "allowed_email_domains" | "email_verification_expiry_seconds" | "email_verification_resend_seconds" | "email_verification_hourly_email_limit" | "email_verification_hourly_ip_limit" | "unfinished_source_quota_bytes" | "knowledge_storage_quota_bytes" | "history_query_llm_daily_limit";
export interface BusinessConfigField {
  effective: string | number;
  source: "user_override" | "global_override" | "settings" | "default";
  override: string | number | null;
  bounds: [number, number] | null;
}
export interface BusinessConfiguration {
  shared_quota_applicable?: boolean;
  shared_quota_mode?: "weekly_usd";
  scope: "global" | "user";
  owner_id: string | null;
  version: number;
  global_version: number;
  fields: Partial<Record<BusinessConfigKey, BusinessConfigField>>;
  usage?: Partial<Record<BusinessConfigKey, { used_bytes: number; limit_bytes: number; available_bytes: number; reserved_bytes: number }>>;
  model_usage?: { shared_weekly?: { quota_period?: SharedQuotaPeriod; available: boolean; spent_usd: number; reserved_usd: number; remaining_usd?: number; limit_usd: number; resets_at: string }; day: string; timezone: string; resets_at: string; history: { requests: number } };
  read_only?: {
    shared_pool_weekly_limit_cents?: number;
    email_verification_expiry_seconds: number;
    password_recovery_independent_of_registration: boolean;
    history_query_llm_daily_limit: number;
    model_quota_note: string;
  };
}
export interface BusinessConfigUpdate {
  expected_version: number;
  expected_global_version?: number;
  changes: Partial<Record<BusinessConfigKey, string | number | null>>;
  reason: string;
}
function path(ownerId?: string) {
  return `/admin/business-config${ownerId ? `/users/${encodeURIComponent(ownerId)}` : ""}`;
}
export function businessConfigQueryKey(ownerId?: string) {
  return ownerId === undefined ? ["admin-business-config"] : ["admin-business-config", ownerId];
}

export async function getBusinessConfig(ownerId?: string, signal?: AbortSignal) {
  const { data } = await apiClient.get<BusinessConfiguration>(path(ownerId), { signal });
  return data;
}
export async function saveBusinessConfig(input: BusinessConfigUpdate, key: string, ownerId?: string) {
  const { data } = await apiClient.patch<BusinessConfiguration>(path(ownerId), input, { headers: { "Idempotency-Key": key } });
  return data;
}

export interface SharedUsageReport {
  requests: { settled: number; reserved: number; unknown: number; released: number };
  settled_usd: string;
  pending_usd: string;
  unknown_usd: string;
  input_tokens: number;
  output_tokens: number;
  cached_tokens?: number;
  cache_write_tokens?: number;
  cache_write_by_lifetime?: Partial<Record<CacheLifetime, number>>;
  reasoning_tokens?: number;
  legacy_utc_days: { start: string; end: string; requests: number; estimated_input_tokens: number };
}

const amount = new Intl.NumberFormat("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 9 });

export function formatSharedUsd(value: string | number) {
  return amount.format(Number(value));
}

export async function getSharedUsage(ownerId: string, start: string, end: string, signal: AbortSignal) {
  const { data } = await apiClient.get<SharedUsageReport>(`${path(ownerId)}/shared-usage`, {
    params: { start_date: start, end_date: end }, signal,
  });
  return data;
}
