import { expect, test } from "@playwright/test";

const backend = process.env.SMARTAI_E2E_BACKEND_URL ?? "http://127.0.0.1:8000";

for (const locale of ["zh-CN", "en-US"]) for (const width of [1440, 390]) {
  test(`${locale}, ${width}px: published models stay read-only, probes refresh the shared allowance, BYOK remains editable`, async ({ page }, testInfo) => {
    const zh = locale === "zh-CN";
    const errors: string[] = [];
    const models = ["Classroom A", "Classroom B", "Classroom C"].map((model, index) => ({
      provider_id: "sg_" + String(index + 1).padStart(24, "0"),
      shared_model_group_id: "sg_" + String(index + 1).padStart(24, "0"), provider_type: "platform", model, display_name: model,
      enabled: true, is_shared: true, scope: "shared", editable: false, rpm: 0, max_concurrent: 1,
      base_url: null, endpoint_descriptor: null,
      configured_display_name: null,
      verification_status: "platform_managed", image_capability_status: "unverified",
      last_checked_at: null as string | null,
      image_checked_at: null as string | null, image_reason: null as string | null,
    }));
    const all = [...models, { ...models[0]!, provider_id: "pc-own", display_name: "My personal model",
      configured_display_name: "My personal model", provider_type: "openai", shared_model_group_id: undefined,
      base_url: "https://api.openai.com/v1", endpoint_descriptor: "api.openai.com/v1",
      is_shared: false, scope: "owner", editable: true, is_default: true, verification_status: "unverified" }];
    let probes = 0;
    let finishSecond!: () => void;
    const secondProbe = new Promise<void>(resolve => { finishSecond = resolve; });
    let published = true;
    await page.setViewportSize({ width, height: 1000 });
    page.on("pageerror", error => errors.push(error.message));
    page.on("console", message => { if (message.type() === "error") errors.push(message.text()); });
    await page.addInitScript((locale) => {
      localStorage.setItem("smartai_locale", locale);
      localStorage.setItem("smartai_token", "synthetic-teacher-token");
    }, locale);
    await page.route(`${backend}/**`, async route => {
      const req = route.request(), path = decodeURIComponent(new URL(req.url()).pathname);
      const json = (value: unknown) => route.fulfill({ json: value });
      if (req.method() === "OPTIONS") return route.fulfill({ status: 204, headers: {
        "Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "*", "Access-Control-Allow-Methods": "*" } });
      if (path === "/auth/me") return json({ id: "shared-test", username: "Synthetic teacher", role: "teacher", is_active: true, auth_scope: "user" });
      if (path === "/auth/activity") return json({ token: "synthetic-teacher-token" });
      if (path === "/experts/available" || path === "/experts/stage-options") return json(published ? all : all.filter(model => !model.is_shared));
      if (path === "/experts/catalog" || path === "/experts/connections") return json([]);
      if (path === "/experts/quota") return json({
        shared_quota_mode: "weekly_usd",
        shared_weekly: {available: true, limit_usd: 5, spent_usd: probes * 0.01, reserved_usd: 0, remaining_usd: 5 - probes * 0.01, unknown_requests: 0, resets_at: "2026-11-23T00:00:00+08:00"},
        shared_pool_enabled: true, resets_at: "2026-11-17T00:00:00Z",
        history: { requests: 0, request_limit: 10 },
      });
      if (/^\/experts\/sg_[0-9a-f]{24}\/verify(-image)?$/.test(path)) {
        probes++;

        const model = all.find(item => path.includes(item.provider_id))!;
        if (path.endsWith("verify-image")) {
          if (model === models[1]) await secondProbe;
          const result = { provider_id: model.provider_id, image_capability_status: "passed",
            image_checked_at: "2026-11-16T12:00:00Z", image_reason: "image_probe_answer_correct" };
          Object.assign(model, result);
          return json(result);
        }
        model.verification_status = "verified";
        model.last_checked_at = "2026-11-16T12:00:00Z";
        return json({ status: "success", provider_id: model.provider_id, verification_status: "verified" });
      }
      if (path.includes("baidu")) return json({ credential_id: null, credentials_configured: false, verification_status: "not_configured" });
      if (path === "/tasks/") return json({});
      if (path === "/tags/") return json([]);
      throw new Error(`Unexpected request ${req.method()} ${path}`);
    });
    await page.goto("/settings/byok");
    await expect(page).toHaveURL(/\/settings\/byok/);
    await expect(page).toHaveTitle(/SmarTAI/i);
    await expect(page.getByRole("heading", { name: zh ? "模型与 BYOK" : "Models & BYOK" })).toBeVisible();
    const shared = page.getByRole("region", { name: zh ? "免费共享模型" : "Free shared models" });
    const keys = page.getByRole("region", { name: zh ? "我的 API 密钥" : "My API keys" });
    await expect(shared).toBeVisible();
    await expect(keys.locator("summary").filter({ hasText: "Unlimited-OCR" })).toBeVisible();
    await expect(keys.getByText("Classroom B", { exact: true })).toHaveCount(0);
    await expect(page.getByRole("heading", { name: zh ? "模型配置" : "Model configurations", exact: true })).toHaveCount(0);
    const quota = page.getByRole("region", { name: zh ? "共享模型周额度" : "Weekly shared allowance" });
    await expect(quota).toContainText("$0.00 / $5.00");
    const row = (name: string) => width >= 640
      ? page.getByRole("row").filter({ has: page.getByText(name, { exact: true }) })
      : page.locator("article").filter({ has: page.getByText(name, { exact: true }) });
    for (const model of models) {
      const item = row(model.model);
      await expect(item.getByText(zh ? "平台托管" : "Platform managed", { exact: true })).toBeVisible();
      if (width >= 640) {
        const center = await item.evaluate(row => {
          const cell = row.querySelector("td:last-child")!.getBoundingClientRect();
          const badge = row.querySelector("td:last-child span")!.getBoundingClientRect();
          return Math.abs((cell.left + cell.right - badge.left - badge.right) / 2);
        });
        expect(center).toBeLessThan(1);
      }
      await expect(item.getByText(zh ? "不可编辑修改" : "Cannot be edited", { exact: true })).toBeVisible();
      const textState = item.getByRole("button", { name: zh ? "验证（可选）" : "Verify (optional)" }).locator("..");
      await expect(textState).toContainText(zh ? "未验证" : "Unchecked");
      await expect(item.getByRole("button", { name: zh ? "编辑" : "Edit", exact: true })).toHaveCount(0);
      await expect(item.getByRole("button", { name: zh ? "删除" : "Delete", exact: true })).toHaveCount(0);
      await expect(item.getByRole("button", { name: zh ? "停用" : "Disable", exact: true })).toHaveCount(0);
    }
    const target = row(models[2]!.model);
    await target.getByRole("button", { name: zh ? "验证（可选）" : "Verify (optional)" }).click();
    expect(probes).toBe(0);
    await page.getByRole("dialog").getByRole("button", { name: zh ? "发起连通性验证" : "Run connectivity check" }).click();
    await expect(quota).toContainText("$0.01 / $5.00");
    await expect(target.getByText(zh ? "验证通过" : "Verified", { exact: true })).toBeVisible();
    await page.reload();
    await expect(target.getByText(zh ? "验证通过" : "Verified", { exact: true })).toBeVisible();
    await expect(quota).not.toContainText("half");
    await target.getByRole("button", { name: zh ? "验证视觉能力" : "Verify vision capability" }).click();
    expect(probes).toBe(1);
    await page.getByRole("dialog").getByRole("button", { name: zh ? "发起图像测试" : "Run image test" }).click();
    await expect(target).toContainText(zh ? "已通过" : "Passed");
    await expect(quota).toContainText("$0.02 / $5.00");
    await expect(quota).toContainText(zh ? "每周一 UTC+8 00:00" : "Monday at 00:00 UTC+8");
    const second = row(models[1]!.model);
    const passed = zh ? "已通过" : "Passed";
    await second.getByRole("button", { name: zh ? "验证视觉能力" : "Verify vision capability" }).click();
    await page.getByRole("dialog").getByRole("button", { name: zh ? "发起图像测试" : "Run image test" }).click();
    try {
      await expect.poll(() => probes).toBe(3);
      await expect(target.getByText(passed, { exact: true })).toBeVisible();
    } finally {
      finishSecond();
    }
    await expect(second.getByText(passed, { exact: true })).toBeVisible();
    await expect(target.getByText(passed, { exact: true })).toBeVisible();
    await page.reload();
    await expect(target.getByText(passed, { exact: true })).toBeVisible();
    await expect(second.getByText(passed, { exact: true })).toBeVisible();
    await expect(target.getByText(zh ? "验证通过" : "Verified", { exact: true })).toBeVisible();
    await expect(row(models[0]!.model)).toContainText(zh ? "未验证" : "Unverified");
    expect(probes).toBe(3);
    await row("My personal model").getByRole("button", { name: zh ? "编辑" : "Edit", exact: true }).click();
    await expect(page.getByRole("dialog")).toBeVisible();
    await page.getByRole("dialog").getByRole("button", { name: zh ? "取消" : "Cancel", exact: true }).click();
    await page.getByRole("button", { name: zh ? "添加 API 密钥" : "Add API key", exact: true }).click();
    await expect(page.getByRole("dialog")).toBeVisible();
    await page.getByRole("dialog").getByRole("button", { name: zh ? "取消" : "Cancel", exact: true }).click();
    await target.scrollIntoViewIfNeeded();
    await page.screenshot({ path: testInfo.outputPath("shared-models.png") });
    await quota.screenshot({ path: testInfo.outputPath("shared-allowance.png") });
    await page.goto("/settings/byok?imageRecovery=1&returnTo=%2Ftasks%2Fsynthetic%2Fupload%2Fproblems&providerId=" + models[0]!.provider_id);
    const stageSelect = page.locator("#recovery-model");
    await expect(stageSelect).toHaveValue(models[0]!.provider_id);
    for (const model of models) {
      await expect(stageSelect.locator(`option[value="${model.provider_id}"]`)).toHaveText(`${zh ? "平台共享" : "Platform shared"} · ${model.model}`);
    }
    await expect(stageSelect.locator('option[value="pc-own"]')).toHaveText("My personal model");
    await stageSelect.selectOption(models[1]!.provider_id);
    await expect(stageSelect).toHaveValue(models[1]!.provider_id);
    await stageSelect.scrollIntoViewIfNeeded();
    await page.screenshot({ path: testInfo.outputPath("short-stage-options.png") });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    await expect(page.locator("vite-error-overlay")).toHaveCount(0);
    published = false;
    await shared.getByRole("button", { name: zh ? "刷新" : "Refresh", exact: true }).click();
    await expect(shared.getByRole("status")).toHaveText(zh
      ? "暂时没有可用的免费共享模型，敬请期待后续活动。"
      : "No free shared models are available right now. Stay tuned for upcoming events.");
    await expect(keys.getByText("My personal model", { exact: true }).filter({ visible: true })).toBeVisible();
    published = true;
    await shared.getByRole("button", { name: zh ? "刷新" : "Refresh", exact: true }).click();
    await expect(target.getByText(passed, { exact: true })).toBeVisible();
    await expect(second.getByText(passed, { exact: true })).toBeVisible();
    expect(probes).toBe(3);
    expect(errors).toEqual([]);
  });
}
