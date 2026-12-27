import { defineConfig, devices } from "@playwright/test";

const baseURL =
  process.env.E2E_K8S_INGRESS_URL ||
  process.env.E2E_BASE_URL ||
  process.env.LIVE_TLS_BASE_URL ||
  "https://localhost";

const chromiumChannel = process.env.PLAYWRIGHT_CHANNEL?.trim() || undefined;

/**
 * Day 23 Playwright E2E configuration covering Desktop, Waiter Tablet,
 * Android Chrome, and iOS Safari viewports (`US-1..5`, `NFR-12`, `NFR-13`).
 */
export default defineConfig({
  testDir: "./specs",
  testMatch: /.*\.spec\.ts/,
  fullyParallel: false,
  forbidOnly: Boolean(process.env.CI),
  retries: process.env.CI ? 2 : 0,
  workers: process.env.CI ? 1 : undefined,
  timeout: 30_000,
  expect: {
    timeout: 10_000,
  },
  reporter: [
    ["list"],
    ["html", { open: "never", outputFolder: "playwright-report" }],
  ],
  use: {
    baseURL,
    ignoreHTTPSErrors: true,
    trace: "on-first-retry",
    screenshot: "only-on-failure",
    video:
      process.env.CI || process.env.PLAYWRIGHT_VIDEO === "true"
        ? "retain-on-failure"
        : "off",
  },
  projects: [
    {
      name: "desktop-chromium",
      use: {
        ...devices["Desktop Chrome"],
        viewport: { width: 1280, height: 800 },
        ...(chromiumChannel ? { channel: chromiumChannel } : {}),
      },
    },
    {
      name: "tablet-waiter",
      use: {
        ...devices["Desktop Chrome"],
        viewport: { width: 1024, height: 768 },
        hasTouch: true,
        isMobile: false,
        ...(chromiumChannel ? { channel: chromiumChannel } : {}),
      },
    },
    {
      name: "mobile-android-chrome",
      use: {
        ...devices["Pixel 7"],
        ...(chromiumChannel ? { channel: chromiumChannel } : {}),
      },
    },
    {
      name: "mobile-ios-safari",
      use: {
        ...devices["iPhone 14"],
      },
    },
  ],
});
