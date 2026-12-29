import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";
import type { SourceStorageUsage } from "@/types/sourcePreview";
import { SettingsPage } from "./SettingsPage";

const mocks = vi.hoisted(() => ({
  getJSON: vi.fn(),
  getSourceStorageUsage: vi.fn(),
  useCurrentUser: vi.fn(),
}));

vi.mock("@/api/client", async actual => ({ ...await actual<typeof import("@/api/client")>(), getJSON: mocks.getJSON }));
vi.mock("@/components/ModelQuotaCard", () => ({ ModelQuotaCard: () => <div>共享模型周额度</div> }));

vi.mock("@/api/tasks", () => ({
  getSourceStorageUsage: mocks.getSourceStorageUsage,
}));

vi.mock("@/api/hooks", () => ({
  useCurrentUser: mocks.useCurrentUser,
}));

vi.mock("@/i18n/I18nProvider", () => ({
  useI18n: () => ({ locale: "zh-CN", setLocale: vi.fn() }),
}));

vi.mock("@/theme/ThemeProvider", () => ({
  useTheme: () => ({ theme: "light", setTheme: vi.fn() }),
}));

const retryingUsage: SourceStorageUsage = {
  used_bytes: 5 * 1024 * 1024,
  limit_bytes: 512 * 1024 * 1024,
  available_bytes: 507 * 1024 * 1024,
  available_source_bytes: 3 * 1024 * 1024,
  cleanup_pending_bytes: 2 * 1024 * 1024,
  retrying_cleanup_bytes: 1024 * 1024,
  reserved_bytes: 0,
  cleanup_pending_count: 2,
  retrying_cleanup_count: 1,
  scope: "task_originals",
  knowledge_storage_included: false,
};

function renderPage() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  return render(<SettingsPage />, { wrapper });
}

describe("SettingsPage task-original storage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.getSourceStorageUsage.mockResolvedValue(retryingUsage);
    mocks.useCurrentUser.mockReturnValue({
      data: { id: "teacher-1", username: "teacher", email: "teacher@example.test", role: "teacher" },
      isLoading: false,
    });
  });

  it("shows owner-scoped usage and automatic retry without a cleanup action", async () => {
    renderPage();

    expect(await screen.findByText("5.0 MB")).toBeInTheDocument();
    expect(screen.getByText("/ 512.0 MB")).toBeInTheDocument();
    expect(screen.getByText(/1 个原文件刚才未能彻底清理/)).toHaveTextContent("无需手动操作");
    expect(screen.getByText(/课程资料库单独计算/)).toBeInTheDocument();
    expect(screen.queryByText("实名认证")).toBeNull();
    expect(mocks.getJSON).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: /清理|重试/ })).not.toBeInTheDocument();
    expect(mocks.getSourceStorageUsage).toHaveBeenCalledTimes(1);
  });

  it("separates temporary ZIP deletion from the effective account limit and charged originals", async () => {
    mocks.getSourceStorageUsage.mockResolvedValue({
      ...retryingUsage,
      limit_bytes: 5 * 1024 ** 3,
      available_bytes: 5 * 1024 ** 3 - retryingUsage.used_bytes,
      temporary_zip_cleanup_bytes: 7 * 1024 ** 2,
    });
    renderPage();

    expect(await screen.findByText("5.0 MB")).toBeInTheDocument();
    expect(screen.getByText(/临时 ZIP 还有 7.0 MB 待清理/)).toHaveTextContent("未重复计入原件空间");
    expect(screen.getByText(/1 个原文件刚才未能彻底清理/)).toHaveTextContent("1.0 MB");
    expect(screen.getByText("/ 5.00 GB")).toBeInTheDocument();
  });

  it("shows the same account sections with the student's own quota, originals and saved identity", async () => {
    mocks.getJSON.mockResolvedValue({ real_name: "同学甲", student_number: "00123" });
    mocks.useCurrentUser.mockReturnValue({
      data: { id: "student-1", username: "student", email: "student@example.test", role: "student" },
      isLoading: false,
    });

    renderPage();

    expect(await screen.findByText("同学甲 · 00123")).toBeVisible();
    expect(screen.getByRole("button", { name: "查看实名信息" })).toBeVisible();
    expect(screen.getByRole("button", { name: "管理原件" })).toBeVisible();
    expect(screen.getByText("共享模型周额度")).toBeVisible();
    expect(screen.getByText("界面偏好")).toBeVisible();
    expect(mocks.getSourceStorageUsage).toHaveBeenCalledOnce();
    expect(mocks.getJSON).toHaveBeenCalledWith("/auth/student-identity");
  });
});
