import { useQuery } from "@tanstack/react-query";
import { apiClient } from "@/api/client";
import { useI18n } from "@/i18n/I18nProvider";
import { sharedQuotaPeriod, type SharedQuotaPeriod } from "@/lib/sharedQuota";
import { Button } from "@/components/ui/Button";

type SharedUsage = { quota_period?: SharedQuotaPeriod; available: boolean; valid_through?: string | null; limit_usd: number; spent_usd: number; reserved_usd: number; remaining_usd: number; resets_at: string; unknown_requests: number };
type Usage = { shared_pool_enabled: boolean; shared_quota_mode: string; shared_weekly?: SharedUsage; history: { requests: number; request_limit: number } };

export function ModelQuotaCard() {
  const { locale } = useI18n();
  const zh = locale === "zh-CN";
  const quota = useQuery({
    queryKey: ["model-quota"],
    queryFn: async () => (await apiClient.get<Usage>("/experts/quota")).data,
    retry: false,
    refetchInterval: 15_000,
    refetchOnWindowFocus: "always",
  });
  const q = quota.data;
  const w = q?.shared_quota_mode === "weekly_usd" ? q.shared_weekly : undefined;
  const period = sharedQuotaPeriod(w?.quota_period);
  const title = zh ? `共享模型${period.unitZh}额度` : `${period.en} shared allowance`;
  const dollars = (n: number) => `$${n.toFixed(2)}`;
  return <section className="rounded-[10px] border bg-card p-5 space-y-3" aria-label={title}>
    <div className="flex flex-wrap items-center justify-between gap-2"><h2 className="font-semibold">{title}</h2><Button variant="secondary" disabled={quota.isFetching} onClick={() => void quota.refetch()}>{zh ? "刷新用量" : "Refresh usage"}</Button></div>
    {quota.isError && w && <p role="alert" className="text-sm">{zh ? "刷新失败，显示的是上次读取的用量。请重试。" : "Refresh failed. Showing the last known usage; please retry."}</p>}
    {quota.isPending ? <p role="status">{zh ? "读取用量中…" : "Loading usage…"}</p> : !w ? <p role="alert">{zh ? "暂时无法读取共享额度，请重试。" : "Shared allowance unavailable; please retry."}</p> : <>
      <p className="text-sm">{zh ? "本期已用" : "Spent this period"}：{dollars(w.spent_usd)}{w.available && ` / ${dollars(w.limit_usd)}`}</p>
      <p className="text-sm text-muted-foreground">{zh ? `已开放模型共用额度，${period.resetZh} 重置。` : `Available models share one allowance. Resets ${period.resetEn}.`}</p>
      <p className="text-sm">{zh ? "可用免费金额" : "Available free allowance"}：{dollars(Math.max(0, w.available ? w.remaining_usd : 0))}{w.valid_through && ` · ${zh ? "有效至" : "Valid through"} ${w.valid_through} (UTC+8)`}</p>
      {w.remaining_usd < 0 && <p role="status" className="text-sm text-amber-700">{zh ? "本期结算余额" : "Balance after settlement"} · {new Intl.NumberFormat(locale, { style: "currency", currency: "USD", maximumFractionDigits: 9 }).format(w.remaining_usd)}</p>}
      {!w.available && <p role="status" className="text-sm">{zh ? "当前没有可用免费额度。" : "No free allowance is currently available."}</p>}
      {w.reserved_usd > 0 && <p className="text-sm">{zh ? "待结算预留" : "Reserved pending settlement"}：{dollars(w.reserved_usd)}</p>}
      {w.unknown_requests > 0 && <p role="status" className="text-sm text-amber-700">{zh ? "部分调用用量尚未确认。确认后按实际用量结算。" : "Some calls have unconfirmed usage. They will be charged based on actual usage once confirmed."}</p>}
      {w.available && w.spent_usd >= w.limit_usd && <p role="status" className="text-sm text-amber-700">{zh ? "本期共享额度已用完，请等待重置或使用自己的 BYOK 模型。" : "Shared allowance exhausted. Wait for reset or use your own BYOK model."}</p>}
      <details className="text-xs text-muted-foreground"><summary className="cursor-pointer">{zh ? "额度说明" : "Allowance details"}</summary><p className="mt-2 leading-5">{zh ? "费用按返回的用量和平台为该模型配置的单价计算。预留金额不是已消费金额，结算后释放未使用部分。个人 BYOK 独立。下次重置：" : "Cost uses reported usage and the configured model rates. Reservations are not spending; unused funds are released after settlement. Personal BYOK is separate. Next reset: "}{w.resets_at}</p></details>
    </>}
    {q?.history && <p className="text-sm">{zh ? "任务 Ask 每日调用" : "Daily Task Ask calls"}：{q.history.requests} / {q.history.request_limit < 0 ? (zh ? "无限制" : "Unlimited") : q.history.request_limit}</p>}
    {q && !q.shared_pool_enabled && <p className="text-sm text-muted-foreground">{zh ? "平台共享模型暂未开放。" : "Shared models are currently unavailable."}</p>}
  </section>;
}
