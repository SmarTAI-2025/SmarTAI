import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { I18nProvider } from "@/i18n/I18nProvider";
import { ExpertsPage } from "./ExpertsPage";
import { APIError } from "@/api/client";
import { toast } from "sonner";

const addExpert = vi.fn();
const updateExpert = vi.fn();
const verifyImage = vi.fn();
const verifyExpert = vi.fn();
const saveBaiduOCRCredentials = vi.fn();
const verifyBaiduOCRCredentials = vi.fn();
const deleteBaiduOCRCredentials = vi.fn();
const refreshConnection = vi.fn();

const hookState = vi.hoisted(() => ({
  textPending: false,
  imagePending: false,
  imageProbe: null as null | { provider: string; result: Record<string, unknown> },
  catalog: [] as Array<Record<string, unknown>>,
  experts: [] as Array<Record<string, unknown>>,
  connections: [] as Array<Record<string, unknown>>,
  baiduOCR: {
    credential_id: null as string | null,
    provider_type: "baidu_unlimited_ocr" as const,
    credentials_configured: false,
    verification_status: "not_configured",
    last_checked_at: null as string | null,
    verification_error_code: null as string | null,
  },
}));

vi.mock("@/api/hooks", () => ({
  useVerifyExpertImage: () => ({ reset: vi.fn(), isPending: hookState.imagePending, mutateAsync: verifyImage, variables: hookState.imageProbe?.provider, data: hookState.imageProbe?.result }),
  useExperts: () => ({ data: hookState.experts, isLoading: false, isError: false, isFetching: false, refetch: vi.fn() }),
  useProviderCatalog: () => ({ data: hookState.catalog, isLoading: false, isError: false, refetch: vi.fn() }),
  useUpdateExpert: () => ({ isPending: false, mutateAsync: updateExpert }),
  useSelectExpert: () => ({ isPending: false, mutateAsync: vi.fn() }),
  useSetDefaultExpert: () => ({ isPending: false, mutateAsync: vi.fn() }),
  useVerifyExpert: () => ({ isPending: hookState.textPending, mutateAsync: verifyExpert }),
  useRemoveExpert: () => ({ isPending: false, mutateAsync: vi.fn() }),
  useBaiduOCRConfiguration: () => ({
    data: hookState.baiduOCR,
    error: null,
    isLoading: false,
    isError: false,
  }),
  useSaveBaiduOCRCredentials: () => ({
    isPending: false,
    mutateAsync: saveBaiduOCRCredentials,
  }),
  useVerifyBaiduOCRCredentials: () => ({
    isPending: false,
    mutateAsync: verifyBaiduOCRCredentials,
  }),
  useDeleteBaiduOCRCredentials: () => ({
    isPending: false,
    mutateAsync: deleteBaiduOCRCredentials,
  }),
}));

vi.mock("@/api/hooks/byok", () => ({
  useByokConnections: () => ({ data: hookState.connections }),
  useRefreshByokConnection: () => ({ isPending: false, mutateAsync: refreshConnection }),
  useBindByokModel: () => ({ isPending: false }),
  useSaveByokConnection: () => ({ isPending: false, mutateAsync: addExpert }),
}));

function renderPage() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  queryClient.setQueryData(["model-quota"], {
    shared_pool_enabled: true, shared_quota_mode: "weekly_usd",
    shared_weekly: { available: true, limit_usd: 2, spent_usd: 0.5, reserved_usd: 0, remaining_usd: 1.5,
      resets_at: "2026-11-23T00:00:00+08:00", unknown_requests: 0 },
    history: { requests: 0, request_limit: 10 },
  });
  return render(
    <QueryClientProvider client={queryClient}>
    <I18nProvider>
      <MemoryRouter initialEntries={["/settings/byok"]}>
        <ExpertsPage />
      </MemoryRouter>
    </I18nProvider>
    </QueryClientProvider>,
  );
}

function providerCatalog(editable = true) {
  return [
    catalogItem("gemini", "Google Gemini", "https://generativelanguage.googleapis.com", "gemini_generate_content", editable),
    catalogItem("openai", "OpenAI", "https://api.openai.com/v1", "openai_chat_completions", editable),
    catalogItem("zhipu", "Zhipu AI", "https://open.bigmodel.cn/api/paas/v4", "openai_chat_completions", editable),
    catalogItem("anthropic", "Anthropic", "https://api.anthropic.com", "anthropic_messages", editable),
    {
      ...catalogItem("xai", "xAI Grok", "https://api.x.ai/v1", "openai_chat_completions", editable),
      console_url: "https://console.x.ai/team/default/api-keys",
      usage_url: "https://console.x.ai/team/default/usage",
      docs_url: "https://docs.grok.com/developers/quickstart",
    },
    catalogItem("deepseek", "DeepSeek", "https://api.deepseek.com/v1", "openai_chat_completions", editable),
    catalogItem("moonshot", "Moonshot (Kimi)", "https://api.moonshot.cn/v1", "openai_chat_completions", editable),
    catalogItem("qwen", "Qwen (通义千问)", "https://dashscope.aliyuncs.com/compatible-mode/v1", "openai_chat_completions", editable),
    catalogItem("tencent", "Tencent (TokenHub)", "https://tokenhub.tencentmaas.com/v1", "openai_chat_completions", editable),
    catalogItem("doubao", "Doubao (火山方舟)", "https://ark.cn-beijing.volces.com/api/v3", "openai_chat_completions", editable),
    catalogItem("minimax", "MiniMax", "https://api.minimax.cn/v1", "openai_chat_completions", editable),
  ];
}

