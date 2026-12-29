import { readFileSync } from "node:fs";
import { createServer } from "node:http";
import { expect, test as base, type Page } from "@playwright/test";

type UploadReceiver = { url: string; requests: string[]; delayedGatewayTimeout?: Promise<void> };
const test = base.extend<{ uploadReceiver: UploadReceiver }>({
  uploadReceiver: async ({}, use) => {
    const requests: string[] = [];
    const receiver: UploadReceiver = { url: "", requests };
    // WebKit's intercepted postData omits file bytes. Read the actual multipart
    // upload locally so every browser verifies file preservation after restore.
    const server = createServer(async (request, response) => {
      response.setHeader("Access-Control-Allow-Origin", request.headers.origin ?? "*");
      response.setHeader("Access-Control-Allow-Credentials", "true");
      response.setHeader("Access-Control-Allow-Headers", request.headers["access-control-request-headers"] ?? "Authorization, Content-Type");
      response.setHeader("Access-Control-Allow-Methods", "POST, OPTIONS");
      if (request.method === "OPTIONS") { response.writeHead(204).end(); return; }
      const chunks: Buffer[] = [];
      for await (const chunk of request) chunks.push(Buffer.from(chunk));
      requests.push(Buffer.concat(chunks).toString());
      if (receiver.delayedGatewayTimeout) {
        await receiver.delayedGatewayTimeout;
        response.writeHead(504).end();
        return;
      }
      response.setHeader("Content-Type", "application/json");
      response.end(JSON.stringify({ status: "started", task_id: "roster-audit", job_id: "local-mock-job", workflow_revision: 2 }));
    });
    await new Promise<void>(resolve => server.listen(0, "127.0.0.1", resolve));
    const address = server.address();
    if (!address || typeof address === "string") throw new Error("Upload receiver did not bind");
    receiver.url = `http://127.0.0.1:${address.port}`;
    try { await use(receiver); }
    finally { await new Promise<void>((resolve, reject) => server.close(error => error ? reject(error) : resolve())); }
  },
});
test.use({ contextOptions: { reducedMotion: "reduce" } });

const backend = process.env.SMARTAI_E2E_BACKEND_URL ?? "http://127.0.0.1:8000";
const uploadPath = "/tasks/roster-audit/submissions/upload";
// Real file containers, used only against mocked APIs; these tests do not run OCR.
const pdf = { name: "S1_Alex.pdf", mimeType: "application/pdf", buffer: readFileSync("e2e/fixtures/single.pdf") };
const zip = { name: "answers.zip", mimeType: "application/zip", buffer: readFileSync("../../SmarTAI_test_case/SmarTAI_test_stu_hw1.zip") };
const roster = { name: "roster.csv", mimeType: "text/csv", buffer: Buffer.from("student_id,student_name\nS1,Alex Chen\n") };
const copy = {
  "en-US": {
    title: "Upload Student Submissions", roster: "Import Roster", manual_review: "Manual Review", filename: "Match IDs from filenames",
    start: "Start Submission Recognition", required: "No roster is selected. Choose a roster file first.",
    save: "Save draft", saved: /Draft saved ·/, deleteDraft: "Delete page draft",
  },
  "zh-CN": {
    title: "上传学生作答", roster: "导入名单", manual_review: "手动校正", filename: "按文件名识别学号",
    start: "开始识别作答", required: "尚未选择学生名单，请先选择名单文件。",
    save: "暂存", saved: /已暂存 ·/, deleteDraft: "删除本页草稿",
  },
} as const;

