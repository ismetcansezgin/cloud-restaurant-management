import {
  test as base,
  expect,
  type BrowserContextOptions,
} from "@playwright/test";
import {
  createAuthenticatedPage,
  loginViaApi,
  type AuthenticatedPageHandle,
  type AuthenticatedSession,
  type RoleLoginOptions,
} from "./auth.js";
import {
  E2E_DEFAULT_TENANT_SLUG,
  type StaffRole,
} from "./env.js";
import {
  DEFAULT_E2E_TEST_TABLES,
  seedTestTables,
  type SeedTableSpec,
  type SeededTableResult,
} from "./tables.js";

export * from "./env.js";
export * from "./auth.js";
export * from "./tables.js";

export interface E2eFixtures {
  /**
   * Authenticate a seeded staff role via API, cached per `(tenantSlug, role)` within a test.
   */
  loginAs: (
    role: StaffRole,
    options?: RoleLoginOptions,
  ) => Promise<AuthenticatedSession>;

  /**
   * Open an isolated authenticated browser context + page for multi-role tests.
   * All opened contexts are closed automatically during test teardown.
   */
  openRolePage: (
    role: StaffRole,
    options?: RoleLoginOptions & {
      route?: string;
      contextOptions?: BrowserContextOptions;
    },
  ) => Promise<AuthenticatedPageHandle>;

  /**
   * Idempotently seed test dining tables as manager (defaults to Tables 91 & 92).
   */
  seedTables: (
    specs?: readonly SeedTableSpec[],
    options?: {
      resetStatus?: boolean;
      includeQrTokens?: boolean;
      tenantSlug?: string;
    },
  ) => Promise<SeededTableResult[]>;
}

export const test = base.extend<E2eFixtures>({
  loginAs: async ({ request }, use) => {
    const cache = new Map<string, AuthenticatedSession>();
    await use(async (role, options) => {
      const tenantSlug = (options?.tenantSlug ?? E2E_DEFAULT_TENANT_SLUG)
        .trim()
        .toLowerCase();
      const cacheKey = `${tenantSlug}:${role}:${options?.email ?? "default"}`;
      const existing = cache.get(cacheKey);
      if (existing) {
        return existing;
      }
      const session = await loginViaApi(request, role, {
        ...options,
        tenantSlug,
      });
      cache.set(cacheKey, session);
      return session;
    });
  },

  openRolePage: async ({ browser, request, baseURL }, use) => {
    const opened: AuthenticatedPageHandle[] = [];
    try {
      await use(async (role, options) => {
        const handle = await createAuthenticatedPage(browser, request, role, {
          ...options,
          baseURL,
        });
        opened.push(handle);
        return handle;
      });
    } finally {
      await Promise.allSettled(opened.map((handle) => handle.close()));
    }
  },

  seedTables: async ({ request, loginAs }, use) => {
    await use(async (specs = DEFAULT_E2E_TEST_TABLES, options) => {
      const managerSession = await loginAs("manager", {
        tenantSlug: options?.tenantSlug,
      });
      return seedTestTables(request, managerSession.accessToken, specs, {
        resetStatus: options?.resetStatus,
        includeQrTokens: options?.includeQrTokens,
      });
    });
  },
});

export { expect };
