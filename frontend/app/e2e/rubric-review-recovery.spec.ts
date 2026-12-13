import { expect, test } from "@playwright/test";

const backend = process.env.SMARTAI_E2E_BACKEND_URL ?? "http://127.0.0.1:8000";

for (const width of [1280, 390]) test(`legacy scoring text can retry rule generation before upload (${width}px)`, async ({ page }, info) => {
  await page.setViewportSize({ width, height: 900 });
  await page.addInitScript(() => {
    localStorage.setItem("smartai_token", "synthetic-review-token");
    localStorage.setItem("smartai_locale", "zh-CN");
  });
  const errors: string[] = [];
  page.on("pageerror", e => errors.push(e.message));
  page.on("console", m => { if (m.type() === "error" && !/Failed to load resource:.*422/.test(m.text())) errors.push(m.text()); });
  const question = { q_id: "q1", number: "1", type: "计算题", stem: "求 2 + 2。", max_score: 10,
    criterion: "结果正确得 10 分。", reference_answer: "4", rubric_confirmation_required: true,
    review_status: "edited", max_score_review_status: "confirmed", preparation_issues: [] };
  const task = { task_id: "rubric-confirm", name: "评分规则确认", status: "problems_ready", workflow_revision: 1,
    problem_data: { q1: question }, student_data: {}, problem_count: 1, student_count: 0, created_at: 1, updated_at: 1, kb_docs: {} };
  const path = "/tasks/rubric-confirm";
  let attempts = 0;
  await page.route(`${backend}/**`, async route => {
    const request = route.request(), url = new URL(request.url()).pathname;
    const json = (value: unknown) => route.fulfill({ json: value });
    if (request.method() === "OPTIONS") return route.fulfill({ status: 204 });
    if (url === "/auth/me") return json({ id: "teacher", username: "Teacher", role: "teacher", is_active: true });
    if (url === "/auth/activity") return json({ token: "synthetic-review-token" });
    if (url === path) return json(task);
    if (url === path + "/problems/q1" && request.method() === "PUT") {
      expect(request.postDataJSON()).toMatchObject({ expected_workflow_revision: 1, review_status: "confirmed" });
      if (++attempts === 1) return route.fulfill({ status: 422, json: { error: { code: "invalid_structured_rubric" } } });
      question.rubric_confirmation_required = false;
      question.review_status = "confirmed";
      return json({ status: "ok", q_id: "q1", problem: question, workflow_revision: ++task.workflow_revision });
    }
    return json([]);
  });
  await page.goto(path + "/questions");
  await expect(page).toHaveTitle("SmarTAI");
  await page.getByRole("button", { name: "进入上传作答", exact: true }).click();
  const dialog = page.getByRole("alertdialog");
  await expect(dialog).toContainText("评分标准文字已保存，请确认本题以生成评分规则。");
  await page.screenshot({ path: info.outputPath("rubric-confirmation.png") });
  await dialog.getByRole("button", { name: "前往问题位置" }).click();
  const confirm = page.getByRole("button", { name: "第 1 题 · 待确认", exact: true });
  await confirm.click();
  await expect(page.getByRole("alert").filter({ hasText: "模型未能整理出可用的评分规则" })).toContainText("可重新确认再试一次");
  await confirm.click();
  await expect(page.getByRole("button", { name: "第 1 题 · 已确认", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "进入上传作答", exact: true }).click();
  await expect(page).toHaveURL(/submissions\/upload$/);
  await expect(page.locator("vite-error-overlay")).toHaveCount(0);
  expect(errors).toEqual([]);
});

for (const locale of ["zh-CN", "en-US"]) for (const width of [1280, 390]) for (const recovered of [false, true]) {
  test(`rubric review preserves edits and explains model recovery (${locale}, ${width}px, recovered=${recovered})`, async ({ page }, testInfo) => {
    const zh = locale === "zh-CN";
    await page.setViewportSize({ width, height: 900 });
    const errors: string[] = [];
    page.on("pageerror", error => errors.push(error.message));
    page.on("console", message => {
      if (message.type() === "error" && !/Failed to load resource:.*422/.test(message.text())) errors.push(message.text());
    });
    await page.addInitScript(language => {
      localStorage.setItem("smartai_token", "synthetic-review-token");
      localStorage.setItem("smartai_locale", language);
    }, locale);
    const criterion = zh ? "列式3分，计算结果8分。" : "Equation: 3 points. Result: 8 points.";
    const question = { q_id: "q1", number: "1", type: "计算题", max_score: 10,
      stem: zh ? "笔和本共17元，本10元，求笔价。" : "A pen and notebook cost 17 dollars. The notebook costs 10 dollars. Find the pen's price.",
      criterion: recovered ? "" : criterion, reference_answer: "10+x=17, x=7.", review_status: "needs_review", max_score_review_status: "needs_review",
      preparation_issues: [{ issue_id: "review", field: "rubric", code: "generation_failed", severity: "blocking", status: "open",
        details: { reason: "invalid_structured_rubric", rubric_review_draft: { status: "needs_review", fields: [
          { path: "part_rubric.parts[0].steps[0].criterion", value: zh ? "建立等式" : "Establish the equation" },
          { path: "part_rubric.parts[0].steps[0].total_pts", value: 3 },
        ], invalid_fields: ["part_rubric.parts[0].steps[1].total_pts"],
        missing_fields: ["part_rubric.parts[0].steps[1].total_pts"] } } }],
    };
    const task = { task_id: "review-recovery", name: zh ? "评分标准复核" : "Rubric review", status: "problems_ready",
      question_recognition_provider_id: "old-model", workflow_revision: 1, problem_data: { q1: question }, student_data: {}, problem_count: 1, student_count: 0,
      created_at: 1, updated_at: 1, kb_docs: {} };
    let code = "provider_auth_failed", saves = 0, confirmations = 0;
    await page.route(`${backend}/**`, async route => {
      const request = route.request(), path = new URL(request.url()).pathname;
      if (request.method() === "OPTIONS") return route.fulfill({ status: 204, headers: {
        "Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "*", "Access-Control-Allow-Methods": "*" } });
      const json = (value: unknown) => route.fulfill({ json: value });
      if (path === "/auth/me") return json({ id: "teacher", username: "Teacher", role: "teacher", is_active: true });
      if (path === "/auth/activity") return json({ token: "synthetic-review-token" });
      if (path.endsWith("/question-preparation/provider") && request.method() === "PUT") {
        expect(request.postDataJSON().expected_workflow_revision).toBe(task.workflow_revision);
        task.question_recognition_provider_id = request.postDataJSON().provider_id;
        task.workflow_revision++;
        return json({ question_recognition_provider_id: task.question_recognition_provider_id, workflow_revision: task.workflow_revision });
      }
      if (path.endsWith("/problems/q1") && request.method() === "PUT") {
        if (request.postDataJSON().review_status === "confirmed") {
          confirmations++;
          question.review_status = "confirmed";
          question.max_score_review_status = "confirmed";
          question.preparation_issues = [];
          task.workflow_revision++;
          return json({ problem: question, workflow_revision: task.workflow_revision });
        }
        saves++;
        expect(request.postDataJSON()).not.toHaveProperty("rubric_provider_id");
        if (task.question_recognition_provider_id === "retry-model") {
          expect(request.postDataJSON().expected_workflow_revision).toBe(task.workflow_revision);
          question.criterion = request.postDataJSON().criterion;
          question.review_status = "edited";
          question.max_score_review_status = "confirmed";
          question.preparation_issues = [];
          task.workflow_revision++;
          return json({ problem: question, workflow_revision: task.workflow_revision });
        }
        return route.fulfill({ status: 422, json: { error: { code, message: "private diagnostic" } } });
      }
      if (path === "/experts/quota") return json({ resets_at: "2026-11-19T00:00:00Z", shared_pool_enabled: false,
        shared: { requests: 0, request_limit: 100, estimated_input_tokens: 0, estimated_token_limit: 100000 },
        history: { requests: 0, request_limit: 100 } });
      if (path === "/experts/connections") return json([]);
      if (path.startsWith("/experts")) return json([{ provider_id: "retry-model", provider_type: "openai", model: "New model", enabled: true, max_concurrent: 1, rpm: 10 }]);
      if (path === "/tasks/review-recovery") return json(task);
      if (path.endsWith("/source-files")) return json({ task_id: task.task_id, workflow_revision: 1, problem_source: null, submission_sources: {} });
      return json([]);
    });
    await page.goto("/tasks/review-recovery/questions/q1/content");
    expect(await page.title()).not.toBe("");
    const card = page.locator('[data-question-id="q1"]');
    await expect(card).toBeVisible();
    const missingPoints = card.getByText(zh ? "请补填小问 1 · 评分项 2 · 分值。"
      : "Enter Part 1 · Scoring item 2 · Points.");
    await expect(missingPoints).toBeVisible();
    await expect(card.getByRole("complementary", { name: zh ? "待核对的评分项" : "Scoring details to review" })).toHaveCount(0);
    const scoring = card.locator("section").filter({ has: page.getByRole("heading", { name: zh ? "本题满分与评分标准" : "Maximum Score and Rubric", exact: true }) });
    const draftItem = zh ? "建立等式（3 分）" : "Establish the equation (3 pts)";
    await expect(scoring.getByRole("heading", { name: zh ? "解析草稿（待核对）" : "Parsed draft (needs review)" })).toBeVisible();
    await expect(scoring).toContainText(draftItem);
    const original = scoring.getByRole("button", { name: zh ? "查看评分标准原文" : "View original rubric" });
    if (recovered) {
      await expect(original).toHaveCount(0);
    } else {
      await expect(original).toHaveAttribute("aria-expanded", "false");
      await original.click();
      await expect(scoring.getByText(criterion, { exact: true })).toBeVisible();
    }
    const confirm = card.getByRole("button", { name: zh ? "第 1 题 · 待确认" : "Question 1 · Confirm review" });
    await expect(confirm).toHaveClass(/border-red-200/);
    await confirm.click();
    await expect(page.getByRole("alertdialog")).toBeVisible();
    expect(saves).toBe(0);
    await page.keyboard.press("Escape");
    await expect(page.getByRole("alertdialog")).toHaveCount(0);
    await page.evaluate(() => window.scrollTo(0, 0));
    await page.screenshot({ path: testInfo.outputPath("rubric-review-after.png"), fullPage: true });
    await card.getByRole("button", { name: zh ? "修改第 1 题满分与评分标准" : "Edit score and rubric for question 1" }).click();
    const input = card.getByRole("textbox", { name: zh ? "第 1 题评分标准" : "Rubric for question 1" });
    await expect(input).toHaveValue(`- ${draftItem}`);
    const corrected = zh ? "列式3分，计算结果7分。" : "Equation: 3 points. Result: 7 points.";
    await input.fill(corrected);
    // Leaving for model management uses the same durable draft protection.
    await page.getByRole("link", { name: zh ? "管理模型" : "Manage models" }).click();
    await page.getByRole("alertdialog").getByRole("button", { name: zh ? "暂存并离开" : "Save draft and leave", exact: true }).click();
    await expect(page).toHaveURL(/settings\/byok/);
    await page.goBack();
    await expect(input).toHaveValue(corrected);
    const save = card.getByRole("button", { name: zh ? "保存" : "Save", exact: true });
    await save.click();
    await expect(page.getByRole("alertdialog")).toContainText(zh
      ? "请在「模型与 BYOK」检查模型密钥和调用权限"
      : "Check the model's API key and permissions in Models & BYOK");
    await expect(input).toHaveValue(corrected);
    await page.keyboard.press("Escape");
    code = "invalid_structured_rubric";
    await save.click();
    await expect(scoring.getByRole("alert")).toContainText(zh
      ? "模型未能整理出可用的评分规则"
      : "The model could not turn this into usable scoring rules");
    await expect(input).toHaveValue(corrected);
    code = "provider_quota_exceeded";
    await save.click();
    await expect(page.getByRole("alertdialog")).toContainText(zh ? "请更换可用模型，或等模型额度恢复" : "Choose another available model");
    await expect(input).toHaveValue(corrected);
    expect(saves).toBe(3);
    await expect(page.getByText("private diagnostic")).toHaveCount(0);
    await expect(page.locator("vite-error-overlay")).toHaveCount(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    await page.evaluate(() => window.scrollTo(0, 0));
    await page.screenshot({ path: testInfo.outputPath("rubric-save-guidance-after.png"), fullPage: true });
    await page.getByRole("alertdialog").getByRole("button", { name: zh ? "更换模型" : "Change model" }).click();
    const picker = page.locator("#question-preparation-model");
    await expect(picker).toBeFocused();
    await expect(picker).toHaveValue("old-model");
    await picker.selectOption("retry-model");
    await page.locator("#question-model-control").getByRole("button", { name: zh ? "保存" : "Save", exact: true }).click();
    await expect(picker).toHaveValue("retry-model");
    await save.click();
    await expect(input).toHaveCount(0);
    await expect(card.getByRole("complementary")).toHaveCount(0);
    expect(saves).toBe(4);
    expect(question.criterion).toBe(corrected);
    await expect(card.getByRole("button", { name: zh ? "第 1 题 · 已处理" : "Question 1 · Resolved" })).toBeDisabled();
    await page.getByRole("button", { name: zh ? "进入上传作答" : "Continue to Upload Submissions", exact: true }).click();
    await expect(page).toHaveURL(/submissions\/upload$/);
    expect(confirmations).toBe(0);
    expect(saves).toBe(4);
    expect(errors).toEqual([]);
  });
}

for (const width of [1280, 390]) {
  test(`uncertain complete rubric stays editable with a yellow review suggestion (${width}px)`, async ({ page }, testInfo) => {
    await page.setViewportSize({ width, height: 900 });
    await page.addInitScript(() => {
      localStorage.setItem("smartai_token", "synthetic-rubric-token");
      localStorage.setItem("smartai_locale", "zh-CN");
    });
    const errors: string[] = [];
    page.on("pageerror", error => errors.push(error.message));
    const question = { q_id: "q1", number: "1", type: "推理题", max_score: 10,
      stem: "证明两个奇数之和为偶数。", reference_answer: "写成2m+1和2n+1，相加得2(m+n+1)。",
      criterion: "分别将两个奇数写成2m+1和2n+1（4分）。求和化为2(m+n+1)，利用m+n+1为整数得出偶数结论（6分）。",
      review_status: "needs_review", max_score_review_status: "needs_review", preparation_issues: [{ issue_id: "uncertain", field: "rubric",
        code: "math_rubric_advisory", severity: "warning", status: "open",
        details: { reason: "teacher_rule_interpretation", message: "评分标准置信度较低，请核对评分依据与配分。" } }],
    };
    const task = { task_id: "uncertain-rubric", name: "评分标准复核", status: "problems_ready", workflow_revision: 1,
      problem_data: { q1: question }, student_data: {}, problem_count: 1, student_count: 0,
      created_at: 1, updated_at: 1, kb_docs: {} };
    let confirms = 0;
    await page.route(`${backend}/**`, async route => {
      const path = new URL(route.request().url()).pathname;
      if (route.request().method() === "OPTIONS") return route.fulfill({ status: 204, headers: {
        "Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "*", "Access-Control-Allow-Methods": "*" } });
      const json = (value: unknown) => route.fulfill({ json: value });
      if (path === "/auth/me") return json({ id: "teacher", username: "Teacher", role: "teacher", is_active: true });
      if (path === "/auth/activity") return json({ token: "synthetic-rubric-token" });
      if (path.endsWith("/problems/q1") && route.request().method() === "PUT") {
        expect(route.request().postDataJSON().review_status).toBe("confirmed");
        confirms++;
        question.review_status = "confirmed";
        question.max_score_review_status = "confirmed";
        question.preparation_issues = [];
        task.workflow_revision++;
        return json({ problem: question, workflow_revision: task.workflow_revision });
      }
      if (path === "/tasks/uncertain-rubric") return json(task);
      if (path.endsWith("/source-files")) return json({ task_id: task.task_id, workflow_revision: 1, problem_source: null, submission_sources: {} });
      return json([]);
    });
    await page.goto("/tasks/uncertain-rubric/questions/q1/content");
    const card = page.locator('[data-question-id="q1"]');
    await expect(card).toContainText(question.criterion);
    await expect(card.locator('[data-review-issue-notes] .text-amber-700')).toContainText("评分标准置信度较低");
    await expect(card.getByRole("complementary", { name: "待核对的评分项" })).toHaveCount(0);
    const confirm = card.getByRole("button", { name: "第 1 题 · 待确认" });
    await expect(confirm).not.toHaveClass(/border-red-200/);
    await page.screenshot({ path: testInfo.outputPath("rubric-yellow-review.png"), fullPage: true });
    await confirm.click();
    await expect(card).not.toContainText("评分标准置信度较低");
    await expect(card.getByRole("button", { name: "第 1 题 · 已确认" })).toBeVisible();
    expect(confirms).toBe(1);
    expect(errors).toEqual([]);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  });
}
