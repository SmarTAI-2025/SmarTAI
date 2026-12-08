import { expect, test } from "@playwright/test";
import type { QuestionStemSave } from "../src/types";

const backend = process.env.SMARTAI_E2E_BACKEND_URL ?? "http://127.0.0.1:8000";
const path = "/tasks/linked-stem";
const oldStem = "计算 6 × 7。";
const newStem = "计算 6 × 8。";

test.use({ hasTouch: true });

for (const width of [1280, 390]) {
  test(`linked question save resumes after reload at ${width}px`, async ({ page }, testInfo) => {
    await page.setViewportSize({ width, height: 900 });
    const errors: string[] = [];
    page.on("pageerror", error => errors.push(error.message));
    page.on("console", message => {
      if (message.type() === "error" && !message.text().includes("net::ERR_CONNECTION_RESET")) {
        errors.push(message.text());
      }
    });
    await page.addInitScript(() => {
      localStorage.setItem("smartai_token", "synthetic-save-token");
      localStorage.setItem("smartai_locale", "zh-CN");
    });
    let operation: QuestionStemSave | undefined;
    let submissions = 0;
    let finishTaskRead: (() => void) | undefined;
    const slowRead = new Promise<void>(resolve => { finishTaskRead = resolve; });
    const problem = {
      q_id: "q1", number: "1", type: "计算题", max_score: 10,
      stem: oldStem, criterion: "答出 42 得 10 分。", reference_answer: "答案是 42。",
    };
    const task = {
      task_id: "linked-stem", name: "Linked question save", status: "problems_ready", workflow_revision: 4,
      question_recognition_provider_id: "terra",
      problem_data: { q1: problem }, student_data: {}, problem_count: 1, student_count: 0,
      created_at: 1, updated_at: 1, kb_docs: {},
    };

    await page.route(`${backend}/**`, async route => {
      const request = route.request(), requestPath = new URL(request.url()).pathname;
      const json = (value: unknown, status = 200) => route.fulfill({ json: value, status });
      if (request.method() === "OPTIONS") return route.fulfill({ status: 204, headers: {
        "Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "*", "Access-Control-Allow-Methods": "*",
      } });
      if (requestPath === "/experts/stage-options") return json(["terra", "luna"].map(model => ({
        provider_id: model, provider_type: "openai", enabled: true, model,
      })));
      if (requestPath === path + "/question-preparation/provider" && request.method() === "PUT") {
        expect(request.postDataJSON()).toEqual({ provider_id: "luna", expected_workflow_revision: 6 });
        task.question_recognition_provider_id = "luna";
        task.workflow_revision = 7;
        return json({ question_recognition_provider_id: "luna", workflow_revision: 7 });
      }
      if (requestPath === "/auth/me") return json({ id: "teacher", username: "Teacher", role: "teacher", is_active: true });
      if (requestPath === "/auth/activity") return json({ token: "synthetic-save-token" });
      if (requestPath === `${path}/question-stem-saves`) return json(operation ? [operation] : []);
      if (requestPath === `${path}/problems/q1/stem-save` && request.method() === "POST") {
        expect(request.postDataJSON()).toEqual({
          stem: newStem, expected_workflow_revision: 4,
          ...(submissions ? { retry_of: "first-save" } : {}),
        });
        operation = { id: submissions++ ? "second-save" : "first-save", q_id: "q1", status: "running",
          workflow_revision: null, error_code: null, stem: newStem };
        // The durable operation already exists when the browser loses the response.
        if (width === 1280 && submissions === 1) return route.abort("connectionreset");
        return json(operation, 202);
      }
      if (requestPath === path) {
        if (task.workflow_revision === 5) await slowRead;
        return json(task);
      }
      if (requestPath.endsWith("/source-files")) return json({
        task_id: task.task_id, workflow_revision: task.workflow_revision, problem_source: null, submission_sources: {},
      });
      return json([]);
    });

    await page.goto(`${path}/questions/q1/content`);
    await expect(page).toHaveURL(/questions\/q1\/content$/);
    expect(await page.title()).not.toBe("");
    const card = page.locator('[data-question-id="q1"]');
    const stem = card.getByRole("textbox", { name: "题目", exact: true });
    const save = card.getByRole("button", { name: "保存", exact: true });
    const updating = card.getByText("正在更新标答和评分标准…");
    await card.getByRole("button", { name: "题目 · 修改", exact: true }).click();
    await expect(save).toHaveCount(0);
    await stem.fill(newStem);
    await stem.fill(oldStem);
    await expect(save).toHaveCount(0);
    await stem.fill(newStem);
    await save.click();
    await expect(updating).toBeVisible();
    await expect(card.getByText("请稍后重试保存。")).toHaveCount(0);
    await page.reload();
    await expect(updating).toBeVisible();
    await expect(card.getByText(newStem, { exact: true })).toBeVisible();
    await expect(card.getByText(oldStem, { exact: true })).toHaveCount(0);
    await expect(card.getByText("答案是 42。")).toBeVisible();
    await card.getByText(newStem, { exact: true }).scrollIntoViewIfNeeded();
    await page.screenshot({ path: testInfo.outputPath("pending-question.png") });
    await expect(card.getByRole("button", { name: "题目 · 修改", exact: true })).toBeDisabled();
    const next = page.getByRole("button", { name: "进入上传作答" });
    const dialog = page.getByRole("alertdialog", { name: "暂时无法进入下一步" });
    // On desktop enter from the overview, so locating the item must also open the correct detail route.
    if (width === 1280) await page.goto(path + "/questions");
    await expect(next).toHaveAttribute("aria-haspopup", "dialog");
    if (width === 390) await next.tap();
    else await next.press("Enter");
    const location = dialog.getByRole("link", { name: /第 1 题 · 题干 · 正在保存并核对标答和评分标准/ });
    await expect(location).toHaveAttribute("href", path + "/questions/q1/content#question-save-q1-stem");
    await page.screenshot({ path: testInfo.outputPath("next-step-during-save.png") });
    if (width === 390) await location.tap();
    else await dialog.getByRole("button", { name: "查看处理位置" }).press("Enter");
    await expect(dialog).toHaveCount(0);
    const target = page.locator("#question-save-q1-stem");
    await expect(target).toBeFocused();
    await expect(target).toBeInViewport();
    await next.click();
    await expect(dialog).toBeVisible();
    expect(submissions).toBe(1);

    operation = { ...operation!, status: "error",
      error_code: width === 390 ? "provider_timeout" : "question_rubric_review_failed" };
    await expect(card.getByText(width === 390 ? /更新标答和评分标准超时/ : /新评分标准未通过复核/)).toBeVisible();
    await expect(dialog).toHaveCount(0);
    await expect(page).toHaveURL(/questions\/q1\/content/);
    await page.reload();
    await card.getByRole("button", { name: "继续修改" }).click();
    await expect(stem).toHaveValue(newStem);
    await save.click();
    await expect(updating).toBeVisible();
    expect(submissions).toBe(2);

    Object.assign(problem, {
      stem: newStem, criterion: "答案 48 得 10 分。", reference_answer: "答案是 48。",
      effective_criterion: "正确得出 48 可得 10 分。",
    });
    task.workflow_revision = 5;
    operation = { id: operation!.id, q_id: "q1", status: "done", workflow_revision: 5, error_code: null };
    await expect(card.getByText("修改已保存，正在读取新版资料…")).toBeVisible();
    await expect(card.getByText(newStem, { exact: true })).toBeVisible();
    await next.click();
    await expect(dialog.getByRole("link", { name: /第 1 题 · 题干 · 正在读取已保存的资料/ })).toBeVisible();
    finishTaskRead!();
    await expect(dialog).toHaveCount(0);
    await expect(next).toBeFocused();
    await expect(page).toHaveURL(/questions\/q1\/content/);

    await expect(card.getByText("答案是 48。")).toBeVisible();
    await expect(card.getByText("正确得出 48 可得 10 分。")).toBeVisible();
    await card.getByRole("button", { name: "查看评分标准原文" }).click();
    await expect(card.getByText(problem.criterion, { exact: true })).toBeVisible();
    await expect(updating).toHaveCount(0);
    await expect(card.getByText(newStem)).toBeVisible();
    await card.getByRole("button", { name: "题目 · 修改", exact: true }).click();
    await expect(stem).toHaveValue(newStem);
    await card.getByRole("button", { name: "题目 · 取消修改", exact: true }).click();
    await expect(stem).toHaveCount(0);
    await card.getByRole("button", { name: "修改第 1 题满分与评分标准" }).click();
    await expect(card.getByRole("textbox", { name: "第 1 题评分标准" })).toHaveValue("正确得出 48 可得 10 分。");
    await expect(page.locator("vite-error-overlay")).toHaveCount(0);
    expect(errors).toEqual([]);
    await page.screenshot({ path: testInfo.outputPath("linked-question-saved.png"), fullPage: true });

    let acceptNumber!: () => void;
    const pendingNumber = new Promise<void>(resolve => { acceptNumber = resolve; });
    await page.route(backend + path + "/problems/q1", async route => {
      expect(route.request().method()).toBe("PUT");
      expect(route.request().postDataJSON()).toEqual({ number: "1.2", expected_workflow_revision: 5 });
      await pendingNumber;
      problem.number = "1.2";
      task.workflow_revision = 6;
      await route.fulfill({ json: { status: "ok", q_id: "q1", workflow_revision: 6, problem } });
    });
    const number = card.locator("#question-save-q1-number");
    await number.getByRole("button", { name: "题号 · 修改" }).click();
    await number.getByRole("textbox", { name: "题号" }).fill("1.2");
    await number.getByRole("button", { name: "保存", exact: true }).click();
    await next.click();
    await dialog.getByRole("link", { name: "第 1 题 · 题号 · 正在保存", exact: true }).click();
    await expect(number).toBeFocused();
    acceptNumber();
    await expect(card.getByRole("heading", { name: "第 1.2 题" })).toBeVisible();
    await expect(page).toHaveURL(/questions\/q1\/content/);
    await expect(page.getByRole("button", { name: "恢复保留的内容" })).toHaveCount(0);
    const model = page.locator("#question-model-control");
    await model.locator("#question-preparation-model").selectOption("luna");
    await model.getByRole("button", { name: "保存", exact: true }).click();
    await expect(model.getByRole("button", { name: "保存", exact: true })).toHaveCount(0);

    const stemField = card.locator("#question-save-q1-stem");
    const edit = stemField.getByRole("button", { name: "题目 · 修改", exact: true });
    await edit.click();
    if (width === 1280) {
      await stem.fill("先放弃的修改");
      await stemField.getByRole("button", { name: "题目 · 取消修改" }).click();
      await page.getByRole("alertdialog").getByRole("button", { name: "不暂存并离开" }).click();
      await edit.click();
    }
    await expect(stem).toHaveValue(newStem);
    const nextStem = "计算 6 × 9。";
    await stem.fill(nextStem);
    await page.route(backend + path + "/problems/q1/stem-save", async route => {
      operation = { id: "next-edit", q_id: "q1", status: "running", workflow_revision: null, error_code: null, stem: nextStem };
      await route.fulfill({ status: 202, json: operation });
    });
    const [request] = await Promise.all([
      page.waitForRequest(req => req.method() === "POST" && new URL(req.url()).pathname === path + "/problems/q1/stem-save"),
      stemField.getByRole("button", { name: "保存", exact: true }).click(),
    ]);
    expect(request.postDataJSON()).toEqual({ stem: nextStem, expected_workflow_revision: 7 });
    await expect(updating).toBeVisible();
    Object.assign(problem, { stem: nextStem, reference_answer: "答案是 54。", criterion: "答案 54 得 10 分。", effective_criterion: "答案 54 得 10 分。" });
    task.workflow_revision = 8;
    operation = { ...operation!, status: "done", workflow_revision: 8 };
    await expect(card.getByText("答案是 54。")).toBeVisible();
    await expect(stemField.getByText(nextStem, { exact: true })).toBeVisible();
    await expect(updating).toHaveCount(0);
    expect(errors).toEqual([]);
  });
}

