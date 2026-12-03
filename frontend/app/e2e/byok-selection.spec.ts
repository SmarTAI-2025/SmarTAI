import { expect, test } from "@playwright/test";
import type { ByokConnection } from "../src/types";

const backend = process.env.SMARTAI_E2E_BACKEND_URL ?? "http://127.0.0.1:8000";
const longModel = "openai/reasoning-model-with-an-intentionally-long-provider-identifier";
const relay: ByokConnection = {
  id: "relay", provider_type: "openai", display_name: "School relay",
  base_url: "https://openrouter.ai/api/v1", endpoint_identity: "https://openrouter.ai/api/v1",
  wire_protocol: "openai_chat_completions", rpm: 12, catalog_status: "ready",
  models: [{ id: longModel, reasoning_efforts: ["low", "high"] }, { id: "anthropic/relay-unknown", reasoning_efforts: [] }],
};
const manual: ByokConnection = { ...relay, id: "manual", display_name: "Manual relay", base_url: "https://relay.example.com/v1",
  endpoint_identity: "https://relay.example.com/v1", catalog_status: "unavailable", models: [] };

for (const width of [1280, 390]) {
  test(`BYOK saves the connection, selects model and effort, and supports manual fallback at ${width}px`, async ({ page }, testInfo) => {
    await page.setViewportSize({ width, height: 900 });
    await page.addInitScript(() => {
      localStorage.setItem("smartai_token", "synthetic-byok-token");
      localStorage.setItem("smartai_locale", "en-US");
    });

    const pageErrors: string[] = [];
    page.on("pageerror", error => pageErrors.push(error.message));
    const official: ByokConnection = {
      ...manual, id: "official", provider_type: "minimax", display_name: "MiniMax",
      base_url: null, endpoint_identity: "https://api.minimax.cn/v1", catalog_status: "partial",
      models: [{ id: "MiniMax-M3", reasoning_efforts: ["none"] }],
      unavailable_model_ids: ["fixture-no-text-output"],
      manual_model_efforts: { "MiniMax-M3.1-Flash": ["low", "medium", "high", "xhigh", "max"] },
    };
    const connections: ByokConnection[] = [manual, official];
    const choices: unknown[] = [];
    const saved: unknown[] = [];
    let defaultModel = "";
    const experts: Record<string, unknown>[] = [];
    let gradingSelection: unknown;
    const suggestedGrading = () => ({
      schema_version: 1, selected_provider_ids: [defaultModel], primary_provider_id: defaultModel,
      aggregation_method: "single", multi_sample_n: 1, knowledge_scope: "none",
      feedback_tone: "neutral", feedback_length: "medium", feedback_language: "en",
      suggest_corrections: true, low_confidence_threshold: .6,
    });
    let finishGradingBind: (() => void) | undefined;
    let finishRemovedBind: (() => void) | undefined;
    await page.route(`${backend}/**`, async route => {
      const request = route.request(), path = new URL(request.url()).pathname;
      if (request.method() === "OPTIONS") return route.fulfill({ status: 204, headers: {
        "Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "*", "Access-Control-Allow-Methods": "*",
      } });
      const json = (value: unknown) => route.fulfill({ json: value });
      if (path === "/auth/me") return json({ id: "teacher", username: "Teacher", role: "teacher", is_active: true });
      if (path === "/auth/activity") return json({ token: "synthetic-byok-token" });
      if (path === "/experts/quota") return json({
        shared_pool_enabled: false, resets_at: "2026-12-01T00:00:00Z",
        shared: { requests: 0, request_limit: 0, estimated_input_tokens: 0, estimated_token_limit: 0 },
        shared_sol: { requests: 0, request_limit: 0, estimated_input_tokens: 0, estimated_token_limit: 0 },
        history: { requests: 0, request_limit: 0 },
      });
      if (path === "/experts/catalog") return json([{
        provider_type: "openai", display_name: "OpenAI", default_base_url: "https://api.openai.com/v1",
        wire_protocol: "openai_chat_completions", custom_base_url_supported: true, custom_base_url_enabled: true,
      }, {
        provider_type: "deepseek", display_name: "DeepSeek", default_base_url: "https://api.deepseek.com/v1",
        wire_protocol: "openai_chat_completions", custom_base_url_supported: true, custom_base_url_enabled: true,
      }]);
      if (path === "/experts/connections") {
        if (request.method() === "POST") {
          saved.push(request.postDataJSON());
          connections.push(relay);
          return json(relay);
        }
        return json(connections);
      }
      if (path.endsWith("/model")) {
        const choice = request.postDataJSON();
        const id = `bound-${choices.length}`;
        choices.push(choice);
        if (!choice.save_preset && choice.reasoning_effort === "low") await new Promise<void>(resolve => { finishGradingBind = resolve; });
        if (choice.model === "anthropic/relay-unknown") await new Promise<void>(resolve => { finishRemovedBind = resolve; });
        const connection = connections.find(row => path.includes(`/${row.id}/`))!;
        experts.push({
          provider_id: id, provider_type: connection.provider_type, model: choice.model, byok_connection_id: connection.id,
          reasoning_effort: choice.reasoning_effort, byok_saved_preset: Boolean(choice.save_preset),
          configured_display_name: choice.name, display_name: choice.name || choice.model, max_concurrent: 1, rpm: choice.rpm || 0, enabled: true, scope: "owner",
        });
        return json({ provider_id: id });
      }
      if (path === "/experts/default") {
        defaultModel = request.postDataJSON().provider_id;
        return json({ provider_id: defaultModel });
      }
      if (path === "/tasks/byok-fixture/grading-setup") {
        if (request.method() === "PUT") gradingSelection = request.postDataJSON().grading_setup;
        return json({
          task_id: "byok-fixture", task_status: "submissions_ready", workflow_revision: gradingSelection ? 2 : 1,
          configured: Boolean(gradingSelection), grading_setup: gradingSelection ?? null, suggested_setup: suggestedGrading(),
          available_experts: experts,
          knowledge: { scope_options: ["none", "all_task_docs"], task_doc_count: 0, task_docs: [] },
          readiness: { ready: true, blocking_issues: [], warnings: [] },
        });
      }
      if (path === "/tasks/byok-fixture") return json({
        task_id: "byok-fixture", name: "Synthetic grading task", status: "submissions_ready",
        workflow_revision: 1, problem_data: {}, student_data: {}, kb_docs: {},
      });
      if (path.endsWith("/kb")) return json({ docs: [] });
      if (path === "/course-materials/") return json({ items: [] });
      if (path === "/experts/available" || path === "/experts/stage-options") {
        return json(experts.map(expert => ({ ...expert, is_default: expert.provider_id === defaultModel })));
      }
      return json([]);
    });

    await page.goto("/settings/byok");
    await expect(page.getByRole("heading", { name: "My API keys" })).toBeVisible();
    await page.getByRole("button", { name: "Add API key" }).click();
    const dialog = page.getByRole("dialog");
    await dialog.getByRole("combobox", { name: "Provider", exact: true }).selectOption("openai");
    await dialog.getByLabel(/API key/).fill("synthetic-key");
    await dialog.getByLabel(/API Base URL/).fill(relay.base_url!);
    await expect(dialog.getByLabel("Model name")).toHaveCount(0);
    await dialog.getByRole("button", { name: "Save configuration" }).click();
    const relayCard = page.locator("article").filter({ has: page.getByRole("button", { name: /School relay/ }) });
    await expect(relayCard).toBeVisible();
    expect(saved).toEqual([expect.objectContaining({ api_key:"synthetic-key", base_url:relay.base_url })]);
    expect(saved[0]).not.toHaveProperty("rpm");
    await relayCard.getByRole("button",{name:"Add model preset"}).click();
    const form=relayCard.locator("form");
    const model=form.getByRole("combobox",{name:"Model ID"});
    const effort=form.getByRole("combobox",{name:"Reasoning effort"});
    await model.selectOption(longModel);
    await expect(effort.locator("option")).toHaveText(["Provider default","Low","High"]);
    await effort.selectOption("high");
    await form.getByLabel("Preset name").fill("School algebra");
    const rpm = form.getByLabel("RPM", { exact: true });
    const concurrency = form.getByLabel("Maximum concurrency", { exact: true });
    const addPreset = form.getByRole("button", { name: "Add preset" });
    await expect(addPreset).toBeEnabled();
    for (const [field, max] of [[rpm, 10000], [concurrency, 50]] as const) {
      await expect(field).toHaveAccessibleDescription(`Whole numbers from 1 to ${max}`);
      for (const invalid of ["0", "-1", "1.5", "1e1", String(max + 1)]) {
        await field.fill(invalid);
        await expect(field).toHaveAttribute("aria-invalid", "true");
        await expect(addPreset).toBeDisabled();
      }
      await expect(field).toHaveAccessibleDescription(`Enter a whole number from 1 to ${max}`);
      await field.press("Enter");
      for (const valid of ["1", String(max), ""]) {
        await field.fill(valid);
        await expect(addPreset).toBeEnabled();
      }
      await field.press("-");
      await expect(addPreset).toBeDisabled();
      await field.press("Backspace");
      await expect(addPreset).toBeEnabled();
    }
    expect(choices).toHaveLength(0);
    await rpm.fill("18");
    await concurrency.fill("3");
    await addPreset.click();
    await expect.poll(()=>choices[0]).toMatchObject({model:longModel,reasoning_effort:"high",save_preset:true,name:"School algebra",rpm:18,concurrency_limit:3});
    expect(defaultModel).toBe("");
    await relayCard.getByRole("button",{name:"Set default"}).filter({visible:true}).click();
    await expect.poll(()=>defaultModel).toBe("bound-0");
    await expect(relayCard.getByText("School algebra").filter({visible:true})).toBeVisible();
    await page.screenshot({path:testInfo.outputPath("key-model-presets.png")});
    await relayCard.getByRole("button", { name: "Edit", exact: true }).filter({ visible: true }).click();
    await rpm.fill("1.5");
    await expect(form.getByRole("button", { name: "Save preset" })).toBeDisabled();
    await form.getByRole("button", { name: "Cancel" }).click();
    const officialCard=page.locator("article").filter({has:page.getByRole("button",{name:/MiniMax.*presets/})});
    await officialCard.getByRole("button",{name:/MiniMax.*presets/}).click();
    await officialCard.getByRole("button",{name:"Add model preset"}).click();
    await officialCard.getByRole("combobox",{name:"Model ID"}).selectOption("MiniMax-M3");
    await expect(officialCard.getByRole("combobox",{name:"Reasoning effort"}).locator("option")).toHaveText(["Provider default","Off"]);
    await officialCard.getByRole("button",{name:"Enter ID"}).click();
    await officialCard.getByRole("textbox",{name:"Model ID"}).fill("fixture-no-text-output");
    await expect(officialCard.getByRole("alert")).toBeVisible();
    await officialCard.getByRole("textbox",{name:"Model ID"}).fill("MiniMax-M3.1-Flash");
    await expect(officialCard.getByRole("combobox",{name:"Reasoning effort"}).locator("option")).toHaveText(["Provider default","Low","Medium","High","Extra high","Maximum"]);
    await officialCard.getByRole("combobox",{name:"Reasoning effort"}).selectOption("max");
    await officialCard.getByRole("button",{name:"Add preset"}).click();
    await expect.poll(()=>choices[1]).toMatchObject({model:"MiniMax-M3.1-Flash",reasoning_effort:"max",rpm:0,concurrency_limit:0});
    await page.goto("/tasks/byok-fixture/grading-setup");
    const picker=page.locator("#grading-byok").locator("xpath=ancestor::fieldset[1]");
    await expect(picker.getByRole("combobox",{name:"Preset name"})).toHaveValue("bound-0");
    await expect(picker.getByRole("combobox",{name:"Model ID"})).toHaveValue(longModel);
    await expect(picker.getByRole("combobox",{name:"Reasoning effort"})).toHaveValue("high");
    await picker.getByRole("combobox",{name:"Reasoning effort"}).selectOption("low");
    await expect.poll(()=>choices[2]).toMatchObject({model:longModel,reasoning_effort:"low"});
    await expect(page.getByRole("button",{name:"Save & Review Grading"})).toBeDisabled();
    finishGradingBind!();
    const saveGrading = page.getByRole("button", { name: "Save & Review Grading" });
    const addExpert = page.getByRole("button", { name: "Add expert model" });
    await expect(saveGrading).toBeEnabled();
    await expect(picker.getByRole("combobox", { name: "Key name" })).toHaveValue("relay");
    await addExpert.click();
    await expect(saveGrading).toBeDisabled();
    const second = page.getByRole("group", { name: "Expert model 1", exact: true });
    await second.getByRole("combobox", { name: "Select by" }).selectOption("key");
    await second.getByRole("combobox", { name: "Key name" }).selectOption("relay");
    await second.getByRole("combobox", { name: "Model ID" }).selectOption(longModel);
    await second.getByRole("combobox", { name: "Reasoning effort" }).selectOption("low");
    await expect(second.getByRole("alert")).toContainText("Another row already uses this model configuration");
    await expect(saveGrading).toBeDisabled();
    await second.getByRole("combobox", { name: "Select by" }).selectOption("preset");
    await second.getByRole("combobox", { name: "Preset name" }).selectOption("bound-1");
    await expect(page.getByText("Multi-model synthesis", { exact: true })).toBeVisible();
    await addExpert.click();
    const third = page.getByRole("group", { name: "Expert model 2", exact: true });
    await third.getByRole("combobox", { name: "Select by" }).selectOption("key");
    await third.getByRole("combobox", { name: "Key name" }).selectOption("relay");
    await third.getByRole("combobox", { name: "Model ID" }).selectOption("anthropic/relay-unknown");
    await expect.poll(() => Boolean(finishRemovedBind)).toBe(true);
    await third.getByRole("button", { name: "Remove expert model" }).click();
    const bindingFinished = page.waitForResponse(response => response.url().endsWith("/model"));
    finishRemovedBind!();
    await bindingFinished;
    await expect(third).toHaveCount(0);
    await expect(saveGrading).toBeEnabled();
    expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1)).toBe(true);
    await page.screenshot({ path: testInfo.outputPath("grading-expert-rows.png"), fullPage: true });
    await saveGrading.click();
    await expect.poll(()=>gradingSelection).toMatchObject({
      selected_provider_ids:["bound-2", "bound-1"], primary_provider_id:"bound-2", aggregation_method:"weighted_average", multi_sample_n:1,
    });
    await page.goto("/tasks/byok-fixture/grading-setup");
    await expect(picker.getByRole("combobox", { name: "Reasoning effort" })).toHaveValue("low");
    await expect(second.getByRole("combobox", { name: "Preset name" })).toHaveValue("bound-1");
    await second.getByRole("button", { name: "Remove expert model" }).click();
    await saveGrading.click();
    await expect.poll(()=>gradingSelection).toMatchObject({ selected_provider_ids:["bound-2"], primary_provider_id:"bound-2", aggregation_method:"single" });
    expect(pageErrors).toEqual([]);
    expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1)).toBe(true);
  });
}