async function setup(page: Page, locale: keyof typeof copy, uploadReceiver: UploadReceiver, recoveryStatus?: "error" | "submissions_paused") {
  const { requests } = uploadReceiver;
  const errors: string[] = [];
  const alerts: string[] = [];
  page.on("dialog", async dialog => {
    if (dialog.type() === "alert") { alerts.push(dialog.message()); await dialog.accept(); }
  });
  const task = {
    task_id: "roster-audit", owner_id: "teacher", name: "Roster validation", status: recoveryStatus ?? "problems_ready",
    ...(recoveryStatus ? { parse_job_id: "prior-job", last_failed_job_id: "prior-job", pending_submission_file_name: "saved.pdf" } : {}),
    workflow_revision: 1, problem_count: 1, student_count: 0, created_at: 1, updated_at: 1, kb_docs: {}, student_data: {},
    problem_data: { q1: { q_id: "q1", number: "1", stem: "What is 4 + 4?", max_score: 10, criterion: "Eight", reference_answer: "8", review_status: "confirmed" } },
  };
  page.on("pageerror", error => errors.push(error.message));
  page.on("console", message => { if (message.type() === "error") errors.push(message.text()); });
  await page.addInitScript(value => {
    localStorage.setItem("smartai_token", "synthetic-teacher-token");
    localStorage.setItem("smartai_locale", value);
  }, locale);
  await page.route(`${backend}/**`, async route => {
    const request = route.request(), path = new URL(request.url()).pathname;
    const json = (value: unknown) => route.fulfill({ json: value });
    if (path === "/auth/me") return json({ id: "teacher", username: "Local teacher", role: "teacher", is_active: true, auth_scope: "user" });
    if (path === "/auth/activity") return json({ token: "synthetic-teacher-token" });
    if (path === "/experts/connections") return json([]);
    if (path.startsWith("/experts")) return json([{ provider_id: "test-provider", provider_type: "gemini", model: "synthetic", enabled: true, is_default: true, image_capability_status: "verified" }]);
    if (request.method() === "POST" && path === "/tasks/roster-audit/parse_submissions") {
      task.status = "parsing_submissions";
      return route.continue({ url: `${uploadReceiver.url}/parse_submissions` });
    }
    if (path === "/tasks/roster-audit/state") return json({ ...task, progress: { phase: "parsing", job_id: "local-mock-job", current_step: "recognition", total_steps: 2, completed_steps: 0, active: [], messages: [] } });
    if (path.endsWith("/input")) return json({ task_id: task.task_id, workflow_revision: 1, input: recoveryStatus ? {
      job_id: "prior-job", stored_file_id: "saved-pdf", filename: "saved.pdf", available: true,
      identity_mode: "filename", recognition_provider_id: "test-provider", roster_count: 0, roster_name: null,
    } : null });
    if (path.endsWith("/source-files")) return json({ task_id: task.task_id, workflow_revision: 1, problem_source: null, submission_sources: {} });
    if (path === "/tasks/roster-audit") return json(task);
    throw new Error(`Unexpected request ${request.method()} ${path}`);
  });
  await page.goto(uploadPath);
  if (!recoveryStatus) await page.getByRole("link", { name: locale === "zh-CN" ? /教师统一上传/ : /Teacher uploads/ }).click();
  await expect(page).toHaveTitle("SmarTAI");
  await expect(page.getByRole("heading", { name: copy[locale].title, exact: true })).toBeVisible();
  await expect(page.locator("#submission-recognition-provider")).toHaveValue("test-provider");
  return { requests, errors, alerts };
}