for (const field of ["type", "reference_answer", "solution_code"] as const) {
  test("shows submitted " + field + " while linked materials update", async ({ page }) => {
    const label = { type: "题型", solution_code: "参考代码", reference_answer: "标答 / 解题步骤" }[field];
    const original = { type: "编程题", solution_code: "print(42)", reference_answer: "答案是 42。" }[field];
    const changed = { type: "concept", solution_code: "print(48)", reference_answer: "答案是 48。" }[field];
    const displayed = field === "type" ? "概念题" : changed;
    const problem = { q_id: "q1", number: "1", type: "编程题", stem: "输出结果。",
      max_score: 10, criterion: "输出正确得 10 分。", [field]: original };
    const task = { task_id: "linked-stem", name: "Material review", status: "problems_ready", workflow_revision: 1,
      problem_data: { q1: problem }, student_data: {}, student_count: 0, problem_count: 1, created_at: 1, updated_at: 1, kb_docs: {} };
    let receipt: QuestionStemSave | undefined;
    await page.addInitScript(() => {
      localStorage.setItem("smartai_token", "synthetic-save-token");
      localStorage.setItem("smartai_locale", "zh-CN");
    });
    await page.route(backend + "/**", async route => {
      const url = new URL(route.request().url()).pathname;
      if (url === "/auth/me") return route.fulfill({ json: { id: "teacher", username: "Teacher", role: "teacher", is_active: true } });
      if (url === "/auth/activity") return route.fulfill({ json: { token: "synthetic-save-token" } });
      if (url === path + "/problems/q1/material-save") {
        expect(route.request().postDataJSON()).toEqual({ field, value: changed, expected_workflow_revision: 1,
          ...(receipt?.status === "error" && { retry_of: receipt.id }) });
        receipt = { id: "material", field, q_id: "q1", status: "running", workflow_revision: null, error_code: null, [field]: changed };
        return route.fulfill({ status: 202, json: receipt });
      }
      if (url === path + "/question-stem-saves") return route.fulfill({ json: receipt ? [receipt] : [] });
      return route.fulfill({ json: url === path ? task : [] });
    });
    await page.goto(path + "/questions/q1/content");
    const section = page.locator("section").filter({ has: page.getByRole("heading", { name: label, exact: true }) }).last();
    await section.getByRole("button", { name: label + " · 修改", exact: true }).click();
    const save = section.getByRole("button", { name: "保存", exact: true });
    await expect(save).toHaveCount(0);
    const editor = section.getByRole(field === "type" ? "combobox" : "textbox");
    if (field === "type") await editor.selectOption(changed);
    else await editor.fill(changed);
    await save.click();
    for (const reload of [false, true]) {
      if (reload) await page.reload();
      await expect(section.getByRole("status")).toContainText(field === "type" ? "正在检查标答和评分标准" : "正在核对关联材料");
      await expect(section).toContainText(displayed);
      await expect(section).not.toContainText(original);
    }
    await page.getByRole("button", { name: "进入上传作答" }).click();
    const dialog = page.getByRole("alertdialog", { name: "暂时无法进入下一步" });
    await expect(dialog.getByRole("link")).toHaveAttribute("href", path + "/questions/q1/content#question-save-q1-" + field);
    await dialog.getByRole("link").click();
    await expect(section).toBeFocused();
    if (field === "type") {
      receipt = { ...receipt!, status: "error", error_code: "provider_response_invalid" };
      await expect(section.getByRole("alert")).toContainText("更新失败");
      await expect(section).toContainText(original);
      await section.getByRole("button", { name: "继续修改" }).click();
      await expect(editor).toHaveValue(changed);
      await save.click();
      await expect(section.getByRole("status")).toContainText("正在检查标答和评分标准");
    }
    problem[field] = displayed;
    task.workflow_revision = 2;
    receipt = { ...receipt!, status: "done", workflow_revision: 2 };
    await expect(section.getByRole("status")).toHaveCount(0);
    await section.getByRole("button", { name: label + " · 修改", exact: true }).click();
    await expect(editor).toHaveValue(changed);
    await expect(save).toHaveCount(0);
  });
}
