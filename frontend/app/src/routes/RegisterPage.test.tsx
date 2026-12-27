import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { StrictMode } from "react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { APIError, getJSON } from "@/api/client";
import { I18nProvider } from "@/i18n/I18nProvider";
import * as draftProtection from "@/hooks/useDraftProtection";
import { createPendingRegistrationFlow, PENDING_REGISTRATION_STORAGE_KEY, savePendingRegistrationFlow } from "@/lib/registrationFlow";
import { RegisterPage } from "@/routes/RegisterPage";

vi.mock("@/api/client", async original => ({ ...await original<typeof import("@/api/client")>(), getJSON: vi.fn() }));
vi.mock("@/api/hooks", () => ({ useRequestRegistration: vi.fn() }));
vi.mock("@/api/auth", () => ({ checkRegistrationUsername: vi.fn() }));

const { useRequestRegistration } = await import("@/api/hooks");
const { checkRegistrationUsername } = await import("@/api/auth");
const mutateAsync = vi.fn();
const resetMutation = vi.fn();

function LocationProbe() {
  const location = useLocation();
  return <div data-testid="location">{`${location.pathname}${location.hash}`}</div>;
}

function renderPage() {
  return render(
    <StrictMode><I18nProvider>
      <MemoryRouter initialEntries={["/register"]}>
        <Routes>
          <Route path="/register" element={<RegisterPage />} />
          <Route path="/register/check-email" element={<LocationProbe />} />
          <Route path="/" element={<h1>首页</h1>} />
        </Routes>
      </MemoryRouter>
    </I18nProvider></StrictMode>,
  );
}

function fillRegistration() {
  fireEvent.change(screen.getByRole("textbox", { name: "邀请码" }), { target: { value: "test-invite" } });
  fireEvent.change(screen.getByRole("textbox", { name: "用户名" }), { target: { value: "teacher" } });
  fireEvent.change(screen.getByRole("textbox", { name: "学校邮箱" }), { target: { value: "Teacher@USTC.edu.cn" } });
  fireEvent.change(screen.getByLabelText("设置密码"), { target: { value: "safe-password" } });
  fireEvent.change(screen.getByLabelText("确认密码"), { target: { value: "safe-password" } });
}