test("mobile start button shows upload, receipt wait and recovery without a second POST", async ({ page, uploadReceiver }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const { requests } = await setup(page, "zh-CN", uploadReceiver);
  let finishPost!: () => void, finishCheck!: () => void;
  uploadReceiver.delayedGatewayTimeout = new Promise(resolve => { finishPost = resolve; });
  const checking = new Promise<void>(resolve => { finishCheck = resolve; });
  await page.route("**/submission-recognition/input?check=*", async route => {
    await checking;
    const id = requests[0].match(/name="upload_id"\r\n\r\n([a-f0-9]{32})\r\n/)?.[1];
    await route.fulfill({ json: { task_id: "roster-audit", workflow_revision: 2,
      input: { job_id: "local-mock-job", upload_receipt: { id, revision: 1, done: false } } } });
  });
  const cdp = await page.context().newCDPSession(page);
  try {
    await page.locator('input[type="file"]').first().setInputFiles({
      name: "S1.txt", mimeType: "text/plain", buffer: Buffer.alloc(1024 * 1024, 65),
    });
    await cdp.send("Network.enable");
    await cdp.send("Network.emulateNetworkConditions", {
      offline: false, latency: 10, downloadThroughput: 10_000_000, uploadThroughput: 500_000,
    });
    await page.getByRole("button", { name: copy["zh-CN"].start }).click();
    await expect(page.getByRole("button", { name: /正在上传 \d+%/ })).toBeInViewport();
    await expect(page.getByRole("button", { name: /已发送，等待确认/ })).toBeInViewport();
    await expect.poll(() => requests.length).toBe(1);
    // Another tab rotates the shared access token while this POST awaits its reply.
    const other = await page.context().newPage();
    await other.route("**/rotate.html", route => route.fulfill({ contentType: "text/html", body: "" }));
    await other.goto(new URL("/rotate.html", page.url()).href);
    await other.evaluate(() => localStorage.setItem("smartai_token", "renewed-same-teacher"));
    await other.close();
    finishPost();
    await expect(page.getByRole("button", { name: /正在核对收件/ })).toBeInViewport();
    finishCheck();
    await expect(page).toHaveURL(/\/submissions\/progress$/);
    expect(requests).toHaveLength(1);
  } finally {
    finishPost();
    finishCheck();
    await cdp.detach();
  }
});

test("offline upload stays in the form until an explicit, verified retry", async ({ page, uploadReceiver }) => {
  await setup(page, "en-US", uploadReceiver);
  let posts = 0, checks = 0;
  await page.route("**/parse_submissions", route => {
    posts++;
    return route.abort("internetdisconnected");
  });
  await page.route("**/submission-recognition/input?check=*", route => {
    if (++checks === 1) return route.abort("internetdisconnected");
    return route.fulfill({ json: { task_id: "roster-audit", workflow_revision: 1, input: null } });
  });
  await page.locator('input[type="file"]').first().setInputFiles(pdf);
  // React Query normally pauses offline mutations and dispatches them on reconnect.
  await page.evaluate(() => window.dispatchEvent(new Event("offline")));
  await page.getByRole("button", { name: copy["en-US"].start }).click();
  const check = page.getByRole("button", { name: "Check receipt" });
  await expect(check).toBeEnabled();
  await expect(page.getByText(pdf.name, { exact: true })).toBeVisible();
  await page.evaluate(() => window.dispatchEvent(new Event("online")));
  await check.click();
  await expect(page.getByRole("button", { name: "Upload again" })).toBeEnabled();
  expect(posts).toBe(1);
  expect(checks).toBe(2);
});

for (const status of ["error", "submissions_paused"] as const) {
  test(`restored ${status} file requires a roster before full recognition`, async ({ page, uploadReceiver }, info) => {
    const { requests, errors, alerts } = await setup(page, "zh-CN", uploadReceiver, status);
    await expect(page.getByText("saved.pdf", { exact: true })).toBeVisible();
    await page.getByRole("radio", { name: copy["zh-CN"].roster, exact: true }).click();
    const start = page.getByRole("button", { name: "重新识别全部作答", exact: true });
    await start.click();
    await expect(page.locator("#submission-roster-required")).toHaveText(copy["zh-CN"].required);
    expect(alerts).toEqual([copy["zh-CN"].required]);
    await expect(page.locator('[aria-describedby="submission-roster-required"]')).toBeFocused();
    expect(requests).toHaveLength(0);
    await expect(page).toHaveURL(new RegExp(`${uploadPath}$`));
    await expect(page.getByText("saved.pdf", { exact: true })).toBeVisible();
    await page.evaluate(() => window.scrollTo({ top: 0, behavior: "instant" }));
    await page.screenshot({ path: info.outputPath("restored-file-roster-required.png"), fullPage: true, animations: "disabled" });

    await page.locator('input[type="file"]').nth(1).setInputFiles(roster);
    await expect(page.locator("#submission-roster-required")).toHaveCount(0);
    await start.click();
    await expect(page).toHaveURL(/\/tasks\/roster-audit\/submissions\/progress$/);
    expect(requests).toHaveLength(1);
    expect(requests[0]).toContain('name="stored_file_id"\r\n\r\nsaved-pdf\r\n');
    expect(requests[0]).toContain('name="identity_mode"\r\n\r\nroster\r\n');
    expect(requests[0]).toContain('name="roster_file"; filename="roster.csv"');
    expect(requests[0]).toContain(roster.buffer.toString());
    expect(errors).toEqual([]);
  });
}

