import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createMemoryRouter, RouterProvider } from "react-router-dom";
import { expect, it, vi } from "vitest";
import { changeSharedKeys, loadSharedKeys, type KeyPool } from "@/api/adminSharedKeys";
import { DraftLeaveProvider } from "@/hooks/useDraftLeave";
import { AdminSharedKeysPage } from "./AdminSharedKeysPage";

vi.mock("@/api/adminSharedKeys", () => ({
  loadSharedKeys: vi.fn(),
  changeSharedKeys: vi.fn(),
}));

it("saves Demo connections and keys and copies a selected formal source", async () => {
  const user = userEvent.setup();
  const endpoint = "https://gemini-relay.example";
  const initial: KeyPool = {
    version: 0, mode: "sequential", pool_enabled: true, quota_mode: "daily_estimated", keys: [],
    demo_model: "gemini-3.5-flash-lite", demo_managed: false, demo_environment_key_configured: true,
    copy_source_version: 6,
    copy_sources: [{ id: "sm_a", public_name: "Gemini Flash", model: "gemini-3.5-flash-lite",
      key_label: "Primary", connection_label: "Formal" }],
    connections: [],
    providers: [{
      provider_type: "gemini", display_name: "Google Gemini", base_url_editable: true,
      wire_protocol: "gemini_generate_content", default_base_url: "https://generativelanguage.googleapis.com",
    }],
  };
  const connection = {
    id: "relay", label: "Relay", endpoint_identity: endpoint, provider_type: "gemini", official: false,
    wire_protocol: "gemini_generate_content", manual_efforts: {},
  } as const;
  const connected: KeyPool = { ...initial, version: 1, connections: [connection] };
  const managed: KeyPool = {
    ...connected, version: 2, demo_managed: true,
    keys: [{ id: "key", connection_id: "relay", label: "Demo backup", enabled: true, source: "admin",
      upstream_exhausted: false, limit_cents: null, spent_usd: 0, held_usd: 0 }],
  };
  vi.mocked(loadSharedKeys).mockResolvedValueOnce(initial).mockResolvedValueOnce(connected)
    .mockResolvedValueOnce(managed).mockResolvedValue({ ...managed, version: 3, mode: "round_robin" });
  vi.mocked(changeSharedKeys).mockResolvedValue({ version: 1 });
  const router = createMemoryRouter([{
    path: "/", element: <DraftLeaveProvider><AdminSharedKeysPage demo /></DraftLeaveProvider>,
  }]);
  render(<QueryClientProvider client={new QueryClient()}><RouterProvider router={router} /></QueryClientProvider>);

  expect(await screen.findByText(/当前使用服务器配置的 gemini-3.5-flash-lite/)).toBeInTheDocument();
  expect(loadSharedKeys).toHaveBeenCalledWith(expect.any(AbortSignal), true);
  await user.click(screen.getByRole("button", { name: "添加连接" }));
  await user.type(screen.getByLabelText("连接名称"), "Relay");
  await user.type(screen.getByLabelText("API 地址"), endpoint);
  expect(screen.getByLabelText("接口协议")).toHaveValue("gemini_generate_content");
  await user.click(screen.getByRole("button", { name: "保存连接" }));
  expect(changeSharedKeys).toHaveBeenNthCalledWith(1, {
    action: "create_connection", label: "Relay", provider_type: "gemini", base_url: endpoint,
    wire_protocol: "gemini_generate_content",
  }, 0, true);

  await user.click(await screen.findByRole("button", { name: "添加 Key" }));
  await user.type(screen.getByLabelText("名称"), "Demo backup");
  await user.type(screen.getByLabelText("API Key"), "synthetic-secret");
  expect(screen.getByLabelText(/累计费用上限/)).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "保存" }));
  expect(changeSharedKeys).toHaveBeenNthCalledWith(2, {
    action: "add", connection_id: "relay", label: "Demo backup", secret: "synthetic-secret", limit_cents: null,
  }, 1, true);
  expect(await screen.findByRole("region", { name: "Demo backup" })).toBeInTheDocument();
  expect(screen.queryByText("synthetic-secret")).toBeNull();
  expect(screen.getByRole("button", { name: "添加模型" })).toBeInTheDocument();
  await user.selectOptions(screen.getByRole("combobox", { name: "默认调度方式" }), "round_robin");
  expect(changeSharedKeys).toHaveBeenNthCalledWith(3, { action: "mode", mode: "round_robin" }, 2, true);
  await user.click(screen.getByRole("button", { name: "复制正式共享模型" }));
  await user.selectOptions(screen.getByRole("combobox", { name: "正式共享模型" }), "sm_a");
  await user.click(screen.getByRole("button", { name: "确认复制" }));
  expect(changeSharedKeys).toHaveBeenNthCalledWith(4, { action: "copy_model", offer_id: "sm_a", source_version: 6 }, 3, true);
});
