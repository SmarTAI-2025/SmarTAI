import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, useParams } from "react-router-dom";
import { apiClient } from "@/api/client";
import { businessConfigQueryKey, formatSharedUsd, getBusinessConfig, getSharedUsage } from "@/api/adminBusinessConfig";
import type { AdminUser } from "@/types/education";
import { Button } from "@/components/ui/Button";
import { accountDescription } from "./adminUserLabels";
import { Card, SectionHeader } from "@/components/ui/Card";
import { ConfigEditor } from "./AdminBusinessConfigPage";

function recentDays(days: number) {
  // Build calendar dates independently of the administrator’s local timezone.
  const end = new Date(Date.now() + 8 * 3600_000).toISOString().slice(0, 10);
  const start = new Date(end + "T00:00:00Z");
  start.setUTCDate(start.getUTCDate() - days + 1);
  return { start: start.toISOString().slice(0, 10), end };
}

function UsageReport({ ownerId }: { ownerId: string }) {
  const [days, setDays] = useState("7");
  const [custom, setCustom] = useState(() => recentDays(7));
  const range = days === "custom" ? custom : recentDays(Number(days));
  const valid = Boolean(range.start && range.end && range.start <= range.end);
  const report = useQuery({
    queryKey: ["admin", "shared-usage", ownerId, range.start, range.end],
    queryFn: ({ signal }) => getSharedUsage(ownerId, range.start, range.end, signal),
    enabled: valid, retry: false,
  });
  const data = report.data;
  const writesByLifetime = Object.entries(data?.cache_write_by_lifetime ?? {});
  const unclassifiedWrites = (data?.cache_write_tokens ?? 0) - writesByLifetime.reduce((total, [, count]) => total + count, 0);
  const inputClass = "h-10 min-w-0 rounded-md border bg-background px-3";
  return <Card className="space-y-4">
    <h2 className="font-semibold">共享 API 费用</h2>
    <div className="flex flex-wrap items-end gap-3 text-sm">
      <label className="grid gap-1">时间范围<select className={inputClass} value={days} onChange={e => {
        if (e.target.value === "custom") setCustom(range);
        setDays(e.target.value);
      }}>
        <option value="1">今天</option><option value="7">近 7 天</option><option value="30">近 30 天</option><option value="custom">自定义日期</option>
      </select></label>
      {days === "custom" && <>
        <label className="grid gap-1">开始日期<input type="date" min="1970-01-01" className={inputClass} value={custom.start} onChange={e => setCustom({ ...custom, start: e.target.value })} /></label>
        <label className="grid gap-1">结束日期<input type="date" min={custom.start || "1970-01-01"} className={inputClass} value={custom.end} onChange={e => setCustom({ ...custom, end: e.target.value })} /></label>
      </>}
      {valid && <Button variant="secondary" disabled={report.isFetching} onClick={() => void report.refetch()}>刷新费用</Button>}
    </div>
    {!valid ? <p role="alert">请选择完整日期，结束日期须等于或晚于开始日期。</p> : <>
      <p className="text-sm text-muted-foreground">{range.start} 至 {range.end}，含首尾两天。按请求开始时的新加坡日期统计。</p>
      {report.isPending ? <p role="status">正在读取费用…</p> : report.isError || !data ? <p role="alert">费用读取失败，请刷新费用重试。</p> : <>
        <dl className="grid gap-3 sm:grid-cols-3">
          {[
            ["已结算费用", data.settled_usd, data.requests.settled],
            ["在途预留", data.pending_usd, data.requests.reserved],
            ["用量未知的预留", data.unknown_usd, data.requests.unknown],
          ].map(([title, amount, count]) => <div key={title} className="rounded-md bg-muted/50 p-3">
            <dt className="text-sm text-muted-foreground">{title}</dt><dd className="mt-2 break-all font-semibold tabular-nums">${formatSharedUsd(amount)}</dd>
            <dd className="mt-1 text-xs text-muted-foreground">{count} 次</dd>
          </div>)}
        </dl>
        <p className="text-sm">已结算输入 {data.input_tokens.toLocaleString()} token，输出 {data.output_tokens.toLocaleString()} token。已释放预留 {data.requests.released} 次。</p>
        {data.cached_tokens !== undefined && <p className="text-sm">
          缓存读取 {data.cached_tokens.toLocaleString()} token，缓存写入 {(data.cache_write_tokens ?? 0).toLocaleString()} token。
          {writesByLifetime.map(([lifetime, count]) => <span key={lifetime}> {lifetime} 写入 {count.toLocaleString()}。</span>)}
          {unclassifiedWrites > 0 && <span> 未区分时长 {unclassifiedWrites.toLocaleString()}。</span>}
          {!!data.reasoning_tokens && <span> 输出已包含 {data.reasoning_tokens.toLocaleString()} 个思考 token。</span>}
        </p>}
        <p className="text-xs text-muted-foreground">已结算费用按供应商返回的用量和请求对应的费率计算。预留金额单列，个人 API Key 用量另计。</p>
        {data.legacy_utc_days.requests > 0 && <p className="rounded-md bg-muted p-3 text-sm">旧版按日记录仅有请求次数和估算输入。与查询范围重叠的 UTC 日期（{data.legacy_utc_days.start} 至 {data.legacy_utc_days.end}）合计 {data.legacy_utc_days.requests} 次，估算 {data.legacy_utc_days.estimated_input_tokens.toLocaleString()} 个输入 token。首尾 UTC 日可能含区间外请求，费用未知。</p>}
      </>}
    </>}
  </Card>;
}

export function AdminUserSharedUsagePage() {
  const { userId = "" } = useParams();
  const user = useQuery({
    queryKey: ["admin", "user", userId],
    queryFn: async ({ signal }) => (await apiClient.get<AdminUser>(`/admin/users/${encodeURIComponent(userId)}`, { signal })).data,
  });
  const config = useQuery({
    queryKey: businessConfigQueryKey(userId),
    queryFn: ({ signal }) => getBusinessConfig(userId, signal), retry: false, gcTime: 0,
  });
  return <div className="max-w-4xl space-y-5">
    <Link className="text-sm font-medium text-primary" to="/admin/users">← 返回用户管理</Link>
    {user.isPending ? <p role="status">正在加载账号…</p> : user.isError ? <Card role="alert">无法读取账号。<Button onClick={() => void user.refetch()}>重试</Button></Card> : <>
      <SectionHeader title={`${user.data.username} 的共享用量与限额`} description={accountDescription(user.data)} />
      {user.data.account_type === "demo" ? <Card><p>此 Demo 临时账号使用全平台共用的 Demo 日额度。系统仅记录汇总请求次数和估算输入量，没有该账号的费用明细或个人共享额度。</p></Card> : <>
      <UsageReport key={userId} ownerId={userId} />
      {user.data.closure ? <p>该账号正在销户，无法修改限额。</p> : config.data ? <ConfigEditor key={userId} initial={config.data} sharedOnly reload={async () => {
        const result = await config.refetch({ throwOnError: true });
        return result.data!;
      }} /> : config.isPending ? <p role="status">正在载入用户限额…</p> : <Card role="alert">限额读取失败。<Button onClick={() => void config.refetch()}>重试</Button></Card>}
      </>}
    </>}
  </div>;
}
