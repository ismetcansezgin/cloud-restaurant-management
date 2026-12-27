import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const __dirname = fileURLToPath(new URL(".", import.meta.url));
const REPO_ROOT = resolve(__dirname, "../..");

function readE2eFile(relPath) {
  return readFileSync(resolve(__dirname, relPath), "utf8");
}

function readRepoFile(relPath) {
  return readFileSync(resolve(REPO_ROOT, relPath), "utf8");
}

test("Day 24 E2E auth and table fixture files exist under tests/e2e/", () => {
  for (const relPath of [
    "fixtures/env.ts",
    "fixtures/auth.ts",
    "fixtures/tables.ts",
    "fixtures/index.ts",
    "specs/fixtures.spec.ts",
    "README.md",
  ]) {
    assert.ok(
      existsSync(resolve(__dirname, relPath)),
      `Missing tests/e2e/${relPath}`,
    );
  }
});

test("E2E_STORAGE_KEYS match frontend/src/lib/storage.ts verbatim", () => {
  const envFixture = readE2eFile("fixtures/env.ts");
  const frontendStorage = readRepoFile("frontend/src/lib/storage.ts");

  for (const key of [
    "crm_access_token",
    "crm_refresh_token",
    "crm_user",
    "crm_theme",
  ]) {
    assert.ok(
      frontendStorage.includes(`"${key}"`),
      `Expected ${key} in frontend/src/lib/storage.ts`,
    );
    assert.ok(
      envFixture.includes(`"${key}"`),
      `Expected ${key} in tests/e2e/fixtures/env.ts`,
    );
  }
});

test("fixtures/env.ts maps both seeded tenants and resolves all 4 roles", () => {
  const envFixture = readE2eFile("fixtures/env.ts");
  assert.match(envFixture, /"bistro-istanbul":\s*"bistro\.local"/);
  assert.match(envFixture, /"aegean-kitchen":\s*"aegean\.local"/);
  assert.match(envFixture, /export function getSeededAccountForTenant\(/);

  for (const role of ["waiter", "chef", "cashier", "manager"]) {
    assert.ok(
      envFixture.includes(`${role}@bistro.local`),
      `Missing ${role}@bistro.local in fixtures/env.ts`,
    );
  }
  assert.match(envFixture, /`\$\{role\}@\$\{domain\}`/);
});

test("fixtures/auth.ts exports API, injection, UI login, and isolated context helpers", () => {
  const auth = readE2eFile("fixtures/auth.ts");
  for (const symbol of [
    "export interface AuthUserDto",
    "export interface LoginResponseDto",
    "export interface RoleLoginOptions",
    "export interface AuthenticatedSession",
    "export interface AuthenticatedPageHandle",
    "export async function loginViaApi(",
    "export async function injectSessionIntoContext(",
    "export async function injectSessionIntoPage(",
    "export async function loginAsRoleViaUi(",
    "export async function loginAndOpenPortal(",
    "export async function createAuthenticatedPage(",
  ]) {
    assert.ok(auth.includes(symbol), `Missing ${symbol} in fixtures/auth.ts`);
  }

  assert.match(auth, /\/api\/v1\/auth\/login/);
  assert.match(auth, /#tenant-preset/);
  assert.match(auth, /#email/);
  assert.match(auth, /#password/);
  assert.match(auth, /ignoreHTTPSErrors:\s*true/);
});

test("fixtures/tables.ts seeds high table numbers idempotently and manages stock", () => {
  const tables = readE2eFile("fixtures/tables.ts");
  for (const symbol of [
    "export const DEFAULT_E2E_TEST_TABLES",
    "export async function listTables(",
    "export async function ensureTestTable(",
    "export async function getTableQrToken(",
    "export async function seedTestTables(",
    "export async function resetTableToEmpty(",
    "export async function ensureMenuItemStock(",
  ]) {
    assert.ok(
      tables.includes(symbol),
      `Missing ${symbol} in fixtures/tables.ts`,
    );
  }

  assert.match(tables, /table_number:\s*91/);
  assert.match(tables, /table_number:\s*92/);
  assert.match(tables, /status\(\) === 409/);
  assert.match(tables, /\/api\/v1\/tables/);
  assert.match(tables, /\/qr-token/);
  assert.match(tables, /\/api\/v1\/menu/);
  assert.match(tables, /\/stock/);
});

test("fixtures/index.ts, specs/fixtures.spec.ts, and README.md wire Day 24 fixtures", () => {
  const index = readE2eFile("fixtures/index.ts");
  assert.match(index, /base\.extend<E2eFixtures>/);
  assert.match(index, /loginAs:/);
  assert.match(index, /openRolePage:/);
  assert.match(index, /seedTables:/);
  assert.match(index, /export \{ expect \}/);

  const spec = readE2eFile("specs/fixtures.spec.ts");
  assert.match(spec, /injectSessionIntoContext/);
  assert.match(spec, /loginAsRoleViaUi/);
  assert.match(spec, /E2E Table 91/);
  assert.match(spec, /E2E_LIVE_STACK_ENABLED/);
  assert.match(spec, /resetTableToEmpty/);
  for (const role of ["waiter", "chef", "cashier", "manager"]) {
    assert.ok(spec.includes(`"${role}"`), `Missing role ${role} in fixtures.spec.ts`);
  }

  const readme = readE2eFile("README.md");
  assert.match(readme, /Reusable Auth & Table Seeding Fixtures \(Day 24\)/);
  assert.match(readme, /DEFAULT_E2E_TEST_TABLES/);
  assert.match(readme, /openRolePage/);
});
