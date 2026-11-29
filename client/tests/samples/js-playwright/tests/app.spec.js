// @ts-check
// The Playwright sample: each test's outcome is its design (client/tests/test_js_adapter.py reads the runs).
const { test, expect } = require("@playwright/test");

test("shows the heading", async ({ page }) => {
  await page.goto("/");
  await expect(page.locator("h1")).toHaveText("Hello");
});

test("has another title", async ({ page }) => {
  await page.goto("/");
  await expect(page, "e2e-title").toHaveTitle("Not the title", { timeout: 1000 });
});

test("is skipped", async () => {
  test.skip(true, "not today");
});

test("is flaky", async ({ request }, testInfo) => {
  // the server answers "not yet" to the first call of each project: this test fails, then passes on its retry
  const text = await (await request.get("/flaky?project=" + testInfo.project.name)).text();
  expect(text, "e2e-flaky").toBe("ready");
});

test.fixme("is fixme", async () => {});

test("fits wide", async ({ page }) => {
  // passes in the chromium project, fails on every attempt in the narrow one
  expect(page.viewportSize()?.width, "e2e-width").toBeGreaterThan(500);
});

test.describe("group", () => {
  test("clicks the button", async ({ page }) => {
    await page.goto("/");
    await expect(page.getByRole("button", { name: "Go" })).toBeVisible();
  });
});

test.describe("hooked", () => {
  test.beforeEach(async () => {
    throw new Error("e2e-hook");
  });

  test("first", async () => {});

  test("second", async () => {});
});

// long enough to watch the run's live status
test("waits", async () => {
  await new Promise((resolve) => setTimeout(resolve, 5000));
});
