import { expect, test } from "@playwright/test";

const backend = process.env.SMARTAI_E2E_BACKEND_URL ?? "http://127.0.0.1:8000";

// Each case owns its page routes, mutable fixtures and screenshot paths.
test.describe.configure({ mode: "parallel" });

for (const mode of ["individual", "overview-all", "detail-all", "advisory", "math-advisory"]) for (const locale of ["zh-CN", "en-US"]) {
  test(`${mode} ${locale}: confirmation, live results and queue stay consistent`, async ({ page }, testInfo) => {
    const zh = locale === "zh-CN", taskId = "asg_review_status";
    const errors: string[] = [];
    const writes: string[] = [];
    let reportGenerationRequested = false, reportsGenerated = false;
    let reportDirty = false;
    let reportVersions: number[] = [];
    page.on("pageerror", error => errors.push(error.message));
    page.on("console", message => { if (message.type() === "error") errors.push(message.text()); });
    await page.setViewportSize(zh ? { width: 1440, height: 1000 } : { width: 390, height: 844 });
    await page.addInitScript(locale => {
      localStorage.setItem("smartai_locale", locale);
      localStorage.setItem("smartai_token", "synthetic-teacher-token");
    }, locale);
    const sharedRule = zh ? "本轮统一按首次错误扣分，后续正确推导保留过程分。\n方法正确得 3 分；完成关键推导时至少得 2 分。" : "Deduct for the first error; credit correct subsequent reasoning.\nAward 3 points for the correct method; at least 2 points when the key derivation is complete.";
    const problem_data = Object.fromEntries([1, 2, 3, 4].map(n => [`q${n}`, {
      q_id: `q${n}`, number: String(n), type: "calculation", stem: `Synthetic question ${n}.`, criterion: "Reasoning rubric.", max_score: 10,
      review_status: mode === "math-advisory" && n === 1 ? "needs_review" : "confirmed", max_score_review_status: "confirmed",
      preparation_issues: mode === "math-advisory" && n === 1 ? [{
        issue_id: "shared-plan", field: "rubric", code: "math_rubric_advisory", severity: "warning", status: "open",
        details: { message: sharedRule },
      }] : [],
    }]));
    const student_data = { S1: { stu_id: "S1", stu_name: "Example", identity_status: "matched", stu_ans: [1, 2, 3, 4].map(n => ({ q_id: `q${n}`, content: "Synthetic answer.", review_status: "confirmed", flag: [] })) } };
    const corrections = [6, 8, 4, 10].map((score, i) => ({ q_id: `q${i + 1}`, score, provisional_score: score, max_score: 10,
      confidence: i === 0 || i === 2 ? (mode.endsWith("advisory") ? .95 : .2) : i === 1 ? .5 : .95, comment: "Original explanation.", steps: [], requires_human_review: i === 0 || i === 2,
      review_reasons: i === 0 || i === 2 ? [mode === "math-advisory" ? "math_scoring_uncertainty" : "high_indecisiveness"] : [], initial_review_reasons: [] as string[],
      review_status: "pending", teacher_score: null as number | null, teacher_comment: "",
      expert_results: (mode === "math-advisory" ? [score, score] : i === 0 ? [10, 6] : i === 2 ? [0, 8] : [score, score]).map((value, index) => ({ provider: `expert-${index}`, score: i === 1 && index === 1 ? 0 : value,
        max_score: 10, confidence: .95, comment: "Evidence.", steps: [], error_kind: i === 1 && index === 1 ? "general" : null })) }));
    const task = { task_id: taskId, owner_id: "teacher", name: "Review consistency", status: "graded", workflow_revision: 1,
      final_result_version: 0, problem_data, student_data, problem_count: 4, student_count: 1, created_at: 1, updated_at: 1, kb_docs: {} };
    const finalization = () => ({ task_id: taskId, task_status: task.status, workflow_revision: task.workflow_revision, final_result_version: task.final_result_version,
      final_result_dirty: reportDirty, analysis_status: reportDirty ? "stale" : reportsGenerated ? "ready" : "not_generated", remaining_review_count: 0, required_review_count: 0,
      confirmed_required_count: 0, remaining_reviews: [], ready_for_confirmation: true });
    const artifacts = () => ({ task_id: taskId, current_result_version: task.final_result_version, analysis_status: reportsGenerated ? "ready" : "not_generated",
      versions: reportVersions.map(version => ({ version, current: version === task.final_result_version,
        status: version !== task.final_result_version ? "historical" : reportDirty ? "stale" : "ready", generated_at: 1_700_000_000 + version,
        bundle_filename: `${task.name}_2023-11-14_v${version}_reports.zip`,
        files: [{ artifact_id: "grades_csv", title: "成绩 CSV", title_en: "Grades CSV", filename: `${task.name}_2023-11-14_v${version}_grades.csv`, size_bytes: 12 }] })) });
    await page.route(`${backend}/**`, async route => {
      const request = route.request(), path = new URL(request.url()).pathname;
      const json = (value: unknown) => route.fulfill({ json: value });
      if (request.method() === "OPTIONS") return route.fulfill({ status: 204, headers: { "Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "*", "Access-Control-Allow-Methods": "*" } });
      if (path === "/auth/me") return json({ id: "teacher", username: "Synthetic teacher", role: "teacher", is_active: true, auth_scope: "user" });
      if (path === "/auth/activity") return json({ token: "synthetic-teacher-token" });
      if (request.method() !== "GET") {
        writes.push(path);
        if (path.endsWith("/problems/q1")) {
          const input = request.postDataJSON();
          expect(input.review_status).toBe("confirmed");
          expect(input.expected_workflow_revision).toBe(task.workflow_revision);
          Object.assign(problem_data.q1, { review_status: "confirmed", preparation_issues: [] });
          task.workflow_revision += 1;
          return json({ status: "ok", q_id: "q1", problem: problem_data.q1, workflow_revision: task.workflow_revision });
        }
        if (path.endsWith("/artifacts/generate")) {
          expect(reportGenerationRequested).toBe(true);
          expect(request.postDataJSON().expected_workflow_revision).toBe(task.workflow_revision);
          task.workflow_revision += 1; task.final_result_version += 1; task.status = "finalized";
          reportDirty = false; reportsGenerated = true;
          reportVersions.unshift(task.final_result_version);
          return json({ ...finalization(), status: "ok", unchanged: false, artifacts: artifacts() });
        }
        if (request.method() === "DELETE" && path.endsWith("/artifacts/1")) {
          reportVersions = reportVersions.filter(version => version !== 1);
          return json(artifacts());
        }
        expect(path).toMatch(/\/reviews\/S1\/q[1-4]$/);
        const input = request.postDataJSON();
        expect(input.expected_workflow_revision).toBe(task.workflow_revision);
        expect(input.confirm).toBe(input.teacher_score !== 9);
        const correction = corrections.find(c => path.endsWith(`/${c.q_id}`))!;
        const unchanged = correction.score === input.teacher_score;
        Object.assign(correction, { teacher_score: input.teacher_score, score: input.teacher_score, teacher_comment: input.teacher_comment,
          review_status: input.confirm ? "confirmed" : "edited", requires_human_review: false, initial_review_reasons: correction.review_reasons, review_reasons: [] });
        task.workflow_revision += 1;
        return json({ status: "ok", unchanged, student_id: "S1", q_id: correction.q_id, correction, workflow_revision: task.workflow_revision });
      }
      if (path.startsWith("/experts") || path === "/tags/") return json([]);
      if (path === `/tasks/${taskId}`) return json(task);
      if (path === `/tasks/${taskId}/source-files`) return json({ task_id: taskId, workflow_revision: task.workflow_revision, problem_source: null, submission_sources: {} });
      if (path.endsWith("/result")) return json({ task_id: taskId, problem_data, student_data, results: [{ student_id: "S1", student_name: "Example", corrections }], timestamp: 1 });
      if (path.endsWith("/teacher_comments")) return json({ comments: {} });
      if (path.endsWith("/finalization")) return json(finalization());
      if (path.endsWith("/artifacts")) return json(artifacts());
      if (path.endsWith("/artifacts/1/bundle")) return route.fulfill({ body: "saved report v1", contentType: "application/zip" });
      throw new Error(`Unexpected request ${request.method()} ${path}`);
    });
    const root = `/tasks/${taskId}`;
    if (mode === "math-advisory") {
      await page.goto(`${root}/questions`);
      const questionQueue = page.getByRole("region", { name: zh ? "待复核队列" : "Review queue" });
      await expect(questionQueue).toContainText(zh ? "本题评分标准有待核对的内容。" : "Some rubric details need review.");
      await expect(questionQueue).not.toContainText(sharedRule);
      await expect(questionQueue.getByRole("link")).toHaveCount(1);
      await expect(questionQueue.getByRole("tab", { name: zh ? "建议处理 (1)" : "Suggested review (1)", exact: true })).toBeVisible();
      await questionQueue.getByRole("link").click();
      const question = page.locator('[data-question-id="q1"]');
      const guidance = question.getByRole("note").filter({ hasText: sharedRule });
      await expect(guidance.getByRole("heading", { name: zh ? "评分标准待核对" : "Rubric details to review" })).toBeVisible();
      await expect(guidance.locator("p")).toBeVisible();
      expect(await guidance.locator("p").textContent()).toBe(sharedRule);
      await expect(question.locator("details")).toHaveCount(0);
      await expect(page.locator('[data-question-id="q2"]').getByText(sharedRule)).toHaveCount(0);
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
      await page.screenshot({ path: testInfo.outputPath("question-scoring-guidance.png"), fullPage: true });
      expect(writes).toEqual([]);
      await question.getByRole("button", { name: zh ? /第 1 题.*待确认/ : /Question 1.*Confirm review/ }).click();
      await expect(guidance).toHaveCount(0);
      await page.goto(`${root}/questions`);
      await expect(questionQueue.getByRole("link")).toHaveCount(0);
      expect(writes).toEqual([`/tasks/${taskId}/problems/q1`]);
    }
    // Partial experts and disagreement are suggestions; valid results remain accessible.
    await page.goto(`${root}/review`);
    const queue = page.getByRole("region", { name: zh ? "待复核队列" : "Review queue" });
    await expect(queue.getByRole("link")).toHaveCount(3);
    await expect(queue.getByRole("link", { name: /Q2/ })).toHaveCount(1);
    await expect(queue.getByRole("link", { name: /Q4/ })).toHaveCount(0);
    if (mode === "math-advisory") {
      await expect(queue).toContainText(zh ? "评分依据仍有疑点，建议核对" : "Scoring evidence needs checking");
      await page.getByRole("button", { name: zh ? "查看结果分析" : "View Results & Analysis", exact: true }).click();
      await expect(page).toHaveURL(`${root}/results`);
      expect(writes).toEqual([`/tasks/${taskId}/problems/q1`]);
    }
    if (mode === "advisory") {
      await expect(queue).toContainText(zh ? "建议处理" : "Suggested review");
      await page.screenshot({ path: testInfo.outputPath("optional-review-queue.png"), fullPage: true });
      await page.getByRole("button", { name: zh ? "查看结果分析" : "View Results & Analysis", exact: true }).click();
      await expect(page).toHaveURL(`${root}/results`);
      for (const suffix of ["", "/questions/q1", "/students/S1", "/visualizations", "/reports"]) {
        await page.goto(`${root}/results${suffix}`);
        const reminder = page.getByRole("link", { name: zh ? /专家评分差异较大.*不影响查看/ : /large differences in expert scores.*optional/ });
        await expect(reminder).toBeVisible();
        await expect(reminder).not.toContainText(/标准差|standard deviation|15%/);
        await expect(reminder).toHaveAttribute("href", `${root}/review`);
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
      }
      await page.screenshot({ path: testInfo.outputPath("optional-review-results.png"), fullPage: true });
      expect(writes).toEqual([]);
      await page.getByRole("link", { name: zh ? /专家评分差异较大.*不影响查看/ : /large differences in expert scores.*optional/ }).click();
      await expect(queue.getByRole("link")).toHaveCount(3);
    }
    await page.goto(`${root}/review${mode === "overview-all" ? "" : "/S1/q1"}`);
    if (mode === "individual" || mode.endsWith("advisory")) {
      for (const id of ["q1", "q2", "q3"]) {
        const card = page.locator(`[data-question-id="${id}"]`);
        if (mode === "math-advisory" && id !== "q2") {
          await expect(card).toContainText(zh ? "评分依据仍有疑点，建议核对" : "Scoring evidence needs checking");
        }
        await card.getByRole("button", { name: zh ? /待确认/ : /Confirm review/ }).click();
        if (id !== "q3") await expect(card.getByRole("button", { name: zh ? /已确认/ : /Confirmed/ })).toBeVisible();
        else await expect(page).toHaveURL(`${root}/review`);
      }
    } else {
      await page.getByRole("button", { name: zh ? "全部确认" : "Confirm all", exact: true }).click();
      await expect.poll(() => writes.length).toBe(mode === "overview-all" ? 3 : 4);
    }
    const reviewWrites = (mode === "individual" || mode.endsWith("advisory") ? 3 : mode === "overview-all" ? 3 : 4)
      + (mode === "math-advisory" ? 1 : 0);
    await page.getByRole("button", { name: zh ? "查看结果分析" : "View Results & Analysis", exact: true }).click();
    await expect(page).toHaveURL(`${root}/results`);
    expect(writes).toHaveLength(reviewWrites);
    for (const suffix of ["/reports", "", "/questions", "/questions/q1", "/students", "/students/S1", "/visualizations"]) {
      await page.goto(`${root}/results${suffix}`);
      await expect(page.getByRole("heading", { name: zh ? "学情分析与导出" : "Performance Analysis & Exports" })).toBeVisible();
      if (suffix === "/visualizations") await expect(page.locator('[data-chart-export="question-performance"]')).toBeVisible();
      if (suffix === "/reports") await expect(page.getByRole("button", { name: zh ? "生成本版文件" : "Generate files" })).toBeVisible();
      await expect(page.locator("main").last()).not.toContainText(/AI\s*(?:分|score)|未人工|教师未操作|not reviewed|no teacher action|Unconfirmed/);
      await expect(page.locator("main").last()).not.toContainText(/[1-9]\d* 项待|[1-9]\d* awaiting|[1-9]\d* 个专家分歧/);
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    }
    await page.screenshot({ path: testInfo.outputPath("analysis-after-confirmation.png"), fullPage: true });
    await page.goto(`${root}/review`);
    await expect(page.getByRole("region", { name: zh ? "待复核队列" : "Review queue" })).toContainText(zh ? "当前没有待处理项" : "No pending items");
    // Changing a confirmed grade updates both statistics and charts without a release.
    await page.goto(`${root}/review/S1/q1`);
    const first = page.locator('[data-question-id="q1"]');
    await first.getByRole("textbox", { name: zh ? "Q1 最终得分" : "Q1 final score" }).fill("9");
    await first.getByRole("button", { name: zh ? "保存" : "Save", exact: true }).click();
    await expect(first.getByRole("button", { name: zh ? "保存" : "Save", exact: true })).toHaveCount(0);
    await expect(page).toHaveURL(`${root}/review/S1/q1`);
    await page.getByRole("button", { name: zh ? "查看结果分析" : "View Results & Analysis", exact: true }).click();
    await page.goto(`${root}/results/visualizations`);
    await expect(page.locator('[data-chart-export="question-performance"]')).toBeVisible();
    await expect(page.locator("main").last()).toContainText("78%");
    expect(writes).toHaveLength(reviewWrites + 1);
    await page.goto(`${root}/results/reports`);
    reportGenerationRequested = true;
    await page.getByRole("button", { name: zh ? "生成本版文件" : "Generate files" }).click();
    await expect(page.getByRole("button", { name: zh ? "下载全部 ZIP" : "Download all ZIP" })).toBeVisible();
    expect(writes).toHaveLength(reviewWrites + 2);
    if (mode === "individual") expect(corrections[3].teacher_score).toBeNull();
    if (mode === "individual") {
      // A separately saved edit moves the generated report into history.
      reportDirty = true; task.workflow_revision += 1;
      const dialogs: string[] = [];
      page.on("dialog", dialog => { dialogs.push(dialog.message()); void dialog.accept(); });
      await page.reload();
      await expect(page.getByText(zh ? "最新报告尚未生成，请先生成再下载。" : "No latest report yet. Generate it before downloading.")).toBeVisible();
      await expect(page.getByRole("button", { name: zh ? "下载全部 ZIP" : "Download all ZIP" })).toHaveCount(0);
      const downloaded = page.waitForEvent("download");
      await page.getByRole("button", { name: zh ? "下载 ZIP" : "Download ZIP", exact: true }).click();
      expect((await downloaded).suggestedFilename()).toBe("Review consistency_2023-11-14_v1_reports.zip");
      expect(dialogs).toEqual([]);
      await page.getByRole("button", { name: zh ? "生成本版文件" : "Generate files" }).click();
      await expect(page.getByRole("button", { name: zh ? "下载全部 ZIP" : "Download all ZIP" })).toBeVisible();
      await expect(page.getByRole("button", { name: zh ? "下载 ZIP" : "Download ZIP", exact: true })).toBeVisible();
      await expect(page.locator("main").last()).not.toContainText(/过期|out of date|stale|regenerate report files/i);
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
      await page.screenshot({ path: testInfo.outputPath("latest-and-history.png"), fullPage: true });
      await page.getByRole("button", { name: zh ? "删除" : "Delete", exact: true }).click();
      await expect(page.getByText(zh ? "暂无历史报告。" : "No historical reports.")).toBeVisible();
      await expect(page.getByRole("button", { name: zh ? "下载全部 ZIP" : "Download all ZIP" })).toBeVisible();
      expect(dialogs).toHaveLength(1);
    }
    expect(errors).toEqual([]);
  });
}