for (const locale of ["en-US", "zh-CN"] as const) {
  test(`${locale}: resetting the draft clears roster validation without bypassing the next submission`, async ({ page, uploadReceiver }, info) => {
    const text = copy[locale];
    const { requests, errors } = await setup(page, locale, uploadReceiver);
    await page.locator('input[type="file"]').first().setInputFiles(pdf);
    await page.getByRole("radio", { name: text.roster, exact: true }).click();
    const start = page.getByRole("button", { name: text.start, exact: true });
    await start.click();
    await expect(page.locator("#submission-roster-required")).toHaveText(text.required);
    page.once("dialog", dialog => dialog.dismiss());
    await page.getByRole("button", { name: text.deleteDraft, exact: true }).click();
    await expect(page.locator("#submission-roster-required")).toBeVisible();
    await expect(page.getByText(pdf.name, { exact: true })).toBeVisible();
    page.once("dialog", dialog => dialog.accept());
    await page.getByRole("button", { name: text.deleteDraft, exact: true }).click();
    await expect(page.getByRole("radio", { name: text.filename, exact: true })).toHaveAttribute("aria-checked", "true");
    await expect(page.locator("#submission-roster-required")).toHaveCount(0);
    await expect(page.locator('[role="alert"]')).toHaveCount(0);
    await page.evaluate(() => window.scrollTo({ top: 0, behavior: "instant" }));
    await page.screenshot({ path: info.outputPath("draft-reset.png"), fullPage: true, animations: "disabled" });
    await expect(page.getByText(pdf.name, { exact: true })).toHaveCount(0);
    expect(requests).toHaveLength(0);
    await start.click();
    await expect(page.locator("#submission-file-required")).toBeVisible();
    await page.locator('input[type="file"]').first().setInputFiles(pdf);
    await page.getByRole("radio", { name: text.roster, exact: true }).click();
    await start.click();
    await expect(page.locator("#submission-roster-required")).toHaveText(text.required);
    expect(requests).toHaveLength(0);
    await page.locator('input[type="file"]').nth(1).setInputFiles(roster);
    await expect(page.locator("#submission-roster-required")).toHaveCount(0);
    await start.click();
    await expect(page).toHaveURL(/\/tasks\/roster-audit\/submissions\/progress$/);
    expect(requests).toHaveLength(1);
    expect(requests[0]).toContain('name="roster_file"; filename="roster.csv"');
    expect(errors).toEqual([]);
  });

  for (const mode of ["manual_review", "filename"] as const) {
    test(`${locale}: roster error clears on ${mode} and is revalidated after switching back`, async ({ page, uploadReceiver }, info) => {
      const text = copy[locale];
      const { requests, errors, alerts } = await setup(page, locale, uploadReceiver);
      const file = mode === "manual_review" ? pdf : zip;
      await page.locator('input[type="file"]').first().setInputFiles(file);
      const chooseMode = (value: "roster" | typeof mode) => page.getByRole("radio", { name: text[value], exact: true }).click();
      const start = page.getByRole("button", { name: text.start, exact: true });
      const error = page.locator("#submission-roster-required");
      await chooseMode("roster");
      await start.click();
      await expect(error).toHaveText(text.required);
      expect(alerts).toEqual([text.required]);
      await expect(page.locator('[aria-describedby="submission-roster-required"]')).toBeFocused();
      expect(requests).toHaveLength(0);
      await chooseMode(mode);
      await expect(page.getByRole("radio", { name: text[mode], exact: true })).toHaveAttribute("aria-checked", "true");
      await expect(error).toHaveCount(0);
      await expect(page.getByText(text.required, { exact: true })).toHaveCount(0);
      await expect(page.locator('[aria-describedby="submission-roster-required"]')).toHaveCount(0);
      await expect(page.getByText(file.name, { exact: true })).toBeVisible();
      await expect(page.locator("#submission-recognition-provider")).toHaveValue("test-provider");
      await page.evaluate(() => window.scrollTo({ top: 0, behavior: "instant" }));
      await page.screenshot({ path: info.outputPath("roster-error-cleared.png"), fullPage: true, animations: "disabled" });
      await chooseMode("roster");
      await expect(error).toHaveCount(0);
      await start.click();
      await expect(error).toHaveText(text.required);
      expect(requests).toHaveLength(0);

      // Persist the selected file/mode, but not transient validation errors.
      await chooseMode(mode);
      await page.getByRole("button", { name: text.save, exact: true }).click();
      await expect(page.getByText(text.saved)).toBeVisible();
      await page.reload();
      await expect(page.getByText(file.name, { exact: true })).toBeVisible();
      await expect(page.getByRole("radio", { name: text[mode], exact: true })).toHaveAttribute("aria-checked", "true");
      await expect(error).toHaveCount(0);
      await chooseMode("roster");
      await start.click();
      await expect(error).toHaveText(text.required);
      expect(requests).toHaveLength(0);
      await chooseMode(mode);
      await start.click();
      await expect(page).toHaveURL(/\/tasks\/roster-audit\/submissions\/progress$/);
      expect(requests).toHaveLength(1);
      expect(requests[0]).toContain(`name="identity_mode"\r\n\r\n${mode}\r\n`);
      expect(requests[0]).toContain(`filename="${file.name}"`);
      expect(requests[0]).not.toContain('name="roster_file"');
      await expect(page.locator("vite-error-overlay")).toHaveCount(0);
      expect(errors).toEqual([]);
    });
  }
}

