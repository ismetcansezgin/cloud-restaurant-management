import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const __dirname = fileURLToPath(new URL(".", import.meta.url));

function readE2eFile(relPath) {
  return readFileSync(resolve(__dirname, relPath), "utf8");
}

test("Day 23 Playwright project files exist under tests/e2e/", () => {
  for (const relPath of [
    ".gitignore",
    "package.json",
    "tsconfig.json",
    "playwright.config.ts",
    "fixtures/env.ts",
    "specs/smoke.spec.ts",
    "README.md",
  ]) {
    assert.ok(
      existsSync(resolve(__dirname, relPath)),
      `Missing tests/e2e/${relPath}`,
    );
  }
});

test("tests/e2e/package.json and .gitignore isolate Playwright dependencies and artifacts", () => {
  const pkg = JSON.parse(readE2eFile("package.json"));
  assert.equal(pkg.name, "cloud-restaurant-e2e");
  assert.equal(pkg.private, true);
  assert.equal(pkg.type, "module");
  assert.ok(pkg.devDependencies?.["@playwright/test"]);
  assert.ok(pkg.devDependencies?.typescript);
  for (const scriptName of [
    "test:e2e",
    "test:e2e:list",
    "test:e2e:desktop",
    "test:e2e:mobile",
    "typecheck",
    "test:node",
  ]) {
    assert.ok(pkg.scripts?.[scriptName], `Missing script ${scriptName}`);
  }

  const gitignore = readE2eFile(".gitignore");
  for (const entry of [
    "node_modules/",
    "playwright-report/",
    "test-results/",
    "blob-report/",
    ".auth/",
  ]) {
    assert.ok(gitignore.includes(entry), `Missing ${entry} in tests/e2e/.gitignore`);
  }
});

test("playwright.config.ts configures 4 device projects, TLS self-signed support, and isolated specs dir", () => {
  const config = readE2eFile("playwright.config.ts");
  assert.match(config, /testDir:\s*["']\.\/specs["']/);
  assert.match(config, /testMatch:\s*\/\.\*\\\.spec\\\.ts\//);
  assert.match(config, /ignoreHTTPSErrors:\s*true/);
  assert.match(config, /E2E_BASE_URL/);
  assert.match(config, /LIVE_TLS_BASE_URL/);
  assert.match(config, /PLAYWRIGHT_CHANNEL/);

  for (const project of [
    "desktop-chromium",
    "tablet-waiter",
    "mobile-android-chrome",
    "mobile-ios-safari",
  ]) {
    assert.ok(config.includes(`"${project}"`), `Missing project ${project}`);
  }
});

test("fixtures/env.ts and specs/smoke.spec.ts cover all 4 roles and portal routes", () => {
  const envFixture = readE2eFile("fixtures/env.ts");
  for (const role of ["waiter", "chef", "cashier", "manager"]) {
    assert.ok(envFixture.includes(`role: "${role}"`), `Missing role ${role}`);
  }
  for (const route of [
    "/login",
    "/waiter",
    "/kds",
    "/qr/demo-token",
    "/cashier",
    "/manager",
  ]) {
    assert.ok(envFixture.includes(`"${route}"`), `Missing route ${route}`);
  }
  assert.match(envFixture, /bistro-istanbul/);
  assert.match(envFixture, /aegean-kitchen/);

  const smokeSpec = readE2eFile("specs/smoke.spec.ts");
  assert.match(smokeSpec, /Staff Sign-In/);
  assert.match(smokeSpec, /\/qr\/demo-token/);
  assert.match(smokeSpec, /Your Order Cart/);
  assert.match(smokeSpec, /\/waiter/);
  assert.match(smokeSpec, /\/kds/);
  assert.match(smokeSpec, /\/cashier/);
  assert.match(smokeSpec, /\/manager/);
  assert.match(smokeSpec, /\/healthz/);
});
