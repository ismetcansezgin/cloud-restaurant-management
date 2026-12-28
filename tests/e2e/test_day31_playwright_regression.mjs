import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const __dirname = fileURLToPath(new URL(".", import.meta.url));
const repoRoot = resolve(__dirname, "../..");

test("portals-regression.spec.ts covers all 5 portals, Alt Flow A, and Manager Audit UI", () => {
  const specSource = readFileSync(
    resolve(repoRoot, "tests/e2e/specs/portals-regression.spec.ts"),
    "utf8",
  );

  for (const token of [
    '"/waiter"',
    '"/kds"',
    '"/cashier"',
    '"/manager"',
    "/qr/",
    "cashier-unready-warning",
    "cashier-close-bill-button",
    "manager-audit-retention-badge",
    "manager-audit-export-csv",
    "E2E_LIVE_STACK_ENABLED",
  ]) {
    assert.ok(specSource.includes(token), `Missing expected E2E marker: ${token}`);
  }
});

test("playwright.config.ts defines desktop, tablet, Android, and iOS viewport projects", () => {
  const configSource = readFileSync(
    resolve(repoRoot, "tests/e2e/playwright.config.ts"),
    "utf8",
  );
  for (const projectName of [
    "desktop-chromium",
    "tablet-waiter",
    "mobile-android-chrome",
    "mobile-ios-safari",
  ]) {
    assert.ok(configSource.includes(projectName), `Missing project: ${projectName}`);
  }
});