function catalogItem(
  providerType: string,
  displayName: string,
  defaultBaseUrl: string,
  wireProtocol: string,
  editable: boolean,
) {
  return {
    provider_type: providerType,
    display_name: displayName,
    docs_url: "https://docs.example.com",
    console_url: "https://console.example.com",
    usage_url: "https://usage.example.com",
    default_base_url: defaultBaseUrl,
    wire_protocol: wireProtocol,
    custom_base_url_supported: true,
    custom_base_url_enabled: editable,
    base_url_editable: editable,
  };
}

describe("ExpertsPage editable vendor Base URL", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.localStorage.clear();
    hookState.textPending = false;
    hookState.imagePending = false;
    hookState.catalog = providerCatalog(true);
    hookState.experts = [];
    hookState.connections = [];
    hookState.baiduOCR = {
      credential_id: null,
      provider_type: "baidu_unlimited_ocr",
      credentials_configured: false,
      verification_status: "not_configured",
      last_checked_at: null,
      verification_error_code: null,
    };
    addExpert.mockResolvedValue({ id: "connection-a", catalog_status: "ready" });
    updateExpert.mockResolvedValue({ status: "success", provider_id: "pc-test" });
    hookState.imageProbe = null;
    verifyImage.mockResolvedValue({ image_capability_status: "passed" });
    saveBaiduOCRCredentials.mockResolvedValue({ status: "success" });
    verifyBaiduOCRCredentials.mockResolvedValue({ status: "credentials_verified" });
    deleteBaiduOCRCredentials.mockResolvedValue({ status: "success" });
  });

  it("shows official endpoints and the requested provider order without a model field", async () => {
    hookState.catalog.find((item) => item.provider_type === "openai")!.default_model = "gpt-6-luna";
    const user = userEvent.setup(); renderPage();
    await user.click(screen.getByRole("button", { name: "添加 API 密钥" }));
    const dialog = screen.getByRole("dialog");
    const provider = within(dialog).getByRole("combobox", { name: "服务商" });
    expect(within(provider).getAllByRole("option").map((item) => (item as HTMLOptionElement).value))
      .toEqual(["gemini", "openai", "anthropic", "xai", "deepseek", "zhipu", "moonshot", "qwen", "tencent", "doubao", "minimax"]);
    await user.selectOptions(provider, "openai");
    expect(within(dialog).queryByLabelText("模型名称")).not.toBeInTheDocument();
    expect(within(dialog).getByDisplayValue("https://api.openai.com/v1")).toBeInTheDocument();
    expect(addExpert).not.toHaveBeenCalled();
  });

  it.each(["zh-CN", "en-US"])("shows the event message only when no free shared model is available in %s", locale => {
    window.localStorage.setItem("smartai_locale", locale);
    const zh = locale === "zh-CN";
    hookState.experts = [];
    renderPage();
    const shared = screen.getByRole("region", { name: zh ? "免费共享模型" : "Free shared models" });
    expect(within(shared).getByRole("status").textContent).toBe(zh
      ? "暂时没有可用的免费共享模型，敬请期待后续活动。"
      : "No free shared models are available right now. Stay tuned for upcoming events.");
    const keys = screen.getByRole("region", { name: zh ? "我的 API 密钥" : "My API keys" });
    expect(shared.compareDocumentPosition(keys) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(within(keys).getByText(zh ? "百度 Unlimited-OCR" : "Baidu Unlimited-OCR")).toBeVisible();
  });

  it("orders official links consistently and includes the Baidu OCR console and API documentation", () => {
    renderPage();
    const section = screen.getByRole("heading", { name: "服务商官方入口" }).closest("section")!;
    const labels = [...section.querySelectorAll("span.font-semibold")].map((item) => item.textContent);
    expect(labels).toEqual(["Google Gemini", "OpenAI", "Anthropic", "xAI Grok", "DeepSeek", "Zhipu AI", "Moonshot (Kimi)", "Qwen (通义千问)", "Tencent (TokenHub)", "Doubao (火山方舟)", "MiniMax", "百度 Unlimited-OCR"]);
    const grok = within(within(section).getByText("xAI Grok").parentElement!);
    expect(grok.getByRole("link", { name: "密钥" })).toHaveAttribute("href", "https://console.x.ai/team/default/api-keys");
    expect(grok.getByRole("link", { name: "用量" })).toHaveAttribute("href", "https://console.x.ai/team/default/usage");
    expect(grok.getByRole("link", { name: "文档" })).toHaveAttribute("href", "https://docs.grok.com/developers/quickstart");
    expect(within(section).getByRole("link", { name: "控制台" })).toHaveAttribute("href", "https://console.bce.baidu.com/ai-engine/ocr/overview/index");
    expect([...section.querySelectorAll("a")].some((link) => link.href === "https://ai.baidu.com/ai-doc/OCR/fmr1p39gb")).toBe(true);
  });

  it.each([
    ["tencent", "hy3", "https://tokenhub.tencentmaas.com/v1"],
    ["doubao", "doubao-seed-2-1-lite-260915", "https://ark.cn-beijing.volces.com/api/v3"],
    ["minimax", "MiniMax-M3", "https://api.minimax.cn/v1"],
    ["xai", "grok-4.7", "https://api.x.ai/v1"],
  ])("saves %s with its official endpoint without testing automatically", async (providerType, _model, baseUrl) => {
    const user = userEvent.setup(); renderPage();
    await user.click(screen.getByRole("button", { name: "添加 API 密钥" }));
    const dialog = screen.getByRole("dialog");
    await user.selectOptions(within(dialog).getByLabelText("服务商"), providerType);
    expect(within(dialog).queryByLabelText("模型名称")).not.toBeInTheDocument();
    expect(within(dialog).getByDisplayValue(baseUrl)).toBeInTheDocument();
    await user.type(within(dialog).getByLabelText(/API key/i), "synthetic-key");
    await user.click(within(dialog).getByRole("button", { name: "保存配置" }));
    await waitFor(() => expect(addExpert).toHaveBeenCalledWith(expect.objectContaining({
      request: expect.objectContaining({ provider_type: providerType, base_url: baseUrl, api_key: "synthetic-key" }),
    })));
    expect(verifyExpert).not.toHaveBeenCalled();
    expect(verifyImage).not.toHaveBeenCalled();
  });

  it.each([0, 1])("only sends an image probe after confirmation from row %i", async (row) => {
    hookState.experts = [{ provider_id: "pc-image", provider_type: "qwen", model: "arbitrary-model", enabled: true, rpm: 0, max_concurrent: 1 }];
    const user = userEvent.setup(); renderPage();
    expect(screen.getAllByText("图像测试").length).toBeGreaterThan(0);
    expect(document.querySelector('[data-image-provider="pc-image"]')).toHaveTextContent("未验证");
    expect(verifyImage).not.toHaveBeenCalled();
    expect(screen.getAllByRole("button", { name: "验证（可选）" }).length).toBeGreaterThan(0);
    await user.click(screen.getAllByRole("button", { name: "验证视觉能力" })[row]!);
    const dialog = screen.getByRole("dialog", { name: "验证模型视觉能力" });
    expect(dialog).toHaveTextContent("会消耗模型额度并可能产生费用");
    expect(verifyImage).not.toHaveBeenCalled();
    await user.click(within(dialog).getByRole("button", { name: "取消" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(verifyImage).not.toHaveBeenCalled();
    await user.click(screen.getAllByRole("button", { name: "验证视觉能力" })[row]!);
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "发起图像测试" }));
    expect(verifyImage).toHaveBeenCalledTimes(1);
    expect(verifyImage).toHaveBeenCalledWith("pc-image");
  });

  it.each([
    ["passed", "已通过"], ["unsupported", "明确不支持"], ["inconclusive", "本次未能确认"],
  ])("displays the evidence state %s with its time and reason", (status, label) => {
    const model = { provider_type: "moonshot", enabled: true, rpm: 0, max_concurrent: 1,
      image_capability_status: "passed", image_checked_at: "2026-10-02T13:50:00Z" };
    hookState.experts = [
      { ...model, provider_id: "pc-other", model: "other" },
      { ...model, provider_id: "pc-image", model: "arbitrary", image_checked_at: status === "passed" ? "2026-10-03T13:50:00Z" : model.image_checked_at },
    ];
    if (status !== "passed") {
      hookState.imageProbe = { provider: "pc-image", result: { image_capability_status: status, image_checked_at: "2026-10-03T13:50:00Z", image_reason: "image_probe_answer_incorrect" } };
    }
    renderPage();
    expect(document.querySelector('[data-image-provider="pc-other"]')).toHaveTextContent("已通过");
    expect(document.querySelector('[data-image-provider="pc-other"]')).toHaveTextContent("10/02");
    expect(document.querySelector('[data-image-provider="pc-image"]')).toHaveTextContent(label);
    expect(document.querySelector('[data-image-provider="pc-image"]')).toHaveTextContent("10/03");
    if (status !== "passed") {
      expect(document.querySelector('[data-image-provider="pc-image"]')).toHaveTextContent("上次通过 10/02");
    }
    expect(verifyImage).not.toHaveBeenCalled();
  });

  it("keeps shared configuration read-only while allowing opt-in text and image verification", async () => {
    window.localStorage.setItem("smartai_locale", "en-US");
    hookState.experts = [{ provider_id: "qwen:shared", provider_type: "qwen", model: "shared", enabled: true, editable: false, is_shared: true, rpm: 0, max_concurrent: 1 }];
    const user = userEvent.setup(); renderPage();
    expect(screen.queryByRole("button", { name: "Edit" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Delete" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Disable" })).not.toBeInTheDocument();
    await user.click(screen.getAllByRole("button", { name: "Verify (optional)" })[0]!);
    const textDialog = screen.getByRole("dialog", { name: "Verify model text connectivity" });
    expect(verifyExpert).not.toHaveBeenCalled();
    await user.click(within(textDialog).getByRole("button", { name: "Run connectivity check" }));
    expect(verifyExpert).toHaveBeenCalledWith("qwen:shared");
    expect(verifyImage).not.toHaveBeenCalled();
    await user.click(screen.getAllByRole("button", { name: "Verify vision capability" })[0]!);
    const dialog = screen.getByRole("dialog", { name: "Verify model vision capability" });
    expect(dialog).toHaveTextContent("uses model quota and may incur charges");
    expect(verifyImage).not.toHaveBeenCalled();
    await user.click(within(dialog).getByRole("button", { name: "Run image test" }));
    expect(verifyImage).toHaveBeenCalledWith("qwen:shared");
  });

  it.each(["zh-CN", "en-US"])("shows real text states like BYOK and management in the last column in %s", (locale) => {
    window.localStorage.setItem("smartai_locale", locale);
    const zh = locale === "zh-CN";
    const states = ["platform_managed", "verified", "failed"];
    hookState.experts = states.flatMap((status, index) => [true, false].map(shared => ({
      provider_id: `${shared ? "shared" : "own"}-${index}`, provider_type: "openai", model: `model-${index}`,
      enabled: true, editable: !shared, is_shared: shared, rpm: 0, max_concurrent: 1,
      verification_status: shared ? status : status === "platform_managed" ? "unverified" : status,
      last_checked_at: index ? "2026-11-16T08:39:00Z" : null,
      verification_error_code: status === "failed" ? "expert_verification_auth_failed" : null,
    })));
    renderPage();
    const rows = screen.getAllByRole("row").filter(row => within(row).queryAllByRole("cell").length > 0);
    for (let index = 0; index < states.length; index++) {
      const shared = rows.find(row => within(row).queryByText(zh ? "平台" : "Platform") && row.textContent?.includes(`model-${index}`))!;
      const personal = rows.find(row => within(row).queryByRole("button", { name: zh ? "编辑" : "Edit" }) && row.textContent?.includes(`model-${index}`))!;
      const textCell = within(shared).getAllByRole("cell")[2]!;
      expect(textCell.textContent).toBe(within(personal).getAllByRole("cell")[2]!.textContent);
      expect(textCell).not.toHaveTextContent(zh ? "平台托管" : "Platform managed");
      const actions = within(shared).getAllByRole("cell").at(-1)!;
      expect(within(actions).getByText(zh ? "平台托管" : "Platform managed")).toHaveClass("text-blue-700");
      expect(within(actions).getByText(zh ? "不可编辑修改" : "Cannot be edited")).toHaveClass("text-muted-foreground");
    }
  });

  it.each(["zh-CN", "en-US"])("explains exhausted shared allowance during text verification in %s", async (locale) => {
    window.localStorage.setItem("smartai_locale", locale);
    const failureToast = vi.spyOn(toast, "error");
    verifyExpert.mockRejectedValueOnce(new APIError(429, "safe", { error: { code: "shared_pool_weekly_limit_reached", message: "safe" } }));
    hookState.experts = [{ provider_id: "openai:gpt-6-luna", provider_type: "openai", model: "gpt-6-luna", enabled: true, editable: false, is_shared: true, rpm: 0, max_concurrent: 1 }];
    const user = userEvent.setup(); renderPage();
    await user.click(screen.getAllByRole("button", { name: locale === "zh-CN" ? "验证（可选）" : "Verify (optional)" })[0]!);
    const dialog = screen.getByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: locale === "zh-CN" ? "发起连通性验证" : "Run connectivity check" }));
    await waitFor(() => expect(failureToast).toHaveBeenCalledWith(expect.any(String), {
      description: expect.stringMatching(locale === "zh-CN" ? /共享额度重置.*BYOK/ : /resets.*BYOK/),
    }));
    failureToast.mockRestore();
  });

  it.each([
    ["empty_response", "未返回文本", "No text returned"],
    ["response_truncated", "测试响应未完成", "Response truncated"],
    ["response_refused", "测试请求被拒绝", "Test refused"],
  ])("explains failed text output %s without claiming verification passed", (reason, chinese, english) => {
    for (const locale of ["zh-CN", "en-US"]) {
      window.localStorage.setItem("smartai_locale", locale);
      hookState.experts = [{ provider_id: "openai:gpt-6-luna", provider_type: "openai", model: "gpt-6-luna",
        enabled: true, editable: false, is_shared: true, rpm: 0, max_concurrent: 1,
        verification_status: "failed", verification_error_code: `expert_verification_${reason}` }];
      const view = renderPage();
      expect(screen.getAllByText(locale === "zh-CN" ? chinese! : english!).length).toBeGreaterThan(0);
      expect(screen.queryByText(locale === "zh-CN" ? "验证通过" : "Verified")).not.toBeInTheDocument();
      view.unmount();
    }
  });

  it("orders shared models, keys and saved presets by visible name without moving test results", async () => {
    const key = { provider_type: "openai", models: [], catalog_status: "ready" };
    hookState.connections = [{ ...key, id: "first", display_name: "Key 10" }, { ...key, id: "next", display_name: "key 2" }];
    const base = { enabled: true, rpm: 0, max_concurrent: 1 };
    hookState.experts = [
      ...["Model 10", "model 2"].map(model => ({ ...base, model, provider_id: model, provider_type: "platform", is_shared: true })),
      ...["配置 10", "配置 2"].map((name, i) => ({ ...base, provider_id: name, provider_type: "openai",
        model: i ? "alpha-z" : "alpha-a", byok_connection_id: "next", resolved_display_name: name,
        image_capability_status: i ? "passed" : "unverified" })),
    ];
    renderPage();
    const keys = screen.getByRole("region", { name: "我的 API 密钥" });
    const cards = within(keys).getAllByRole("button", { expanded: false });
    expect(cards[0]).toHaveTextContent("key 2");
    await userEvent.click(cards[0]!);
    const rows = document.querySelectorAll("tbody tr");
    expect(Array.from(rows, row => row.querySelector("[data-image-provider]")?.getAttribute("data-image-provider")))
      .toEqual(["model 2", "Model 10", "配置 2", "配置 10"]);
    expect(rows[2]).toHaveTextContent("已通过");
    expect(rows[3]).not.toHaveTextContent("已通过");
    expect(hookState.connections[0]!.id).toBe("first");
  });

  it("shows published models beside editable personal BYOK and their shared weekly allowance", async () => {
    window.localStorage.setItem("smartai_locale", "en-US");
    hookState.experts = [
      ...["Classroom A", "Classroom B", "Classroom C"].map((model, index) => ({
        provider_id: "sm_" + String(index).padStart(24, "0"), provider_type: "platform", model,
        enabled: true, editable: false, is_shared: true, rpm: 0, max_concurrent: 1,
      })),
      { provider_id: "pc-own", provider_type: "openai", model: "gpt-6.1-sol",
        display_name: "My Sol", enabled: true, editable: true, is_shared: false, rpm: 0, max_concurrent: 1 },
    ];
    const user = userEvent.setup(); renderPage();
    const rows = screen.getAllByRole("row").filter(row => within(row).queryAllByRole("cell").length > 0);
    expect(rows).toHaveLength(4);
    expect(rows.filter(row => within(row).queryByRole("button", { name: "Edit" }))).toHaveLength(1);
    expect(screen.getByRole("region", { name: "Weekly shared allowance" })).toHaveTextContent("$0.50 / $2.00");
    expect(screen.getByRole("region", { name: "Weekly shared allowance" })).toHaveTextContent("$1.50");
    await user.click(screen.getByRole("button", { name: "Add API key" }));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("uses the official DeepSeek URL by default and saves USTC without extra gates", async () => {
    const user = userEvent.setup();
    renderPage();
    expect(screen.getByText("Google Gemini")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "添加 API 密钥" }));
    expect(screen.getByLabelText("服务商")).toHaveDisplayValue("DeepSeek");
    const baseUrl = screen.getByLabelText(/API Base URL/);
    expect(baseUrl).toHaveValue("https://api.deepseek.com/v1");
    expect(screen.queryByRole("option", { name: /自定义 OpenAI-compatible/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();

    expect(screen.queryByLabelText("模型名称")).not.toBeInTheDocument();
    await user.type(screen.getByLabelText(/^API key/), "sk-secret-value");
    await user.clear(baseUrl);
    await user.type(baseUrl, "https://api.llm.ustc.edu.cn/v1");
    await user.click(screen.getByRole("button", { name: "保存配置" }));

    await waitFor(() => expect(addExpert).toHaveBeenCalledTimes(1));
    expect(addExpert).toHaveBeenCalledWith(expect.objectContaining({
      request: expect.objectContaining({
        provider_type: "deepseek",
        base_url: "https://api.llm.ustc.edu.cn/v1",
        wire_protocol: null,
      }),
    }));
    expect(addExpert.mock.calls[0]?.[0].request).not.toHaveProperty("model");
    expect(screen.queryByDisplayValue("sk-secret-value")).not.toBeInTheDocument();
    expect(window.localStorage.getItem("sk-secret-value")).toBeNull();
  });

  it("keeps model limits out of the API key form and request", async () => {
    const user = userEvent.setup(); renderPage();
    await user.click(screen.getByRole("button", { name: "添加 API 密钥" }));
    expect(screen.queryByLabelText(/^RPM/)).not.toBeInTheDocument();
    expect(screen.queryByRole("spinbutton", { name: /并发/ })).not.toBeInTheDocument();
    await user.type(screen.getByLabelText(/^API key/), "synthetic-test-key");
    await user.click(screen.getByRole("button", { name: "保存配置" }));
    await waitFor(() => expect(addExpert).toHaveBeenCalledTimes(1));
    expect(addExpert.mock.calls[0]?.[0].request).not.toHaveProperty("rpm");
    expect(addExpert.mock.calls[0]?.[0].request).not.toHaveProperty("concurrency_limit");
  });

  it("updates an existing configuration without resubmitting its legacy concurrency", async () => {
    hookState.experts = [{
      provider_id: "pc-test", provider_type: "deepseek", model: "test-model",
      enabled: true, max_concurrent: 5, rpm: 0,
    }];
    const user = userEvent.setup();
    renderPage();

    expect(screen.getAllByText("并发自动").length).toBeGreaterThan(0);
    await user.click(screen.getAllByRole("button", { name: "编辑" })[0]!);
    expect(screen.getByLabelText(/^RPM/)).toHaveValue(null);
    await user.type(screen.getByLabelText(/^RPM/), "10");
    await user.click(screen.getByRole("button", { name: "保存配置" }));

    await waitFor(() => expect(updateExpert).toHaveBeenCalledTimes(1));
    const saved = updateExpert.mock.calls[0]?.[0];
    expect(saved).toMatchObject({ providerId: "pc-test", request: { rpm: 10, api_key: null } });
    expect(saved.request).not.toHaveProperty("max_concurrent");
  });

  it("uses catalog defaults and keeps Base URL editable for native-protocol providers", async () => {
    const user = userEvent.setup();
    renderPage();

    await user.click(screen.getByRole("button", { name: "添加 API 密钥" }));
    await user.selectOptions(screen.getByLabelText("服务商"), "anthropic");
    expect(screen.getByLabelText(/API Base URL/)).toHaveValue("https://api.anthropic.com");
    expect(screen.getByLabelText(/API Base URL/)).toBeEnabled();

    await user.selectOptions(screen.getByLabelText("服务商"), "gemini");
    expect(screen.getByLabelText(/API Base URL/)).toHaveValue(
      "https://generativelanguage.googleapis.com",
    );
    expect(screen.getByLabelText(/API Base URL/)).toBeEnabled();
  });

  it("sends an advanced protocol override only for a cross-protocol relay", async () => {
    const user = userEvent.setup();
    renderPage();

    await user.click(screen.getByRole("button", { name: "添加 API 密钥" }));
    await user.selectOptions(screen.getByLabelText("服务商"), "anthropic");
    expect(screen.queryByLabelText("模型名称")).not.toBeInTheDocument();
    await user.type(screen.getByLabelText(/^API key/), "sk-relay-secret");
    await user.clear(screen.getByLabelText(/API Base URL/));
    await user.type(screen.getByLabelText(/API Base URL/), "https://relay.example.com/v1");
    await user.click(screen.getByText("接入协议"));
    await user.selectOptions(screen.getByLabelText(/API 协议/), "openai_chat_completions");
    await user.click(screen.getByRole("button", { name: "保存配置" }));

    await waitFor(() => expect(addExpert).toHaveBeenCalledTimes(1));
    expect(addExpert).toHaveBeenCalledWith(expect.objectContaining({
      request: expect.objectContaining({
        provider_type: "anthropic",
        base_url: "https://relay.example.com/v1",
        wire_protocol: "openai_chat_completions",
      }),
    }));
  });

  it("renders backend-resolved unique names for otherwise identical configurations", () => {
    hookState.experts = [
      {
        provider_id: "one",
        provider_type: "deepseek",
        model: "school-model",
        enabled: true,
        display_name: "DeepSeek · school-model · api.deepseek.com/v1 · OpenAI Chat Completions",
        resolved_display_name: "DeepSeek · school-model · api.deepseek.com/v1 · OpenAI Chat Completions",
        endpoint_descriptor: "api.deepseek.com/v1 · OpenAI Chat Completions",
        max_concurrent: 5,
        rpm: 0,
      },
      {
        provider_id: "two",
        provider_type: "deepseek",
        model: "school-model",
        enabled: true,
        display_name: "DeepSeek · school-model · api.llm.ustc.edu.cn/v1 · OpenAI Chat Completions",
        resolved_display_name: "DeepSeek · school-model · api.llm.ustc.edu.cn/v1 · OpenAI Chat Completions",
        endpoint_descriptor: "api.llm.ustc.edu.cn/v1 · OpenAI Chat Completions",
        max_concurrent: 5,
        rpm: 0,
      },
    ];

    renderPage();

    expect(screen.getAllByText(/api\.deepseek\.com\/v1/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/api\.llm\.ustc\.edu\.cn\/v1/).length).toBeGreaterThan(0);
  });

  it("keeps the official URL read-only when the production gate is off", async () => {
    hookState.catalog = providerCatalog(false);
    const user = userEvent.setup();
    renderPage();

    await user.click(screen.getByRole("button", { name: "添加 API 密钥" }));

    expect(screen.getByLabelText(/API Base URL/)).toBeDisabled();
    expect(screen.getByLabelText(/API Base URL/)).toHaveValue("https://api.deepseek.com/v1");
  });

  it("saves Baidu OCR API Key / Secret Key without echoing or persisting either secret", async () => {
    const user = userEvent.setup();
    renderPage();

    await user.click(within(screen.getByRole("region", { name: "我的 API 密钥" })).getByText("百度 Unlimited-OCR"));
    await user.type(screen.getByLabelText("API Key"), "fake-baidu-ak");
    await user.type(screen.getByLabelText("Secret Key"), "fake-baidu-sk");
    await user.click(screen.getByRole("button", { name: "保存凭据" }));

    await waitFor(() => expect(saveBaiduOCRCredentials).toHaveBeenCalledWith({
      api_key: "fake-baidu-ak",
      secret_key: "fake-baidu-sk",
    }));
    expect(screen.getByLabelText("API Key")).toHaveValue("");
    expect(screen.getByLabelText("Secret Key")).toHaveValue("");
    expect(screen.queryByDisplayValue("fake-baidu-ak")).not.toBeInTheDocument();
    expect(screen.queryByDisplayValue("fake-baidu-sk")).not.toBeInTheDocument();
    expect(window.localStorage.getItem("fake-baidu-ak")).toBeNull();
    expect(window.localStorage.getItem("fake-baidu-sk")).toBeNull();
  });

  it("keeps a safe verification failure reason visible after the toast is gone", () => {
    hookState.experts = [{
      provider_id: "gemini-test", provider_type: "gemini", model: "test-model",
      enabled: true, verification_status: "failed", max_concurrent: 1, rpm: 15,
      verification_error_code: "expert_verification_region_unsupported",
    }];
    renderPage();
    expect(screen.getAllByText(/服务商不支持当前网络出口所在地区/).length).toBeGreaterThan(0);
    expect(screen.queryByText("expert_verification_region_unsupported")).not.toBeInTheDocument();
  });

  it("does not display an unknown persisted upstream error as raw text", () => {
    hookState.experts = [{
      provider_id: "gemini-test", provider_type: "gemini", model: "test-model",
      enabled: true, verification_status: "failed", max_concurrent: 1, rpm: 15,
      verification_error_code: "private-upstream-body",
    }];
    renderPage();
    expect(screen.queryByText("private-upstream-body")).not.toBeInTheDocument();
    expect(screen.getAllByText("验证未能完成，请检查配置或稍后重试。").length).toBeGreaterThan(0);
  });

  it.each([
    ["provider_api_key_invalid", "zh-CN", /API key 含有无法用于请求的字符/, "密钥格式无效"],
    ["expert_verification_encoding_error", "zh-CN", /验证请求包含无法编码的字符/, "请求字符编码异常"],
    ["provider_model_access_denied", "zh-CN", /服务商或中转站以团队模型权限为由拒绝了本次请求。若该模型在其他调用中可用/, "本次模型访问被拒"],
    ["provider_api_key_invalid", "en-US", /API key contains characters that cannot be sent/, "Key format error"],
    ["expert_verification_encoding_error", "en-US", /verification request contains characters that cannot be encoded/, "Encoding error"],
    ["provider_model_access_denied", "en-US", /provider or relay rejected this request due to team\/model access. If the model works in other calls/, "Model denied"],
    ["provider_endpoint_tls_failed", "zh-CN", /HTTPS 安全连接失败/, "安全连接失败"],
    ["provider_endpoint_tls_failed", "en-US", /HTTPS secure connection failed/, "TLS failed"],
    ["provider_credentials_unavailable", "zh-CN", /无法读取这条连接的密钥/, "无法读取密钥"],
    ["provider_credentials_unavailable", "en-US", /saved key for this connection could not be read/, "Key unavailable"],
  ])("keeps %s compact in %s text and image results with accessible details", async (code, locale, message, summary) => {
    window.localStorage.setItem("smartai_locale", locale);
    hookState.experts = [{
      provider_id: "deepseek-test", provider_type: "deepseek", model: "test-model",
      enabled: true, verification_status: "failed", max_concurrent: 1, rpm: 0,
      verification_error_code: code,
    }];
    hookState.imageProbe = { provider: "deepseek-test", result: { image_capability_status: "inconclusive", image_reason: code } };
    const user = userEvent.setup();
    renderPage();
    const summaries = screen.getAllByText(summary);
    expect(summaries).toHaveLength(4); // Text/image in both desktop and mobile rows.
    expect(String(summary).replace(/[^\x00-\x7F]/g, "xx").length).toBeLessThanOrEqual("provider_endpoint_tls_failed".length);
    for (const element of summaries) {
      expect(element).toHaveAttribute("title", expect.stringMatching(message));
      const details = element.closest("details")!;
      expect(details).not.toHaveAttribute("open");
      expect(within(details).getByText(message)).not.toBeVisible();
      await user.click(element);
      expect(details).toHaveAttribute("open");
      expect(within(details).getByText(message)).toBeVisible();
    }
    expect(verifyImage).not.toHaveBeenCalled();
    expect(screen.queryByText(code)).not.toBeInTheDocument();
    expect(screen.queryByText(/证书校验失败|certificate validation failed/)).not.toBeInTheDocument();
  });

  it.each([
    ["expert_verification_timeout", "zh-CN", "图像测试超时，图片能力待确认。请稍后重试。"],
    ["expert_verification_timeout", "en-US", "Image test timed out; support is unconfirmed. Retry later."],
    ["private-unknown-error", "zh-CN", "图像测试未完成，图片能力待确认。请稍后重试。"],
    ["private-unknown-error", "en-US", "Image test incomplete; support is unconfirmed. Retry later."],
  ])("explains inconclusive image reason %s in %s without exposing codes", (reason, locale, message) => {
    window.localStorage.setItem("smartai_locale", locale);
    hookState.experts = [{
      provider_id: "image-test", provider_type: "deepseek", model: "test-model",
      enabled: true, max_concurrent: 1, rpm: 0,
    }];
    hookState.imageProbe = { provider: "image-test", result: { image_capability_status: "inconclusive", image_reason: reason } };
    renderPage();
    expect(screen.getAllByText(message).length).toBeGreaterThan(0);
    expect(screen.queryByText(reason)).not.toBeInTheDocument();
    expect(screen.queryByText(/明确不支持|Explicitly unsupported/)).not.toBeInTheDocument();
  });

  it.each(["zh-CN", "en-US"])("explains the Base URL prefix and excluded operation path in %s", async (locale) => {
    window.localStorage.setItem("smartai_locale", locale);
    const user = userEvent.setup();
    renderPage();
    await user.click(screen.getByRole("button", { name: locale === "zh-CN" ? "添加 API 密钥" : "Add API key" }));
    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getByText(/\/v1.*\/chat\/completions/)).toBeInTheDocument();
  });

  it.each([
    ["provider_api_key_invalid", /API key 含有无法用于请求的字符/],
    ["provider_unknown_failure", /请求未能完成，请检查配置或稍后重试/],
  ])("shows a safe %s error when saving an existing configuration fails", async (code, message) => {
    hookState.experts = [{
      provider_id: "existing-deepseek", provider_type: "deepseek", model: "test-model",
      enabled: true, max_concurrent: 1, rpm: 0,
    }];
    updateExpert.mockRejectedValue(new APIError(422, "private-upstream-body", {
      detail: { code },
    }));
    const user = userEvent.setup();
    renderPage();
    await user.click(screen.getAllByRole("button", { name: "编辑" })[0]!);
    await user.type(screen.getByLabelText(/^替换 API key/), "fixture-key");
    await user.click(screen.getByRole("button", { name: "保存配置" }));
    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(screen.getByLabelText(/^替换 API key/)).toHaveValue("");
    expect(screen.queryByText("private-upstream-body")).not.toBeInTheDocument();
  });

  it("identifies the connection whose catalog refresh failed", async () => {
    hookState.connections = ["First key", "Second key"].map(name => ({
      id: name, display_name: name, provider_type: "openai", models: [], catalog_status: "ready",
    }));
    refreshConnection.mockRejectedValueOnce(new Error("private failure"));
    const user = userEvent.setup();
    renderPage();
    const card = within(screen.getByRole("button", { name: /First key/ }).closest("article")!);
    await user.click(card.getByRole("button", { name: /First key/ }));
    await user.click(card.getByRole("button", { name: "添加模型配置" }));
    await user.click(card.getByRole("button", { name: "刷新" }));
    expect(refreshConnection).toHaveBeenCalledWith("First key");
    expect(await card.findByRole("alert")).toHaveTextContent("操作失败，请检查连接后重试。");
    expect(screen.getAllByRole("alert")).toHaveLength(1);
    refreshConnection.mockRejectedValueOnce(new APIError(422, "private failure", { detail: { code: "provider_credentials_unavailable" } }));
    await user.click(card.getByRole("button", { name: "刷新" }));
    expect(await card.findByRole("alert")).toHaveTextContent("请重新保存密钥");
    await user.click(card.getByRole("button", { name: "刷新" }));
    expect(card.queryByRole("alert")).toBeNull();
  });

  it("does not carry a delete confirmation over to replacement OCR credentials", async () => {
    Object.assign(hookState.baiduOCR, { credential_id: "ocr", credentials_configured: true });
    const user = userEvent.setup();
    renderPage();
    await user.click(screen.getByText("百度 Unlimited-OCR", { selector: "summary span" }));
    await user.click(screen.getByRole("button", { name: "删除凭据" }));
    await user.type(screen.getByLabelText("替换 API Key"), "new-ak");
    await user.type(screen.getByLabelText("替换 Secret Key"), "new-sk");
    await user.click(screen.getByRole("button", { name: "替换凭据" }));
    expect(saveBaiduOCRCredentials).toHaveBeenCalledOnce();
    await user.click(screen.getByRole("button", { name: /删除/ }));
    expect(deleteBaiduOCRCredentials).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "再次点击确认删除" })).toBeVisible();
  });

  it("shows only Baidu OCR metadata and supports verify and confirmed delete", async () => {
    hookState.baiduOCR = {
      credential_id: "ocr-record-1",
      provider_type: "baidu_unlimited_ocr",
      credentials_configured: true,
      verification_status: "credentials_verified",
      last_checked_at: "2026-08-24T12:00:00Z",
      verification_error_code: null,
    };
    const user = userEvent.setup();
    renderPage();

    await user.click(within(screen.getByRole("region", { name: "我的 API 密钥" })).getByText("百度 Unlimited-OCR"));
    expect(screen.queryByText("ocr-record-1")).not.toBeInTheDocument();
    expect(screen.getByText("已保存")).toBeInTheDocument();
    expect(screen.getByText("API Key / Secret Key 已验证")).toBeInTheDocument();
    expect(screen.getByLabelText("替换 API Key")).toHaveValue("");
    expect(screen.getByLabelText("替换 Secret Key")).toHaveValue("");

    await user.click(screen.getByRole("button", { name: "验证 API Key / Secret Key" }));
    await waitFor(() => expect(verifyBaiduOCRCredentials).toHaveBeenCalledWith("ocr-record-1"));

    await user.click(screen.getByRole("button", { name: "删除凭据" }));
    await user.click(screen.getByRole("button", { name: "再次点击确认删除" }));
    await waitFor(() => expect(deleteBaiduOCRCredentials).toHaveBeenCalledWith("ocr-record-1"));
  });
  it.each(["textPending", "imagePending"] as const)("keeps configuration actions available while %s serializes probes", async (pending) => {
    hookState[pending] = true;
    hookState.experts = [{ provider_id: "pc-busy", provider_type: "gemini", model: "saved-model", enabled: true, rpm: 0, max_concurrent: 1 }];
    const user = userEvent.setup(); renderPage();
    for (const name of ["验证（可选）", "验证视觉能力"]) {
      for (const button of screen.getAllByRole("button", { name })) expect(button).toBeDisabled();
    }
    for (const name of ["编辑", "设为默认", "停用", "删除"]) {
      for (const button of screen.getAllByRole("button", { name })) expect(button).toBeEnabled();
    }
    await user.click(screen.getAllByRole("button", { name: "编辑" })[0]!);
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(screen.getByLabelText("模型名称")).toHaveValue("saved-model");
    expect(verifyImage).not.toHaveBeenCalled();
  });
});
