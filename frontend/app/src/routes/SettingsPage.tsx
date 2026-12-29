import { StudentIdentity } from "@/components/auth/StudentIdentity";
import { OriginalStorage } from "@/components/tasks/OriginalStorage";
import { LocalDraftManager } from "@/components/ui/LocalDraftManager";
import { HardDrive, Languages, LoaderCircle, MonitorCog, ShieldCheck } from "lucide-react";
import { useQuery } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { ModelQuotaCard } from "@/components/ModelQuotaCard";
import { useCurrentUser } from "@/api/hooks";
import { getSourceStorageUsage } from "@/api/tasks";
import { useI18n } from "@/i18n/I18nProvider";
import type { Locale } from "@/i18n/messages";
import { cn } from "@/lib/cn";
import { type ThemeMode, useTheme } from "@/theme/ThemeProvider";

const themeOptions: Array<{ value: ThemeMode; zh: string; en: string }> = [
  { value: "light", zh: "浅色", en: "Light" },
  { value: "dark", zh: "深色", en: "Dark" },
  { value: "system", zh: "跟随系统", en: "System" },
];

export function SettingsPage() {
  const { locale, setLocale } = useI18n();
  const { theme, setTheme } = useTheme();
  const userQuery = useCurrentUser();
  const user = userQuery.data;
  const student = user?.role === "student";
  const personalAccount = student || user?.role === "teacher";
  const sourceUsageQuery = useQuery({
    queryKey: ["source-storage", "usage"],
    queryFn: getSourceStorageUsage,
    enabled: personalAccount,
    refetchInterval: (query) => {
      const usage = query.state.data;
      return usage && (usage.cleanup_pending_count > 0 || usage.retrying_cleanup_count > 0)
        ? 3_000
        : false;
    },
  });
  const sourceUsage = sourceUsageQuery.data;

  return (
    <div>
      <header>
        <h1 className="text-[28px] font-bold leading-[38px] tracking-[-0.025em] text-foreground">
          {tx(locale, "账户设置", "Account settings")}
        </h1>
        <p className="mt-1 text-[13px] leading-5 text-muted-foreground">
          {tx(
            locale,
            "查看当前登录账号，并调整这台设备上的界面偏好。",
            "Review the signed-in account and adjust interface preferences for this device.",
          )}
        </p>
      </header>
      <LocalDraftManager student={student} />
      {personalAccount && <div className="mt-7"><ModelQuotaCard /></div>}

      <section
        aria-labelledby="account-profile-title"
        className="mt-7 overflow-hidden rounded-[10px] border bg-card"
      >
        <div className="flex flex-col gap-4 border-b px-5 py-5 sm:flex-row sm:items-center sm:px-6">
          <span className="flex h-12 w-12 shrink-0 items-center justify-center rounded-full bg-primary/[0.1] text-lg font-bold text-primary">
            {userInitial(user?.username)}
          </span>
          <div className="min-w-0">
            <h2
              id="account-profile-title"
              className="truncate text-[18px] font-bold leading-6 text-foreground"
            >
              {user?.username ?? tx(locale, "正在读取账号…", "Loading account…")}
            </h2>
          </div>
          <span className="sm:ml-auto inline-flex h-7 w-fit items-center rounded-full bg-emerald-50 px-3 text-[11px] font-semibold text-emerald-700">
            {tx(locale, "已登录", "Signed in")}
          </span>
        </div>

        <dl className="grid sm:grid-cols-3">
          <AccountFact
            label={tx(locale, "用户名", "Username")}
            value={user?.username ?? "—"}
          />
          <AccountFact
            label={tx(locale, "邮箱", "Email")}
            value={user?.email || tx(locale, "未设置", "Not set")}
            divided
          />
          <AccountFact
            label={tx(locale, "账号角色", "Account role")}
            value={
              user
                ? roleLabel(locale, user.role)
                : "—"
            }
            divided
          />
        </dl>
        {student && <StudentIdentity />}
      </section>

      {personalAccount ? (
        <section
          aria-labelledby="source-storage-title"
          className="mt-5 overflow-hidden rounded-[10px] border bg-card"
        >
          <div className="flex items-start gap-3 border-b px-5 py-4 sm:px-6">
            <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-[8px] bg-blue-50 text-primary dark:bg-blue-950/40">
              <HardDrive aria-hidden="true" className="h-[18px] w-[18px]" />
            </span>
            <div className="min-w-0 flex-1">
              <h2 id="source-storage-title" className="text-[17px] font-bold text-foreground">
                {tx(locale, "任务原文件空间", "Task-original storage")}
              </h2>
              <p className="mt-1 text-[11px] leading-4 text-muted-foreground">
                {tx(
                  locale,
                  "题目和作答原件占用的空间。ZIP 按解压后的文件大小计算，课程资料库单独计算。",
                  "Storage used by original question and submission files. ZIP uploads count at their extracted size. Knowledge storage is separate.",
                )}
              </p>
            </div>
          </div>
          <div className="px-5 py-4 sm:px-6">
            {sourceUsageQuery.isLoading ? (
              <div role="status" className="flex items-center gap-2 text-[12px] text-muted-foreground">
                <LoaderCircle aria-hidden="true" className="h-4 w-4 animate-spin" />
                {tx(locale, "正在读取空间占用…", "Loading storage usage…")}
              </div>
            ) : sourceUsage ? (
              <>
                <div className="flex flex-wrap items-end justify-between gap-2">
                  <div>
                    <strong className="text-[20px] text-foreground">{formatBytes(sourceUsage.used_bytes)}</strong>
                    <span className="ml-1.5 text-[11px] text-muted-foreground">/ {formatBytes(sourceUsage.limit_bytes)}</span>
                  </div>
                  <span className="text-[11px] font-semibold text-muted-foreground">
                    {formatPercent(sourceUsage.used_bytes, sourceUsage.limit_bytes)}
                  </span>
                </div>
                <div className="mt-3 h-2 overflow-hidden rounded-full bg-muted" aria-label={tx(locale, "原文件空间占用", "Original-file storage usage")}>
                  <span
                    className="block h-full rounded-full bg-primary transition-[width]"
                    style={{ width: `${usagePercent(sourceUsage.used_bytes, sourceUsage.limit_bytes)}%` }}
                  />
                </div>
                {sourceUsage.used_bytes >= sourceUsage.limit_bytes && <p role="alert" className="text-sm text-danger">{tx(locale, "空间已满，请清理原件后再上传。", "Storage is full. Remove originals before uploading.")}</p>}
                <OriginalStorage formatBytes={formatBytes} />
                {Boolean(sourceUsage.temporary_zip_cleanup_bytes) && (
                  <p className="mt-3 text-[11px] leading-4 text-muted-foreground">
                    {tx(locale,
                      `临时 ZIP 还有 ${formatBytes(sourceUsage.temporary_zip_cleanup_bytes ?? 0)} 待清理，未重复计入原件空间。清理失败会自动重试。`,
                      `Temporary ZIPs awaiting cleanup use ${formatBytes(sourceUsage.temporary_zip_cleanup_bytes ?? 0)}. They do not count twice. Failed deletions retry automatically.`)}
                  </p>
                )}
                {sourceUsage.retrying_cleanup_count > 0 ? (
                  <p className="mt-3 rounded-[8px] bg-amber-50 px-3 py-2 text-[11px] leading-4 text-amber-800">
                    {tx(
                      locale,
                      `${sourceUsage.retrying_cleanup_count} 个原文件刚才未能彻底清理，系统正在自动重试；无需手动操作，成功前 ${formatBytes(sourceUsage.retrying_cleanup_bytes)} 仍计入占用。`,
                      `${sourceUsage.retrying_cleanup_count} original file(s) could not be fully cleaned just now. The backend is retrying automatically; no manual action is needed, and ${formatBytes(sourceUsage.retrying_cleanup_bytes)} remains charged until cleanup succeeds.`,
                    )}
                  </p>
                ) : sourceUsage.cleanup_pending_count > 0 ? (
                  <p className="mt-3 text-[11px] leading-4 text-muted-foreground">
                    {tx(
                      locale,
                      `系统正在自动清理 ${sourceUsage.cleanup_pending_count} 个待删除原文件；清理成功后会自动释放 ${formatBytes(sourceUsage.cleanup_pending_bytes)}。`,
                      `The backend is automatically cleaning ${sourceUsage.cleanup_pending_count} original file(s) pending deletion. ${formatBytes(sourceUsage.cleanup_pending_bytes)} will be released when cleanup succeeds.`,
                    )}
                  </p>
                ) : null}
              </>
            ) : (
              <p className="text-[11px] text-muted-foreground">
                {tx(locale, "暂时无法读取原文件空间占用。", "Task-original storage usage is temporarily unavailable.")}
              </p>
            )}
          </div>
        </section>
      ) : null}

      <section
        aria-labelledby="preferences-title"
        className="mt-5 overflow-hidden rounded-[10px] border bg-card"
      >
        <div className="border-b px-5 py-4 sm:px-6">
          <h2 id="preferences-title" className="text-[17px] font-bold text-foreground">
            {tx(locale, "界面偏好", "Interface preferences")}
          </h2>
          <p className="mt-1 text-[12px] leading-5 text-muted-foreground">
            {tx(
              locale,
              "修改后立即生效，并只保存在当前浏览器。",
              "Changes apply immediately and are stored only in this browser.",
            )}
          </p>
        </div>

        <PreferenceRow
          icon={<Languages aria-hidden="true" className="h-[18px] w-[18px]" />}
          title={tx(locale, "界面语言", "Interface language")}
          description={tx(
            locale,
            "切换导航、状态和操作文案。",
            "Switch navigation, status, and action labels.",
          )}
        >
          <SegmentedControl
            ariaLabel={tx(locale, "选择界面语言", "Select interface language")}
            options={[
              { value: "zh-CN", label: "中文" },
              { value: "en-US", label: "English" },
            ]}
            value={locale}
            onChange={(value) => setLocale(value as Locale)}
          />
        </PreferenceRow>

        <PreferenceRow
          icon={<MonitorCog aria-hidden="true" className="h-[18px] w-[18px]" />}
          title={tx(locale, "外观", "Appearance")}
          description={tx(
            locale,
            "选择浅色、深色或跟随系统。",
            "Choose light, dark, or your system setting.",
          )}
          divided
        >
          <SegmentedControl
            ariaLabel={tx(locale, "选择界面外观", "Select interface appearance")}
            options={themeOptions.map((option) => ({
              value: option.value,
              label: locale === "zh-CN" ? option.zh : option.en,
            }))}
            value={theme}
            onChange={(value) => setTheme(value as ThemeMode)}
          />
        </PreferenceRow>
      </section>

      <div className="mt-5 flex items-start gap-3 rounded-[10px] border bg-card px-5 py-4 text-[12px] leading-5 text-muted-foreground sm:px-6">
        <ShieldCheck aria-hidden="true" className="mt-0.5 h-[18px] w-[18px] shrink-0 text-emerald-600" />
        <div>
          <p className="font-semibold text-foreground">
            {tx(locale, "模型与 API Key", "Models and API keys")}
          </p>
          <p className="mt-0.5">
            {tx(
              locale,
              "在右上角用户名菜单中打开“模型与 BYOK”管理。",
              "Open Models & BYOK from the username menu in the top-right corner.",
            )}
          </p>
        </div>
      </div>
    </div>
  );
}