describe("RegisterPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(getJSON).mockResolvedValue({ invite_required: true });
    vi.mocked(checkRegistrationUsername).mockResolvedValue(true);
    HTMLDialogElement.prototype.showModal = function () { this.setAttribute("open", ""); };
    HTMLDialogElement.prototype.close = function () {
      this.removeAttribute("open");
      queueMicrotask(() => this.dispatchEvent(new Event("close")));
    };
    window.sessionStorage.clear();
    window.localStorage.clear();
    (useRequestRegistration as unknown as ReturnType<typeof vi.fn>).mockReturnValue({
      mutateAsync,
      reset: resetMutation,
      isPending: false,
    });
  });

  afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); });

  it("keeps email verification and hides invitations in both roles under open registration", async () => {
    vi.mocked(getJSON).mockResolvedValue({ invite_required: false });
    renderPage();
    await waitFor(() => expect(screen.queryByLabelText("邀请码")).toBeNull());
    fireEvent.click(screen.getByText("学生"));
    expect(screen.queryByLabelText("邀请码")).toBeNull();
    expect(screen.getByText("发送验证链接")).toBeVisible();
  });

  it.each([
    ["zh-CN", "学校邮箱", "申请开通", /学校邮箱暂未开放？请用该邮箱\s*申请开通\s*。/],
    ["en-US", "School email", "Request access", /University email restricted\? Request access from that address\./],
  ])("shows a school email access link before submitting (%s)", (locale, field, link, text) => {
    window.localStorage.setItem("smartai_locale", locale);
    renderPage();
    expect(screen.getByRole("textbox", { name: field })).toHaveAccessibleDescription(text);
    expect(screen.getByRole("link", { name: link })).toHaveAttribute("href", "mailto:smartai.univ@gmail.com");
    expect(mutateAsync).not.toHaveBeenCalled();
  });

  it("submits only the frozen fields, clears secret mutation state, and navigates with safe metadata", async () => {
    mutateAsync.mockResolvedValue({
      status: "verification_required",
      request_id: "request-1",
      expires_in_seconds: 1800,
      resend_after_seconds: 60,
    });
    renderPage();
    fillRegistration();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "发送验证链接" })));

    expect(mutateAsync).toHaveBeenCalledWith({
      username: "teacher",
      email: "teacher@ustc.edu.cn",
      password: "safe-password",
      invite_code: "test-invite",
    });
    expect(resetMutation).toHaveBeenCalledTimes(1);
    expect(await screen.findByTestId("location")).toHaveTextContent("/register/check-email");
    const stored = window.sessionStorage.getItem(PENDING_REGISTRATION_STORAGE_KEY) ?? "";
    expect(stored).toContain("request-1");
    expect(stored).not.toContain("teacher@ustc.edu.cn");
    expect(stored).not.toContain("safe-password");
    expect(stored).not.toContain("test-invite");
    expect(window.localStorage.length).toBe(0);
  });

  it("prioritizes a stable domain error over its HTTP status and clears passwords", async () => {
    mutateAsync.mockRejectedValue(new APIError(
      503,
      "registration_email_domain_not_allowed",
      { detail: { code: "registration_email_domain_not_allowed" } },
    ));
    renderPage();
    fillRegistration();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "发送验证链接" })));
    expect(screen.getByRole("dialog")).toHaveTextContent("请用学校邮箱发信至 smartai.univ@gmail.com 申请开通。");
    expect(screen.getByRole("link", { name: "smartai.univ@gmail.com" })).toHaveAttribute("href", "mailto:smartai.univ@gmail.com");
    fireEvent.click(screen.getByRole("button", { name: "返回修改" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.getByLabelText("设置密码")).toHaveValue("");
    expect(screen.getByLabelText("确认密码")).toHaveValue("");
    expect(resetMutation).toHaveBeenCalledTimes(1);
  });

  it("requires an invitation before sending any registration request", () => {
    renderPage();
    fillRegistration();
    fireEvent.change(screen.getByRole("textbox", { name: "邀请码" }), { target: { value: "   " } });
    fireEvent.submit(screen.getByRole("button", { name: "发送验证链接" }).closest("form")!);
    expect(screen.getByRole("alert")).toHaveTextContent("请输入邀请码");
    expect(mutateAsync).not.toHaveBeenCalled();
  });

  it("explains a used code and allows replacing it", async () => {
    mutateAsync.mockRejectedValue(new APIError(400, "unavailable", { detail: { code: "registration_invite_invalid" } }));
    renderPage();
    fillRegistration();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "发送验证链接" })));
    expect(screen.getByRole("alert")).toHaveTextContent("邀请码无效或已使用");
    expect(screen.getByRole("textbox", { name: "邀请码" })).toBeEnabled();
    expect(screen.queryByTestId("location")).not.toBeInTheDocument();
  });

  it("shows the frozen requirements and blocks mismatched confirmation locally", async () => {
    renderPage();
    expect(screen.queryByText(/ustc\.edu\.cn|edu\.cn/)).not.toBeInTheDocument();
    expect(screen.getByText(/密码需 8–128 个字符/)).toBeInTheDocument();
    fireEvent.change(screen.getByRole("textbox", { name: "用户名" }), { target: { value: "teacher" } });
    fireEvent.change(screen.getByRole("textbox", { name: "学校邮箱" }), { target: { value: "teacher@ustc.edu.cn" } });
    fireEvent.change(screen.getByLabelText("设置密码"), { target: { value: "safe-password" } });
    fireEvent.change(screen.getByLabelText("确认密码"), { target: { value: "different-password" } });
    fireEvent.submit(screen.getByRole("button", { name: "发送验证链接" }).closest("form")!);

    expect(screen.getByRole("alert")).toHaveTextContent("两次输入的密码不一致");
    expect(mutateAsync).not.toHaveBeenCalled();
  });

  it.each([
    [0, "暂时无法连接注册服务"],
    [404, "注册服务暂不可用"],
    [503, "注册服务暂不可用"],
    [422, "请检查用户名、学校邮箱和密码"],
    [400, "验证邮件未发送"],
    [429, "注册邮件请求过于频繁"],
  ])("keeps the user on the form for a real service failure (%s)", async (status, expected) => {
    mutateAsync.mockRejectedValue(new APIError(status, "service failure"));
    renderPage();
    fillRegistration();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "发送验证链接" })));

    expect(screen.getByRole("alert")).toHaveTextContent(expected);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.queryByTestId("location")).not.toBeInTheDocument();
    expect(screen.getByLabelText("设置密码")).toHaveValue("");
  });

  it("enforces the authoritative registration Retry-After cooldown", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-08-30T00:00:00Z"));
    mutateAsync.mockRejectedValue(new APIError(
      429,
      "registration_rate_limited",
      { detail: { code: "registration_rate_limited" } },
      60,
    ));
    renderPage();
    fillRegistration();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "发送验证链接" })));

    const blocked = screen.getByRole("button", { name: "01:00 后可重试" });
    expect(blocked).toBeDisabled();
    fireEvent.click(blocked);
    expect(mutateAsync).toHaveBeenCalledTimes(1);
    await act(async () => vi.advanceTimersByTime(60_000));
    expect(screen.getByRole("button", { name: "发送验证链接" })).toBeEnabled();
  });

  it("guards a synchronous double submit", async () => {
    let resolveRequest!: (value: unknown) => void;
    mutateAsync.mockReturnValue(new Promise((resolve) => { resolveRequest = resolve; }));
    renderPage();
    fillRegistration();
    const submit = screen.getByRole("button", { name: "发送验证链接" });
    fireEvent.click(submit);
    fireEvent.click(submit);
    expect(mutateAsync).toHaveBeenCalledTimes(1);
    resolveRequest({ status: "verification_required", request_id: "request-1", expires_in_seconds: 1800, resend_after_seconds: 60 });
    await waitFor(() => expect(screen.getByTestId("location")).toHaveTextContent("/register/check-email"));
  });

  it("checks only on blur, ignores late results, and checks an edited name", async () => {
    let finishOld!: (available: boolean) => void;
    vi.mocked(checkRegistrationUsername).mockReturnValueOnce(new Promise((resolve) => { finishOld = resolve; })).mockResolvedValueOnce(true);
    renderPage();
    const input = screen.getByRole("textbox", { name: "用户名" });
    fireEvent.change(input, { target: { value: "old-name" } });
    expect(checkRegistrationUsername).not.toHaveBeenCalled();
    fireEvent.blur(input);
    expect(screen.getByText("正在检查用户名…")).toBeInTheDocument();
    fireEvent.blur(input);
    expect(checkRegistrationUsername).toHaveBeenCalledTimes(1);
    fireEvent.change(input, { target: { value: "new-name" } });
    fireEvent.blur(input);
    expect(await screen.findByText(/当前用户名可用/)).toBeInTheDocument();
    await act(async () => finishOld(false));
    expect(screen.queryByText("该用户名已被使用，请更换")).not.toBeInTheDocument();
  });

  it("shows occupied names while filling and recovers after an edit", async () => {
    vi.mocked(checkRegistrationUsername).mockResolvedValueOnce(false).mockResolvedValueOnce(true);
    renderPage();
    const input = screen.getByRole("textbox", { name: "用户名" });
    fireEvent.change(input, { target: { value: "teacher" } });
    fireEvent.blur(input);
    expect(await screen.findByText("该用户名已被使用，请更换")).toBeInTheDocument();
    expect(input).toHaveAttribute("aria-invalid", "true");
    fireEvent.change(input, { target: { value: "available" } });
    fireEvent.blur(input);
    expect(await screen.findByText(/当前用户名可用/)).toBeInTheDocument();
    expect(input).not.toHaveAttribute("aria-invalid");
  });

  it("does not let a successful advisory check hide a submit-time collision", async () => {
    mutateAsync.mockRejectedValue(new APIError(409, "taken", { detail: { code: "registration_username_taken" } }));
    renderPage();
    fillRegistration();
    fireEvent.blur(screen.getByRole("textbox", { name: "用户名" }));
    await screen.findByText(/当前用户名可用/);
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "发送验证链接" })));
    expect(screen.getByRole("alert")).toHaveTextContent("该用户名已被使用，请更换");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "发送验证链接" })).toBeEnabled();
  });

  it("allows authoritative submission after an advisory network failure", async () => {
    vi.mocked(checkRegistrationUsername).mockRejectedValueOnce(new APIError(0, "offline"));
    mutateAsync.mockResolvedValue({ status: "verification_required", request_id: "recovered", expires_in_seconds: 1800, resend_after_seconds: 60 });
    renderPage();
    fillRegistration();
    fireEvent.blur(screen.getByRole("textbox", { name: "用户名" }));
    await screen.findByText(/暂时无法检查用户名/);
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "发送验证链接" })));
    expect(await screen.findByTestId("location")).toHaveTextContent("/register/check-email");
  });

  it.each([true, false])("does not redirect after async draft cleanup when the operation is no longer current (left=%s)", async (leave) => {
    let finishCleanup!: () => void;
    const cleanup = new Promise<void>((resolve) => { finishCleanup = resolve; });
    const clear = vi.fn(() => cleanup);
    vi.spyOn(draftProtection, "useDraftProtection").mockReturnValue({ clear } as unknown as ReturnType<typeof draftProtection.useDraftProtection>);
    mutateAsync.mockResolvedValue({ status: "verification_required", request_id: "old-flow", expires_in_seconds: 1800, resend_after_seconds: 0 });
    renderPage();
    fillRegistration();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "发送验证链接" })));
    expect(clear).toHaveBeenCalledTimes(1);
    if (leave) fireEvent.click(screen.getByRole("link", { name: "SmarTAI 首页" }));
    savePendingRegistrationFlow(createPendingRegistrationFlow("new@ustc.edu.cn", { status: "verification_required", request_id: "new-flow", expires_in_seconds: 1800, resend_after_seconds: 0 }));
    const stored = window.sessionStorage.getItem(PENDING_REGISTRATION_STORAGE_KEY);
    await act(async () => finishCleanup());
    expect(screen.queryByTestId("location")).not.toBeInTheDocument();
    expect(screen.getByRole("heading", { name: leave ? "首页" : "创建教师账号" })).toBeInTheDocument();
    expect(window.sessionStorage.getItem(PENDING_REGISTRATION_STORAGE_KEY)).toBe(stored);
  });

  it("still reaches the recovery page when the browser cannot save pending metadata", async () => {
    const setItem = Storage.prototype.setItem;
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(function (this: Storage, key, value) {
      if (this === window.sessionStorage && key === PENDING_REGISTRATION_STORAGE_KEY) throw new Error("storage unavailable");
      setItem.call(this, key, value);
    });
    mutateAsync.mockResolvedValue({ status: "verification_required", request_id: "request-1", expires_in_seconds: 1800, resend_after_seconds: 60 });
    renderPage();
    fillRegistration();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "发送验证链接" })));
    expect(screen.getByTestId("location")).toHaveTextContent("/register/check-email");
    expect(window.sessionStorage.getItem(PENDING_REGISTRATION_STORAGE_KEY)).toBeNull();
  });
});
