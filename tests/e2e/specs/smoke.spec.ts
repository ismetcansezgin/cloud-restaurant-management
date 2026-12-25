import { expect, test } from "@playwright/test";
import { E2E_LIVE_STACK_ENABLED } from "../fixtures/env.js";

test("login page renders staff sign-in form cleanly with zero horizontal overflow", async ({
  page,
}) => {
  await page.goto("/login");

  await expect(
    page.getByRole("heading", { name: "Staff Sign-In" }),
  ).toBeVisible();
  await expect(page.locator("#tenant-preset")).toBeVisible();
  await expect(page.locator("#email")).toBeVisible();
  await expect(page.locator("#password")).toBeVisible();
  await expect(page.getByRole("button", { name: "Sign In" })).toBeVisible();

  const metrics = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth,
    innerWidth: window.innerWidth,
  }));
  expect(metrics.scrollWidth).toBeLessThanOrEqual(metrics.innerWidth);
});

test("customer QR demo menu renders categories, dishes, and opens cart drawer without overflow", async ({
  page,
}) => {
  await page.goto("/qr/demo-token");

  await expect(page.locator('[role="tablist"]')).toBeVisible();
  const menuItems = page.locator('[role="list"] article');
  await expect(menuItems.first()).toBeVisible();

  await page.getByRole("button", { name: "View Cart" }).click();
  const dialog = page.locator('[role="dialog"]');
  await expect(dialog).toBeVisible();
  await expect(dialog.getByText("Your Order Cart")).toBeVisible();

  await page.getByRole("button", { name: "Close cart drawer" }).click();
  await expect(dialog).toBeHidden();

  const metrics = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth,
    innerWidth: window.innerWidth,
  }));
  expect(metrics.scrollWidth).toBeLessThanOrEqual(metrics.innerWidth);
});

test("unauthenticated deep links to staff portals redirect cleanly to /login", async ({
  page,
}) => {
  for (const route of ["/waiter", "/kds", "/cashier", "/manager"]) {
    await page.goto(route);
    await expect(page).toHaveURL(/\/login$/);
    await expect(page.locator("form")).toBeVisible();
  }
});

test("live gateway /healthz returns 200 OK", async ({ request }) => {
  test.skip(
    !E2E_LIVE_STACK_ENABLED,
    "Set E2E_LIVE_STACK=true or LIVE_TLS_BASE_URL to probe live gateway /healthz",
  );

  const response = await request.get("/healthz");
  expect(response.status()).toBe(200);
});