function AccountFact({
  label,
  value,
  divided = false,
}: {
  label: string;
  value: string;
  divided?: boolean;
}) {
  return (
    <div className={cn("min-w-0 px-5 py-4 sm:px-6", divided && "border-t sm:border-l sm:border-t-0")}>
      <dt className="text-[11px] font-medium text-muted-foreground">{label}</dt>
      <dd className="mt-1 truncate text-[15px] font-bold text-foreground" title={value}>
        {value}
      </dd>
    </div>
  );
}

function PreferenceRow({
  icon,
  title,
  description,
  children,
  divided = false,
}: {
  icon: ReactNode;
  title: string;
  description: string;
  children: ReactNode;
  divided?: boolean;
}) {
  return (
    <div
      className={cn(
        "flex flex-col gap-4 px-5 py-4 sm:flex-row sm:items-center sm:justify-between sm:px-6",
        divided && "border-t",
      )}
    >
      <div className="flex min-w-0 items-start gap-3">
        <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-[8px] bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-300">
          {icon}
        </span>
        <div>
          <h3 className="text-[14px] font-bold text-foreground">{title}</h3>
          <p className="mt-0.5 text-[11px] leading-4 text-muted-foreground">{description}</p>
        </div>
      </div>
      {children}
    </div>
  );
}

