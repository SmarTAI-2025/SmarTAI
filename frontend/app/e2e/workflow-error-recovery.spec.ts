import { test, expect, type Page } from "@playwright/test";
import type { ProviderFailure } from "../src/types/progress";

// Synthetic API responses only. Never use a user's task, key or paid endpoint.
async function fixture(page: Page, stage: "problems" | "submissions" | "grading", code = "provider_request_rejected", startSucceeds = false, diagnostic?: ProviderFailure, locale = "zh-CN", unreadable = false, sharedOnly = false) {
  const calls: Array<{ path: string; body: string }> = [];
  const errors: string[] = [];
  page.on("pageerror", (error) => errors.push(error.message));
  const savedModel = sharedOnly ? "sg_" + "1".repeat(24) : "old";
  const replacement = sharedOnly ? "sg_" + "2".repeat(24) : "new";
  const providers = [savedModel, replacement].map((id, index) => ({
    provider_id: id, provider_type: sharedOnly ? "platform" : "openai", model: `synthetic-${index === 0 ? "old" : "new"}`, enabled: true,
    is_default: index === 0, is_shared: sharedOnly, scope: sharedOnly ? "shared" : "owner", editable: !sharedOnly,
    shared_model_group_id: sharedOnly ? id : undefined, max_concurrent: 1, rpm: 10, image_capability_status: "unverified",
  }));
  const task = { task_id: "recovery-task", name: "Synthetic recovery task", status: "error", workflow_revision: 7,
    last_failed_job_id: `${stage}-job`, extract_job_id: "problems-job", parse_job_id: stage !== "problems" ? "submissions-job" : null, grading_job_id: stage === "grading" ? "grading-job" : null,
    error: code, problem_count: stage === "problems" ? 0 : 1, student_count: stage === "grading" ? 1 : 0,
    problem_file_name: "saved.pdf", pending_submission_file_name: stage !== "problems" ? "saved.zip" : null,
    question_recognition_provider_id: savedModel, submission_recognition_provider_id: savedModel, grading_setup_configured: stage === "grading", problem_data: {}, submission_source_summary: null, submission_sources: [] };
  const setup = { schema_version: 1, selected_provider_ids: [savedModel], primary_provider_id: savedModel, aggregation_method: "single", multi_sample_n: 1, knowledge_scope: "none", feedback_tone: "neutral", feedback_length: "medium", feedback_language: "zh", suggest_corrections: true, low_confidence_threshold: 0.6,  };
  const setupResponse = { task_id: task.task_id, task_status: task.status, workflow_revision: 7, configured: true, grading_setup: setup, suggested_setup: null, grading_setup_fingerprint: "synthetic", grading_setup_updated_at: 1,
    available_experts: providers, knowledge: { scope_options: ["none", "all_task_docs"], task_doc_count: 0, task_docs: [] }, readiness: { ready: true, blocking_issues: [], warnings: [] } };
  await page.addInitScript((language) => { localStorage.setItem("smartai_token", "synthetic-recovery-token"); localStorage.setItem("smartai_locale", language); }, locale);
  const backend = process.env.SMARTAI_E2E_BACKEND_URL ?? "http://127.0.0.1:8000";
  await page.route(`${backend.replace(/\/$/, "")}/**`, async (route) => {
    const req = route.request(), path = new URL(req.url()).pathname;
    const method = req.method();
    const json = (body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
    if (method === "OPTIONS") return route.fulfill({ status: 204, headers: { "Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "*", "Access-Control-Allow-Methods": "*" } });
    // Session renewal is expected on human input, but is not a task/model mutation.
    if (path === "/auth/activity" && method === "POST") return json({ token: "synthetic-recovery-token" });
    if (path.endsWith("/content-language/default")) return json({ language: "zh" });
    if (method === "POST" || method === "PUT") {
      calls.push({ path, body: req.postData() ?? "" });
      if (path.endsWith("/question-preparation/sources/preflight")) return json({ source_token: "new-source", source: { stored_file_id: "stored-pdf" } });
      if (startSucceeds) {
        task.status = stage === "problems" ? "extracting_problems" : stage === "submissions" ? "parsing_submissions" : "grading";
        task.error = ""; task.workflow_revision += 1;
        return json({ status: "started", task_id: task.task_id, job_id: `${stage}-restarted`, workflow_revision: task.workflow_revision });
      }
      return json({ detail: { code } }, 422);
    }
    if (path === "/auth/me") return json({ id: "synthetic-teacher", username: "test", email: "synthetic@example.test", role: "teacher", is_active: true, created_at: 0 });
    if (path === "/experts/connections") return json([]);
    if (path.startsWith("/experts/")) return json(providers);
    if (path.endsWith("/question-preparation/input")) return json({ task_id: task.task_id, workflow_revision: 7, input: { job_id: "problems-job", recognition_provider_id: "old", score_policy: { mode: "uniform", uniform_max_score: 15 }, sources: [
      { source_token: "old-source", role: "problem", source_kind: "upload", filename: "saved.pdf", stored_file_id: "stored-pdf", library_material_id: null, inline_text: "", structure_mode: "extract_from_source", extraction_hint: "保留图表\n页码: 3-5\n题号: 1.1.5", recognition_options: { pages: [3, 4, 5], targets: ["1.1.5"] }, enable_material_ocr: false, save_to_library: false, available: true },
    ] } });
    if (path.endsWith("/submission-recognition/input")) return json({ task_id: task.task_id, workflow_revision: 7, input: { job_id: "submissions-job", stored_file_id: "stored-zip", filename: "saved.zip", available: true, identity_mode: "roster", roster_name: "saved-roster.csv", roster_count: 2, recognition_provider_id: "old" } });
    if (path.endsWith("/draft-reference")) return json({ available: true, prepared: false, filename: "saved.pdf" });
    if (path.endsWith("/question-preparation/capabilities")) return json({ source_roles: Object.fromEntries(["problem", "reference_answer", "rubric", "programming_tests"].map((role) => [role, { accepted_extensions: [".pdf", ".txt", ".png"] }])), reader: { ocr: true }, limits: { max_file_bytes: 5242880 }, score_policy: { maximum_max_score: 10000, per_question_text_max_characters: 12000 } });
    if (path.endsWith("/grading-setup")) return json(setupResponse);
    if (unreadable && [`/tasks/${task.task_id}`, `/tasks/${task.task_id}/state`].includes(path)) {
      return json({ detail: { code: "version_conflict" } }, 409);
    }
    if (path === `/tasks/${task.task_id}/state`) return json({ ...task, progress: { phase: task.status === "error" ? "error" : "processing", current_step: stage, error_detail: task.error, messages: [], provider_failures: diagnostic ? [diagnostic] : [] } });
    if (path === `/tasks/${task.task_id}`) return json(task);
    if (path.endsWith("/kb")) return json({ docs: [] });
    return json({ items: [], total: 0 });
  });
  page.on("dialog", (dialog) => void dialog.accept());
  return { calls, errors, replacement, task };
}

for (const locale of ["zh-CN", "en-US"]) {
  test(`mixed ZIP diagnostics count files independently and survive refresh: ${locale}`, async ({ page }, info) => {
    const zh = locale === "zh-CN";
    await page.setViewportSize({ width: zh ? 1440 : 390, height: 900 });
    const { task, calls, errors } = await fixture(page, "submissions", "submission_parse_invalid", false, undefined, locale);
    const files = Array.from({ length: 125 }, (_, i) => ({
      source_id: String(i), file_id: String(i), file_name: `upload-${String(i).padStart(3, "0")}.pdf`,
      job_id: task.parse_job_id, content_type: "application/pdf", size_bytes: i ? null : 1024,
      status: "failed", internal_status: "parse_failed", matched_answer_count: i ? 0 : 6,
      reason_code: i ? "submission_archive_processing_unavailable" : "submission_parse_invalid",
      answer_required_diagnostic_count: i ? 0 : 1, retryable: true, unknown_question_ids: [],
    }));
    Object.assign(task, { submission_sources: files,
      submission_source_summary: { uploaded: 125, parsed: 0, failed: 125, pending: 0, identity_needs_review: 0 } });
    await page.goto("/tasks/recovery-task/submissions/progress");
    const alert = page.getByRole("alert");
    for (const refresh of [false, true]) {
      if (refresh) {
        files.reverse();
        task.error = "submission_batch_incomplete";
        await page.reload();
      }
      await expect(alert).toContainText(zh ? "125 份文件未完成识别" : "125 files need further processing");
      await expect(alert).toContainText(zh ? "124 份文件：压缩包" : "124 files: Archive member");
      await expect(page.getByText(zh ? "已匹配 6 条作答" : "6 responses matched")).toBeVisible();
      await expect(alert).toContainText(zh ? "1 份文件：作答识别" : "1 file: Submission recognition");
      await expect(page.getByText(zh ? /1 条作答需要逐题核对/ : /1 response needs action/)).toBeVisible();
      await expect(page.getByText("184 B")).toHaveCount(0);
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
      await alert.screenshot({ path: info.outputPath(`mixed-${refresh}.png`) });
      await page.getByRole("button", { name: zh ? "查看全部 125 份文件" : "Show all 125 files" }).click();
      await expect(page.getByText("upload-124.pdf")).toBeVisible();
      await expect(page.getByText("upload-000.pdf")).toBeVisible();
    }
    expect(calls).toEqual([]);
    expect(errors).toEqual([]);
  });

  test(`each preparation material has one replaceable source: ${locale}`, async ({ page }) => {
    const { calls, errors } = await fixture(page, "problems", undefined, false, undefined, locale);
    const zh = locale === "zh-CN";
    await page.goto("/tasks/recovery-task/upload/problems");
    await expect(page.getByRole("button", { name: zh ? "添加题目" : "Add Question Source", exact: true })).toHaveCount(0);
    for (const [tab, add] of (zh ? [
      [/3\. 标答/, "添加标答"], [/2\. 评分标准/, "添加评分标准"], [/4\. 测试样例/, "添加测试资料"],
    ] : [
      [/3\. Reference Answers/, "Add Reference Answer Source"], [/2\. Rubrics/, "Add Rubric Source"], [/4\. Test Cases/, "Add Programming Tests"],
    ]) as Array<[RegExp, string]>) {
      await page.getByRole("button", { name: tab }).click();
      await page.getByRole("button", { name: add, exact: true }).click();
      await expect(page.getByRole("button", { name: add, exact: true })).toHaveCount(0);
      await expect(page.locator('input[type="file"]')).toHaveCount(1);
      await page.getByRole("button", { name: zh ? "课程资料库" : "Course Library", exact: true }).click();
      await expect(page.getByRole("button", { name: add, exact: true })).toHaveCount(0);
      if (add === "添加评分标准" || add === "Add Rubric Source") {
        await page.getByRole("button", { name: zh ? "自然语言描述" : "Describe", exact: true }).click();
        await expect(page.getByRole("button", { name: add, exact: true })).toHaveCount(0);
      }
      await page.getByRole("button", { name: zh ? "删除这份资料" : "Remove this source", exact: true }).click();
      await expect(page.getByRole("button", { name: add, exact: true })).toBeVisible();
      await page.getByRole("button", { name: add, exact: true }).click();
      await expect(page.locator('input[type="file"]')).toHaveCount(1);
    }
    expect(calls).toHaveLength(0);
    expect(errors).toEqual([]);
  });
}

for (const stage of ["problems", "submissions"] as const) {
  for (const locale of ["zh-CN", "en-US"]) {
    test(`model permission failure preserves manual retry: ${stage} ${locale}`, async ({ page }, testInfo) => {
      await page.setViewportSize({ width: locale === "zh-CN" ? 390 : 1440, height: 900 });
      const { calls, errors } = await fixture(page, stage, "provider_permission_denied", true, undefined, locale);
      const consoleErrors: string[] = [];
      page.on("console", message => { if (message.type() === "error") consoleErrors.push(message.text()); });
      await page.goto(`/tasks/recovery-task/${stage}/progress`);
      await expect(page.getByRole("heading", { name: locale === "zh-CN" ? "服务商账号没有所需权限" : "The provider account lacks the required permission" })).toBeVisible();
      await expect(page.getByText(/百度控制台|Baidu console/)).toHaveCount(0);
      const retry = page.getByRole("button", { name: /重试失败项|Retry failed/i });
      await expect(retry).toBeEnabled();
      await page.reload();
      await expect(retry).toBeEnabled();
      expect(calls).toHaveLength(0);
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
      await page.screenshot({ path: testInfo.outputPath("permission-recovery.png"), fullPage: true });
      await retry.click();
      await expect.poll(() => calls.length).toBe(1);
      expect(calls[0].path).toContain(`/${stage}-job/retry`);
      expect(JSON.parse(calls[0].body)).toMatchObject({ recognition_provider_id: "old", expected_workflow_revision: 7 });
      expect(errors).toEqual([]);
      expect(consoleErrors).toEqual([]);
    });
  }
  for (const locale of ["zh-CN", "en-US"]) {
    for (const width of [390, 1440]) {
      test(`recognition failure page and reason survive refresh without sending any retry: ${stage} ${locale} ${width}`, async ({ page }, testInfo) => {
        await page.setViewportSize({ width, height: 900 });
        const { calls, errors } = await fixture(page, stage, "provider_submit_uncertain", true,
          { code: "provider_recitation_blocked", pages: [8] }, locale);
        const consoleErrors: string[] = [];
        page.on("console", (message) => { if (message.type() === "error") consoleErrors.push(message.text()); });
        await page.goto(`/tasks/recovery-task/${stage}/progress`);
        const reason = page.getByText(locale === "zh-CN" ? /PDF 第 8 页/ : /Affected PDF pages: 8/);
        await expect(reason).toBeVisible();
        await expect(reason).toContainText("RECITATION");
        const retry = page.getByRole("button", { name: /重试失败项|Retry failed/i });
        await expect(retry).toBeEnabled();
        await page.reload();
        await expect(reason).toBeVisible();
        await expect(retry).toBeEnabled();
        expect(calls).toHaveLength(0);
        for (const content of [reason, retry]) {
          expect(await content.evaluate((element) => {
            const bounds = element.getBoundingClientRect();
            return bounds.left >= 0 && bounds.right <= window.innerWidth && element.scrollWidth <= element.clientWidth;
          })).toBe(true);
        }
        await page.screenshot({ path: testInfo.outputPath("failure.png"), fullPage: true });
        await expect(page.getByRole("checkbox")).toHaveCount(0);
        await retry.click();
        await expect.poll(() => calls.length).toBe(1);
        expect(calls[0].body).toContain('"acknowledge_possible_duplicate_call":true');
        expect(errors).toEqual([]);
        expect(consoleErrors).toEqual([]);
      });
    }
  }
}

test("mobile recovery actions stay visible and do not overflow", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const { calls, errors } = await fixture(page, "submissions", "provider_request_rejected");
  await page.goto("/tasks/recovery-task/submissions/progress");
  await expect(page.getByRole("button", { name: "重试失败项", exact: true })).toBeVisible();
  await expect(page.getByRole("link", { name: "返回修改配置" })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.screenshot({ path: "output/playwright/workflow-mobile-error.png", fullPage: true });
  expect(calls).toHaveLength(0); expect(errors).toEqual([]);
});

for (const width of [1280, 390]) {
  test(`upload guidance explains filename-only questions and accepts reselection (${width}px)`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 });
    const { calls, errors } = await fixture(page, "problems", "provider_request_rejected", true);
    await page.route("**/question-preparation/input", route => route.fulfill({ json: { input: {
      job_id: "problems-job", recognition_provider_id: "old", score_policy: { mode: "default_10" }, sources: [
        { source_token: "old-source", role: "problem", source_kind: "library", filename: "saved.pdf", stored_file_id: null, library_material_id: "material-1", inline_text: "", structure_mode: "organized", extraction_hint: "", recognition_options: {}, enable_material_ocr: false, save_to_library: false, available: true },
      ],
    } } }));
    await page.goto("/tasks/recovery-task/upload/problems");
    await expect(page.getByText("资料库文件已就绪。")).toBeVisible();
    await page.getByRole("button", { name: "上传新文件", exact: true }).click();
    await expect(page.getByText("待重新选择：saved.pdf")).toBeVisible();
    const start = page.getByRole("button", { name: "重新识别全部资料", exact: true });
    await expect(start).toBeDisabled();
    expect(calls).toHaveLength(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await page.screenshot({ path: `output/playwright/upload-guidance-${width}.png`, fullPage: true });
    await page.getByLabel("选择文件", { exact: true }).setInputFiles({ name: "saved.pdf", mimeType: "application/pdf", buffer: Buffer.from("synthetic question") });
    await expect(page.getByText("待重新选择：saved.pdf")).toHaveCount(0);
    await start.click();
    await expect.poll(() => calls.length).toBe(2);
    expect(calls[0].body).toContain('filename="saved.pdf"');
    expect(errors).toEqual([]);
  });
}

test("upload guidance explains a missing supplemental material without starting work", async ({ page }) => {
  const { calls, errors } = await fixture(page, "problems");
  await page.route("**/tasks/recovery-task", route => route.fulfill({ json: { task_id: "recovery-task", name: "Synthetic import", status: "problems_ready", problem_count: 1, workflow_revision: 7 } }));
  await page.goto("/tasks/recovery-task/questions/import");
  const start = page.getByRole("button", { name: "开始导入并匹配到题目" });
  await expect(start).toBeEnabled();
  await expect(page.locator("#material-import-action-message")).toHaveText("请选择课程资料或上传新文件。");
  const dialog = page.waitForEvent("dialog");
  await start.click();
  expect((await dialog).message()).toBe("请选择课程资料或上传新文件。");
  expect(calls).toHaveLength(0);
  expect(errors).toEqual([]);
});

test("restored question inputs can start a new job only after manual continuation", async ({ page }) => {
  const { calls, errors } = await fixture(page, "problems", "provider_timeout", true);
  // Form fields can restore before the saved-file availability check finishes.
  await page.route((url) => url.pathname.endsWith("/draft-reference"), async (route) => {
    await new Promise((resolve) => setTimeout(resolve, 1000));
    await route.fulfill({ json: { available: true, prepared: false, filename: "saved.pdf" } });
  });
  await page.goto("/tasks/recovery-task/problems/progress");
  await page.getByRole("link", { name: "返回修改配置" }).click();
  await expect(page.getByLabel("页码（选填）")).toHaveValue("3, 4, 5");
  expect(calls).toHaveLength(0);
  await expect(page.getByText("已上传文件可继续使用。", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "重新识别全部资料" }).click();
  await expect(page).toHaveURL(/\/problems\/progress$/);
  await expect(page.getByRole("heading", { name: "题目准备进度" })).toBeVisible();
  await expect(page.getByRole("button", { name: "重试失败项", exact: true })).toHaveCount(0);
  expect(calls).toHaveLength(2);
  expect(calls[0].body).toContain("stored-pdf");
  expect(calls[0].body).not.toContain('filename="saved.pdf"');
  expect(errors).toEqual([]);
});

test("question failure → model change → restored original form → manual continue", async ({ page }) => {
  const { calls, errors } = await fixture(page, "problems");
  await page.goto("/tasks/recovery-task/problems/progress");
  await expect(page.getByRole("button", { name: "重试失败项", exact: true })).toBeVisible();
  await expect(page.getByRole("link", { name: "检查 BYOK 配置" })).toBeVisible();
  await page.locator("#question-retry-provider").selectOption("new");
  await page.screenshot({ path: "output/playwright/workflow-question-error.png", fullPage: true });
  await page.getByRole("link", { name: "返回修改配置" }).click();
  await expect(page.locator("#question-recognition-provider")).toHaveValue("new");
  await expect(page.getByLabel("页码（选填）")).toHaveValue("3, 4, 5");
  await expect(page.getByLabel("目标题号（选填）")).toHaveValue("1.1.5");
  await expect(page.getByLabel("补充说明（选填）")).toHaveValue("保留图表");
  expect(calls).toHaveLength(0);
  await expect(page.getByText("已上传文件可继续使用。", { exact: true })).toBeVisible();
  await page.screenshot({ path: "output/playwright/workflow-question-restored.png", fullPage: true });
  await page.getByRole("button", { name: "重新识别全部资料" }).click();
  await expect(page.getByRole("button", { name: "重新识别全部资料", exact: true })).toHaveCount(2);
  await expect(page.getByRole("button", { name: "重试失败项", exact: true })).toHaveCount(0);
  await expect.poll(() => calls.length).toBe(2);
  expect(calls[0].body).toContain("stored-pdf");
  expect(calls[0].body).not.toContain('filename="saved.pdf"');
  expect(calls[1].body).toContain('"recognition_provider_id":"new"');
  expect(errors).toEqual([]);
});

test("manual previous-step navigation restores submission archive, roster and options", async ({ page }) => {
  const { calls, errors } = await fixture(page, "submissions", "provider_auth_failed");
  await page.goto("/tasks/recovery-task/submissions/progress");
  await expect(page.getByRole("button", { name: "重试失败项", exact: true })).toBeVisible();
  await page.locator("#submission-retry-provider").selectOption("new");
  await page.getByRole("link", { name: "上传作答", exact: true }).click();
  await expect(page.locator("#submission-recognition-provider")).toHaveValue("new");
  await expect(page.getByText("saved.zip", { exact: true })).toBeVisible();
  await expect(page.getByText("saved-roster.csv (2)", { exact: true })).toBeVisible();
  await expect(page.getByRole("radio", { name: "导入名单" })).toHaveAttribute("aria-checked", "true");
  expect(calls).toHaveLength(0);
  await page.screenshot({ path: "output/playwright/workflow-submissions-restored.png", fullPage: true });
  await page.getByRole("button", { name: "重新识别全部作答", exact: true }).click();
  await expect(page.getByRole("heading", { name: "模型密钥或授权无效" })).toBeVisible();
  expect(calls).toHaveLength(1);
  expect(calls[0].body).toContain("stored-zip");
  expect(calls[0].body).toContain("submissions-job");
  expect(calls[0].body).toContain("new");
  expect(errors).toEqual([]);
});

test("grading error keeps retry and configuration recovery with saved model and notes", async ({ page }) => {
  const { calls, errors } = await fixture(page, "grading", "provider_upstream_unavailable");
  await page.goto("/tasks/recovery-task/grading/progress");
  await expect(page.getByRole("button", { name: "重试失败项", exact: true })).toBeVisible();
  await page.getByRole("link", { name: "返回修改配置" }).click();
  const primary = page.getByRole("group", { name: "主模型", exact: true });
  await expect(primary.getByRole("combobox", { name: "配置名称" })).toHaveValue("old");
  await expect(primary.getByRole("textbox", { name: "模型 ID" })).toHaveValue("synthetic-old");
  await expect(page.getByRole("slider")).toHaveCount(0);
  await page.getByRole("button", { name: /展开高级/ }).click();
  await expect(page.getByRole("combobox", { name: "评语语气" })).toHaveValue("neutral");
  await expect(page.getByRole("textbox", { name: /批改注意事项/ })).toHaveCount(0);
  await page.screenshot({ path: "output/playwright/workflow-grading-restored.png", fullPage: true });
  expect(calls).toHaveLength(0);
  expect(errors).toEqual([]);
});

for (const [stage, picker, code] of [
  ["problems", "#question-retry-provider", "unknown_failure"],
  ["submissions", "#submission-retry-provider", "provider_timeout"],
  ["grading", "#grading-retry-provider", "shared_pool_usage_unavailable"],
] as const) {
  test(`model selection remains visible when ${stage} state cannot be read`, async ({ page }) => {
    const { calls } = await fixture(page, stage, undefined, false, undefined, "zh-CN", true);
    await page.goto(`/tasks/recovery-task/${stage}/progress`);
    const model = page.locator(picker);
    await model.selectOption("new");
    await expect(model).toHaveValue("new");
    await expect(page.getByRole("button", { name: "刷新状态", exact: true })).toBeVisible();
    expect(calls).toHaveLength(0);
  });

  for (const sharedOnly of [true, false]) test(`chooses a ${sharedOnly ? "shared" : "BYOK"} model and retries only failed work in ${stage}`, async ({ page }, testInfo) => {
    await page.setViewportSize({ width: stage === "grading" ? 390 : 1440, height: 900 });
    const { calls, errors, replacement } = await fixture(page, stage, code, true, undefined, "zh-CN", false, sharedOnly);
    await page.goto(`/tasks/recovery-task/${stage}/progress`);
    const model = page.locator(picker);
    await expect(model).toHaveAccessibleName("配置名称");
    await expect(page.getByLabel("选择方式")).toHaveValue("preset");
    if (sharedOnly) {
      await page.getByLabel("选择方式").selectOption("key");
      await model.selectOption({ label: "平台共享" });
      const modelId = page.getByRole("combobox", { name: "模型 ID" });
      await modelId.selectOption({ label: "synthetic-new" });
      await expect(modelId).toHaveValue(replacement);
    } else {
      await model.selectOption(replacement);
      await expect(model).toHaveValue(replacement);
      await expect(page.getByRole("textbox", { name: "模型 ID" })).toHaveValue("synthetic-new");
    }
    await expect(page.getByLabel("推理强度")).toBeVisible();
    expect(calls).toHaveLength(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await page.screenshot({ path: testInfo.outputPath("retry-model.png") });
    await page.getByRole("button", { name: "重试失败项", exact: true }).click();
    await expect.poll(() => calls.length).toBe(1);
    if (stage === "grading") {
      expect(calls[0].path).toBe("/tasks/recovery-task/grade");
      expect(JSON.parse(calls[0].body)).toMatchObject({ retry_scope: "failed_only", retry_provider_id: replacement, expected_workflow_revision: 7 });
    } else {
      expect(calls[0].path).toContain(`/${stage}-job/retry`);
      expect(JSON.parse(calls[0].body)).toMatchObject({ recognition_provider_id: replacement, expected_workflow_revision: 7 });
    }
    expect(errors).toEqual([]);
  });
}

for (const code of ["provider_rate_limited", "provider_timeout", "source_empty", "unknown_failure"]) {
  test(`fallback controls remain usable for ${code}`, async ({ page }) => {
    const { calls, errors } = await fixture(page, "problems", code);
    await page.goto("/tasks/recovery-task/problems/progress");
    await expect(page.getByRole("link", { name: "返回修改配置" })).toBeVisible();
    await page.getByRole("button", { name: "重试失败项", exact: true }).dblclick();
    await expect.poll(() => calls.length).toBeGreaterThan(0);
    expect(calls[0].body).toContain('"use_current_configuration":true');
    expect(errors).toEqual([]);
  });
}

for (const stage of ["problems", "submissions", "grading"] as const) {
  for (const width of [390, 1440]) {
    test(`daily quota allows a new manual retry every round: ${stage} ${width}`, async ({ page }, testInfo) => {
      await page.setViewportSize({ width, height: 900 });
      const { calls, errors } = await fixture(page, stage, "provider_daily_quota_exceeded");
      await page.goto(`/tasks/recovery-task/${stage === "grading" ? "grading" : stage}/progress`);
      const retry = page.getByRole("button", { name: "重试失败项", exact: true });
      await expect(retry).toBeEnabled();
      await expect(page.getByText(/自动重试已停止/)).toBeVisible();
      await page.reload();
      await expect(retry).toBeEnabled();
      expect(calls).toHaveLength(0);
      for (let round = 1; round <= 2; round++) {
        await retry.click();
        await expect.poll(() => calls.length).toBe(round);
        await expect(retry).toBeEnabled();
      }
      if (stage === "grading") {
        const bodies = calls.map(call => JSON.parse(call.body));
        expect(bodies.every(body => body.retry_scope === "failed_only")).toBe(true);
        expect(bodies[0].request_id).not.toBe(bodies[1].request_id);
      }
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
      await page.screenshot({ path: testInfo.outputPath("daily-quota-retry.png"), fullPage: true });
      expect(errors).toEqual([]);
    });
  }
}


for (const stage of ["problems", "submissions", "grading"] as const) {
  test(`zero quota remains truthful and manually retryable: ${stage}`, async ({ page }, testInfo) => {
    await page.setViewportSize({ width: 390, height: 900 });
    const { calls, errors } = await fixture(page, stage, "provider_zero_quota");
    await page.goto(`/tasks/recovery-task/${stage}/progress`);
    await expect(page.getByRole("heading", { name: "该模型当前无可用配额" })).toBeVisible();
    await expect(page.getByText(/服务商明确返回配额为0，本轮自动重试已停止/)).toBeVisible();
    await expect(page.getByText("模型日额度已用完", { exact: true })).toHaveCount(0);
    const retry = page.getByRole("button", { name: "重试失败项", exact: true });
    for (let round = 1; round <= 2; round++) {
      await retry.click();
      await expect.poll(() => calls.length).toBe(round);
      await expect(retry).toBeEnabled();
    }
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await page.screenshot({ path: testInfo.outputPath("zero-quota-retry.png"), fullPage: true });
    expect(errors).toEqual([]);
  });
}

test("uploads a question and navigates all four material steps before starting recognition", async ({ page }) => {
  const { calls, errors } = await fixture(page, "problems", undefined, true);
  await page.goto("/tasks/recovery-task/upload/problems");
  const actions = page.getByRole("navigation", { name: "资料步骤操作" });
  const next = actions.getByRole("button", { name: /下一步/ });
  const previous = actions.getByRole("button", { name: "上一步" });
  await expect(previous).toHaveCount(0);
  await page.getByRole("button", { name: "删除这份资料" }).click();
  await expect(next).toBeDisabled();
  await expect(actions.getByRole("button", { name: /识别/ })).toBeDisabled();
  await page.getByRole("button", { name: "添加题目", exact: true }).click();
  await page.locator('input[type="file"]').setInputFiles({ name: "assignment.pdf", mimeType: "application/pdf",
    buffer: Buffer.from("%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF") });
  await expect(next).toHaveText(/评分标准/);
  await next.click();
  await expect(next).toHaveText(/标答/);
  await next.click();
  await expect(next).toHaveText(/测试样例/);
  await next.click();
  await expect(next).toHaveCount(0);
  await previous.click();
  await page.getByRole("button", { name: /1\. 题目/ }).click();
  await expect(page.getByText("assignment.pdf", { exact: true }).first()).toBeVisible();
  await page.getByRole("button", { name: /4\. 测试样例/ }).click();
  expect(calls).toHaveLength(0);
  await actions.getByRole("button", { name: /识别/ }).click();
  await expect.poll(() => calls.some(call => call.path.endsWith("/question-preparation/jobs"))).toBeTruthy();
  expect(errors).toEqual([]);
});

for (const locale of ["zh-CN", "en-US"]) {
  test(`explicit OCR consent retries the saved material with the selected model ${locale}`, async ({ page }) => {
    const zh = locale === "zh-CN";
    await page.setViewportSize({ width: 390, height: 844 });
    const { calls, errors } = await fixture(page, "problems", "material_ocr_confirmation_required", true, undefined, locale);
    await page.goto("/tasks/recovery-task/problems/progress");
    const retry = page.getByRole("button", { name: zh ? /允许.*视觉 OCR 并重试/ : /Allow visual OCR/ });
    await expect(retry).toBeEnabled();
    await expect(page.getByRole("button", { name: /^(重试失败项|Retry failed items)$/ })).toHaveCount(0);
    await page.reload();
    await expect(retry).toBeEnabled();
    if (!zh) await page.getByRole("combobox", { name: "Preset name" }).selectOption("new");
    expect(calls).toHaveLength(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await retry.click();
    await expect.poll(() => calls.length).toBe(1);
    expect(calls[0].path).toContain("/question-preparation/problems-job/retry");
    expect(JSON.parse(calls[0].body)).toEqual({ recognition_provider_id: zh ? "old" : "new",
      expected_workflow_revision: 7, use_current_configuration: true, enable_material_ocr: true });
    expect(errors).toEqual([]);
  });
}
