import { test, expect, type Page } from "@playwright/test";

const backend = process.env.SMARTAI_E2E_BACKEND_URL ?? "http://127.0.0.1:8000";

async function loginAs(
  page: Page,
  role: "teacher" | "student" | "admin",
  name: string,
  target = "/dashboard",
) {
  const token = `demo-${role}-${name}`;
  await page.goto("/login");
  await page.evaluate((t) => {
    window.localStorage.setItem("smartai_token", t);
    window.localStorage.setItem("smartai_locale", "en-US");
  }, token);
  await page.goto(target);
}

test("production router opens the role-scoped workspaces and keeps retired routes dormant", async ({ page }) => {
  await loginAs(page, "teacher", "e2e-teacher");
  await expect(page).toHaveURL(/\/dashboard$/);
  await expect(page.getByRole("heading", { name: "Workspace" })).toBeVisible({ timeout: 15000 });

  await loginAs(page, "student", "e2e-student", "/student");
  await expect(page).toHaveURL(/\/student/);
  await expect(
    page.getByRole("heading", { name: "My work" }),
  ).toBeVisible({ timeout: 15000 });

  await expect(page.getByLabel("Enter a submission code")).toBeVisible();

  await loginAs(page, "admin", "e2e-admin", "/admin");
  await expect(page).toHaveURL(/\/admin/);
  await expect(page.getByText("Page not found")).toBeVisible({ timeout: 15000 });

  await loginAs(page, "teacher", "e2e-teacher", "/teacher");
  await expect(page.getByText("Page not found")).toBeVisible({ timeout: 15000 });
  await page.goto("/teacher/courses");
  await expect(page.getByText("Page not found")).toBeVisible({ timeout: 15000 });
});

test("retired HTTP workflows cannot be reached through direct URLs", async ({ request }) => {
  const paths = [
    ["GET", "/courses/old/students"], ["POST", "/courses/old/enroll"],
    ["POST", "/assignments/old/publish"], ["POST", "/submissions/submit"],
    ["POST", "/grading-runs"], ["GET", "/results/assignment/old/me"],
    ["POST", "/prob_preview/"], ["POST", "/hw_preview/"], ["POST", "/ai_grading/"],
  ];
  for (const [method, path] of paths) {
    const response = await request.fetch(`${backend}${path}`, {
      method, headers: { Authorization: "Bearer demo-teacher-e2e-retired" }, data: {},
    });
    expect(response.status(), `${method} ${path}`).toBe(404);
  }
});

test("retired walkthrough files are absent from the served production bundle", async ({ request }) => {
  const appShell = await (await request.get("/")).text();
  const walkthrough = ["DEMO-001_typeset.pdf", "DEMO-002_handwritten.pdf", "DEMO-002_handwritten.png",
    "DEMO-003_mixed.pdf", "assignment_mixed_stem.pdf", "scan_004.pdf", "scan_004.png"];
  const replaced = [
    "live/DEMO-002_handwritten_raw.pdf", "live/DEMO-002_handwritten_raw.png",
    "live/DEMO-003_mixed_raw.pdf", "live/scan_004_raw.pdf",
    "live/scan_004_raw.png", "live/submissions_raw.zip",
  ];
  const retiredPaths = [
    ...walkthrough.map(name => `/frontier-demo/${name}`),
    ...walkthrough.map(name => `/test-fixtures/retired-frontier-demo/${name}`),
    ...replaced.map(name => `/frontier-demo/${name}`),
  ];
  for (const path of retiredPaths) {
    const response = await request.get(path);
    expect(response.headers()["content-type"] ?? "").not.toMatch(/application\/(?:pdf|zip|octet-stream)|image\//);
    // Vite preview falls back to index.html. Pages uses the directory's 404.html.
    // Neither host may return the retired bytes, including to unauthenticated visitors.
    if (response.ok()) {
      expect(await response.text(), path).toBe(appShell);
    } else {
      expect([404, 410], path).toContain(response.status());
    }
  }
  for (const directory of ["frontier-demo", "test-fixtures"]) {
    const fallback = await request.get(`/${directory}/404.html`);
    expect(await fallback.text()).toContain("<title>Page not found</title>");
  }
  const active = await request.get("/frontier-demo/live/question_source.pdf");
  expect(active.ok()).toBeTruthy();
  expect(active.headers()["content-type"]).toContain("application/pdf");
});