function SegmentedControl({
  ariaLabel,
  options,
  value,
  onChange,
}: {
  ariaLabel: string;
  options: Array<{ value: string; label: string }>;
  value: string;
  onChange: (value: string) => void;
}) {
  return (
    <div
      role="group"
      aria-label={ariaLabel}
      className="grid min-w-0 grid-flow-col auto-cols-fr gap-1 rounded-[8px] bg-slate-100 p-1 dark:bg-slate-800 sm:min-w-[280px]"
    >
      {options.map((option) => {
        const selected = option.value === value;
        return (
          <button
            key={option.value}
            type="button"
            aria-pressed={selected}
            onClick={() => onChange(option.value)}
            className={cn(
              "h-8 rounded-[6px] px-3 text-[12px] font-semibold text-muted-foreground outline-none transition-colors hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring",
              selected && "bg-card text-primary shadow-[0_1px_3px_rgba(15,23,42,0.08)]",
            )}
          >
            {option.label}
          </button>
        );
      })}
    </div>
  );
}

function userInitial(username?: string): string {
  return username?.trim().slice(0, 1).toUpperCase() || "U";
}

function roleLabel(locale: Locale, role: string): string {
  if (role === "admin") return tx(locale, "管理员", "Administrator");
  if (role === "student") return tx(locale, "学生", "Student");
  return tx(locale, "教师", "Teacher");
}

function tx(locale: Locale, zh: string, en: string): string {
  return locale === "zh-CN" ? zh : en;
}

function usagePercent(used: number, limit: number): number {
  if (!Number.isFinite(limit) || limit <= 0) return used > 0 ? 100 : 0;
  return Math.max(0, Math.min(100, (used / limit) * 100));
}

function formatPercent(used: number, limit: number): string {
  return `${Math.round(usagePercent(used, limit))}%`;
}

function formatBytes(value: number): string {
  if (!Number.isFinite(value) || value <= 0) return "0 B";
  if (value < 1024) return `${Math.round(value)} B`;
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`;
  if (value < 1024 * 1024 * 1024) return `${(value / 1024 / 1024).toFixed(1)} MB`;
  return `${(value / 1024 / 1024 / 1024).toFixed(2)} GB`;
}
