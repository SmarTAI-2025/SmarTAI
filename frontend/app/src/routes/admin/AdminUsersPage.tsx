import { useState } from "react";
import { Link } from "react-router-dom";
import { ArrowDown, ArrowUp, ArrowUpDown } from "lucide-react";
import type { AdminUser } from "@/types/education";
import type { AdminUserFilters, AdminUserSort } from "@/api/admin";
import { useAdminUsers } from "@/api/hooks/admin";
import { Button } from "@/components/ui/Button";
import { roleLabels } from "./adminUserLabels";
import { Card, SectionHeader } from "@/components/ui/Card";
import { EmptyState } from "@/components/ui/EmptyState";

const columns: [AdminUserSort, string][] = [
  ["username", "用户名"], ["email", "邮箱"], ["account_type", "账号类型"],
  ["role", "角色"], ["access", "访问权限"], ["created_at", "创建日期"],
];
const singaporeDate = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Singapore", year: "numeric", month: "2-digit", day: "2-digit",
});

export function AdminUsersPage() {
  const [search, setSearch] = useState("");
  const [role, setRole] = useState("");
  const [accountType, setAccountType] = useState<AdminUserFilters["account_type"]>();
  const [sortBy, setSortBy] = useState<AdminUserSort>("created_at");
  const [direction, setDirection] = useState<"asc" | "desc">("asc");
  const [page, setPage] = useState(1);
  const users = useAdminUsers({
    search: search || undefined, role: role || undefined, account_type: accountType,
    sort_by: sortBy, direction, page, page_size: 25,
  });
  const result = users.data;
  const items: AdminUser[] = Array.isArray(result) ? result : result?.items ?? [];
  function orderBy(key: AdminUserSort) {
    setDirection(key === sortBy && direction === "asc" ? "desc" : "asc");
    setSortBy(key);
    setPage(1);
  }
  return <div className="space-y-5">
    <SectionHeader title="用户管理" description="搜索账号，查看共享 API 用量，调整限额和访问权限。" />
    <Card className="flex flex-wrap gap-4">
      <label className="grid grow gap-1 text-sm"><span>搜索用户</span><input className="h-10 rounded-md border bg-background px-3" maxLength={128} placeholder="用户名、邮箱片段或完整账号 ID" value={search} onChange={e => { setSearch(e.target.value); setPage(1); }} /></label>
      <label className="grid gap-1 text-sm"><span>账号类型</span><select className="h-10 rounded-md border bg-background px-3" value={accountType ?? ""} onChange={e => {
        setAccountType(e.target.value === "registered" || e.target.value === "demo" ? e.target.value : undefined);
        setPage(1);
      }}><option value="">全部账号</option><option value="registered">正式账号</option><option value="demo">Demo 临时账号</option></select></label>
      <label className="grid gap-1 text-sm"><span>角色</span><select className="h-10 rounded-md border bg-background px-3" value={role} onChange={e => { setRole(e.target.value); setPage(1); }}><option value="">全部</option>{Object.entries(roleLabels).map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></label>
    </Card>
    <Card className="overflow-x-auto p-0">
      {users.isLoading ? <p role="status" className="p-6">加载中...</p> : users.isError ? <div role="alert" className="p-6">加载失败，请重试。 <Button onClick={() => void users.refetch()}>重试</Button></div> : !items.length ? <EmptyState title="暂无用户" description="没有符合筛选条件的账号。" /> :
      <table className="w-full min-w-[840px] text-left text-sm">
        <thead className="border-b bg-muted/40 text-muted-foreground"><tr>
          {columns.map(([key, title]) => {
            const active = key === sortBy;
            const Icon = active ? (direction === "asc" ? ArrowUp : ArrowDown) : ArrowUpDown;
            return <th key={key} scope="col" className="px-3 py-2" aria-sort={active ? (direction === "asc" ? "ascending" : "descending") : undefined}>
              <button onClick={() => orderBy(key)} className="inline-flex items-center gap-1 whitespace-nowrap py-1 hover:text-primary" aria-label={`按${title}排序`}>
                {title}<Icon size={13} aria-hidden="true" />
              </button>
            </th>;
          })}
          <th scope="col" className="px-3 py-2">操作</th>
        </tr></thead><tbody>
          {items.map(u => <tr key={u.id} className="border-b last:border-0">
            <td className="px-3 py-4 font-medium"><Link className="text-primary hover:underline" to={`/admin/users/${u.id}`}>{u.username}</Link></td>
            <td className="px-3 py-4">{u.email || "未设置"}</td>
            <td className="whitespace-nowrap px-3 py-4">{u.account_type === "demo" ? "Demo 临时账号" : "正式账号"}</td>
            <td className="px-3 py-4">{roleLabels[u.role]}</td>
            <td className="whitespace-nowrap px-3 py-4">{!u.is_active ? "禁止登录" : u.is_read_only ? "只读浏览" : "正常使用"}</td>
            <td className="whitespace-nowrap px-3 py-4"><time dateTime={new Date(u.created_at * 1000).toISOString()} title="新加坡时间">{singaporeDate.format(u.created_at * 1000)}</time></td>
            <td className="px-3 py-4"><div className="flex flex-wrap gap-2">
              <Link className="inline-flex whitespace-nowrap rounded-md border px-3 py-2 font-medium text-primary hover:bg-muted" to={`/admin/users/${encodeURIComponent(u.id)}/shared-usage`}>共享用量与限额</Link>
              <Link className="inline-flex whitespace-nowrap rounded-md border px-3 py-2 font-medium text-primary hover:bg-muted" to={`/admin/users/${u.id}`}>管理账号</Link>
            </div></td>
          </tr>)}
        </tbody></table>}
    </Card>
    {result && !Array.isArray(result) && result.total > 0 && <div className="flex items-center justify-between gap-3 text-sm"><span>共 {result.total} 个账号 · 第 {page} 页</span><div className="flex gap-2"><Button variant="secondary" disabled={page <= 1} onClick={() => setPage(p => p - 1)}>上一页</Button><Button variant="secondary" disabled={!result.has_next} onClick={() => setPage(p => p + 1)}>下一页</Button></div></div>}
  </div>;
}