for (const mode of ["roster", "filename", "manual_review"] as const) {
  test(`saved roster is retained across mode switches and sent only for ${mode}`, async ({ page, uploadReceiver }) => {
    const text = copy["en-US"];
    const { requests, errors } = await setup(page, "en-US", uploadReceiver);
    await page.locator('input[type="file"]').first().setInputFiles(pdf);
    await page.getByRole("radio", { name: text.roster, exact: true }).click();
    await page.locator('input[type="file"]').nth(1).setInputFiles(roster);
    await page.getByRole("radio", { name: text.manual_review, exact: true }).click();
    await page.getByRole("button", { name: text.save, exact: true }).click();
    await expect(page.getByText(text.saved)).toBeVisible();
    await page.reload();
    await expect(page.getByRole("radio", { name: text.manual_review, exact: true })).toHaveAttribute("aria-checked", "true");
    await page.getByRole("radio", { name: text.roster, exact: true }).click();
    await expect(page.getByText(roster.name, { exact: true })).toBeVisible();
    await expect(page.getByText(pdf.name, { exact: true })).toBeVisible();
    await page.getByRole("radio", { name: text[mode], exact: true }).click();
    await page.getByRole("button", { name: text.start, exact: true }).click();
    await expect(page).toHaveURL(/\/tasks\/roster-audit\/submissions\/progress$/);
    expect(requests).toHaveLength(1);
    expect(requests[0]).toContain(`name="identity_mode"\r\n\r\n${mode}\r\n`);
    expect(requests[0]).toContain(`filename="${pdf.name}"`);
    if (mode === "roster") {
      expect(requests[0]).toContain('name="roster_file"; filename="roster.csv"');
      expect(requests[0]).toContain(roster.buffer.toString());
    } else {
      expect(requests[0]).not.toContain('name="roster_file"');
      expect(requests[0]).not.toContain(roster.buffer.toString());
      expect(requests[0]).not.toContain('name="reuse_roster_from_job_id"');
    }
    expect(errors).toEqual([]);
  });
}
