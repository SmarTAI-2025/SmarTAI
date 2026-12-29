import { expect, test } from "@playwright/test";

const backend = process.env.SMARTAI_E2E_BACKEND_URL ?? "http://127.0.0.1:8000";
const publicId = "sg_" + "1".repeat(24);
const shared = { provider_id: publicId, shared_model_group_id: publicId, model: "Classroom", provider_type: "platform",
  is_shared: true, scope: "shared", enabled: true, max_concurrent: 1, rpm: 0 };
const ocr = { provider_id: "ocr:fixture", model: "OCR", provider_type: "baidu_unlimited_ocr",
  provider_kind: "ocr", enabled: true, max_concurrent: 1, rpm: 0 };
const material = { material_id: "material", document_id: "doc", filename: "Algebra.txt", category: "textbook",
  labels: [], parse_status: "ready", size_bytes: 20, updated_at: 1, created_at: 1, task_reference_count: 0 };
const partial = { id: "run", status: "partial", total_pages: 3, processed_pages: 3, searchable_pages: 2, failed_pages: 1 };

for (const [account, withKey, width] of [["shared only", false, 1440], ["shared and BYOK", true, 390]] as const) {
  test(`library model selection for search, upload and retry (${account})`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    const errors: string[] = [];
    page.on("pageerror", error => errors.push(error.message));
    const searches: unknown[] = [];
    const retries: string[] = [];
    let uploadBody = "";
    let releaseModels!: () => void;
    const modelsReady = new Promise<void>(resolve => { releaseModels = resolve; });
    await page.addInitScript(() => {
      localStorage.setItem("smartai_token", "synthetic-teacher");
      localStorage.setItem("smartai_locale", "en-US");
    });
    await page.route(backend + "/**", async route => {
      const request = route.request();
      const path = new URL(request.url()).pathname;
      const json = (data: unknown) => route.fulfill({ json: data });
      if (path === "/auth/me") return json({ id: "teacher", username: "Teacher", role: "teacher", auth_scope: "user", is_active: true });
      if (path === "/auth/activity") return json({ token: "synthetic-teacher" });
      if (path === "/experts/available") return json([shared]);
      if (path === "/experts/stage-options") { await modelsReady; return json([shared, ocr]); }
      if (path === "/experts/connections") return json(withKey ? [{ id: "key", display_name: "Personal key", enabled: true,
        provider_type: "openai", models: [], catalog_status: "empty" }] : []);
      if (path === "/courses/") return json([]);
      if (path === "/course-materials/groups") return json({ items: [], total: 0 });
      if (path === "/course-materials/" && request.method() === "POST") {
        uploadBody = request.postDataBuffer()?.toString() ?? "";
        return json({ ...material, created: true });
      }
      if (path === "/course-materials/") return json({ items: [{ ...material, parse_status: "partial", ingestion: partial }], total: 1,
        summary: { materials: 1, parsed: 1, groups: 0, referenced: 0 } });
      if (path === "/knowledge/storage/usage") return json({ used_bytes: 20, limit_bytes: 10000, available_bytes: 9980,
        available_document_bytes: 9980, reserved_bytes: 0, retrying_cleanup_bytes: 0, cleanup_pending_bytes: 0 });
      if (path === "/knowledge/search") {
        searches.push(request.postDataJSON());
        const cached = searches.length === 3;
        return json({ matches: [], query_plan: { status: searches.length === 1 ? "rewrite_timeout" : "rewritten",
          provider_calls: cached ? 0 : 1, cached } });
      }
      if (path === "/knowledge/activity") return json({ items: [], total: 0, active_count: 0 });
      if (path === "/knowledge/documents/doc/coverage") return json({ summary: partial,
        pages: [{ page_number: 3, state: "failed" }], next_offset: null });
      if (path === "/knowledge/documents/doc/retry-failed") {
        retries.push(request.postDataBuffer()?.toString() ?? "");
        return json({ status: "queued" });
      }
      throw new Error("Unexpected route " + path);
    });
    await page.goto("/knowledge-base");
    const search = page.getByRole("region", { name: "Search material content" });
    await expect(search).toBeVisible();
    await expect(search.getByLabel("Select by")).toBeVisible();
    releaseModels();
    const model = search.getByRole("combobox", { name: "Preset name" });
    await expect(model.locator('option[value="' + shared.provider_id + '"]')).toHaveText("Platform shared · Classroom");
    await expect(model.locator('option[value="' + ocr.provider_id + '"]')).toHaveCount(0);
    await model.selectOption(shared.provider_id);
    expect(searches).toHaveLength(0);
    await search.getByRole("textbox", { name: "Search terms or question" }).fill("finite group");
    await search.getByRole("button", { name: "Search" }).click();
    await expect(search.getByText("Model calls this search: 1")).toBeVisible();
    await expect(search.getByRole("alert")).toBeVisible();
    await search.getByRole("button", { name: "Search" }).click();
    await expect(search.getByRole("alert")).toHaveCount(0);
    await expect(search.getByText("Model calls this search: 1")).toBeVisible();
    await search.getByRole("button", { name: "Search" }).click();
    await expect(search.getByText("Model calls this search: 0 · Reused query")).toBeVisible();
    expect(searches).toEqual(Array(3).fill({ query: "finite group", document_ids: ["doc"], limit: 5, query_provider_id: shared.provider_id }));

    await page.getByRole("button", { name: "Upload", exact: true }).click();
    const dialog = page.getByRole("dialog");
    const uploadModel = dialog.getByRole("combobox", { name: "Preset name" });
    await expect(uploadModel.locator('option[value="' + ocr.provider_id + '"]')).toHaveCount(1);
    await uploadModel.selectOption(shared.provider_id);
    expect.soft(await uploadModel.evaluate(field => field.clientWidth)).toBeGreaterThanOrEqual(160);
    await dialog.locator('input[type="file"]').setInputFiles({ name: "diagram.png", mimeType: "image/png",
      buffer: Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/y5RZLgAAAABJRU5ErkJggg==", "base64") });
    await dialog.getByRole("button", { name: "Upload", exact: true }).click();
    await expect(dialog).toHaveCount(0);
    expect(uploadBody).toContain('name="recognition_route_id"\r\n\r\n' + shared.provider_id);
    {
      const details = page.getByRole("row", { name: /Algebra\.txt/ }).locator("details");
      await details.locator("summary").click();
      const retry = details.getByRole("button", { name: "Retry gaps" });
      await expect(retry).toBeEnabled();
      const mode = details.getByLabel("Select by");
      expect.soft(await mode.evaluate(field => field.clientWidth)).toBeGreaterThanOrEqual(120);
      await mode.selectOption("key");
      await expect(details.getByLabel("Key name").getByRole("option", { name: "Platform shared" })).toHaveCount(1);
      await expect(details.getByLabel("Key name").getByRole("option", { name: "Personal key" })).toHaveCount(withKey ? 1 : 0);
      await expect(retry).toBeDisabled();
      await mode.selectOption("preset");
      await expect(details.getByLabel("Preset name").locator("option:checked")).toHaveText("Current default model");
      await expect(retry).toBeEnabled();
      expect(retries).toHaveLength(0);
      await retry.click();
      await expect.poll(() => retries.length).toBe(1);
      expect(retries[0]).toContain('name="expected_ingestion_id"\r\n\r\n' + partial.id);
      expect(retries[0]).not.toContain("recognition_route_id");
    }
    expect(errors).toEqual([]);
  });
}
