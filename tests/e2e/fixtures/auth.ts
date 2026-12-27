import type {
  APIRequestContext,
  Browser,
  BrowserContext,
  BrowserContextOptions,
  Page,
} from "@playwright/test";
import {
  E2E_DEFAULT_PASSWORD,
  E2E_DEFAULT_TENANT_SLUG,
  E2E_STORAGE_KEYS,
  E2E_TENANT_DOMAINS,
  getSeededAccountForTenant,
  type SeededAccount,
  type StaffRole,
} from "./env.js";

export interface AuthUserDto {
  id: string;
  tenant_id: string;
  tenant_slug: string;
  tenant_name: string;
  full_name: string;
  email: string;
  role: StaffRole;
  is_active?: boolean;
}

export interface LoginResponseDto {
  access_token: string;
  refresh_token: string;
  token_type: "bearer";
  expires_in: number;
  user: AuthUserDto;
}

export interface RoleLoginOptions {
  tenantSlug?: string;
  email?: string;
  password?: string;
}

export interface AuthenticatedSession {
  role: StaffRole;
  tenantSlug: string;
  account: SeededAccount;
  accessToken: string;
  refreshToken: string;
  user: AuthUserDto;
}

export interface AuthenticatedPageHandle {
  context: BrowserContext;
  page: Page;
  session: AuthenticatedSession;
  close: () => Promise<void>;
}

const AUTH_SEEDED_FLAG = "__e2e_auth_seeded__";

function resolveCredentials(role: StaffRole, options?: RoleLoginOptions) {
  const tenantSlug = (options?.tenantSlug ?? E2E_DEFAULT_TENANT_SLUG)
    .trim()
    .toLowerCase();
  const account = getSeededAccountForTenant(role, tenantSlug);
  return {
    tenantSlug,
    account: options?.email ? { ...account, email: options.email } : account,
    email: (options?.email ?? account.email).trim().toLowerCase(),
    password: options?.password ?? E2E_DEFAULT_PASSWORD,
  };
}

/**
 * Authenticate a seeded staff role against `POST /api/v1/auth/login`.
 */
export async function loginViaApi(
  request: APIRequestContext,
  role: StaffRole,
  options?: RoleLoginOptions,
): Promise<AuthenticatedSession> {
  const creds = resolveCredentials(role, options);
  const response = await request.post("/api/v1/auth/login", {
    data: {
      tenant_slug: creds.tenantSlug,
      email: creds.email,
      password: creds.password,
    },
  });

  if (!response.ok()) {
    const body = (await response.text()).slice(0, 300);
    throw new Error(
      `E2E loginViaApi failed for ${creds.tenantSlug}/${creds.email} (HTTP ${response.status()}): ${body}`,
    );
  }

  const payload = (await response.json()) as LoginResponseDto;
  return {
    role,
    tenantSlug: creds.tenantSlug,
    account: creds.account,
    accessToken: payload.access_token,
    refreshToken: payload.refresh_token,
    user: payload.user,
  };
}

/**
 * Seed a `BrowserContext` so every new page starts with the frontend's auth
 * keys in `localStorage` without re-submitting the login form.
 */
export async function injectSessionIntoContext(
  context: BrowserContext,
  session: AuthenticatedSession,
): Promise<void> {
  await context.addInitScript(
    ({ keys, flag, accessToken, refreshToken, user }) => {
      try {
        if (window.sessionStorage.getItem(flag) === "1") {
          return;
        }
        window.localStorage.setItem(keys.accessToken, accessToken);
        window.localStorage.setItem(keys.refreshToken, refreshToken);
        window.localStorage.setItem(keys.user, JSON.stringify(user));
        window.sessionStorage.setItem(flag, "1");
      } catch {
        // Ignore non-HTTP origins such as about:blank before first navigation.
      }
    },
    {
      keys: E2E_STORAGE_KEYS,
      flag: AUTH_SEEDED_FLAG,
      accessToken: session.accessToken,
      refreshToken: session.refreshToken,
      user: session.user,
    },
  );
}

/**
 * Seed a single `Page` with an authenticated session in `localStorage`.
 * Applies both to future navigations and immediately if already on an HTTP origin.
 */
export async function injectSessionIntoPage(
  page: Page,
  session: AuthenticatedSession,
): Promise<void> {
  await page.addInitScript(
    ({ keys, flag, accessToken, refreshToken, user }) => {
      try {
        if (window.sessionStorage.getItem(flag) === "1") {
          return;
        }
        window.localStorage.setItem(keys.accessToken, accessToken);
        window.localStorage.setItem(keys.refreshToken, refreshToken);
        window.localStorage.setItem(keys.user, JSON.stringify(user));
        window.sessionStorage.setItem(flag, "1");
      } catch {
        // Ignore non-HTTP origins such as about:blank.
      }
    },
    {
      keys: E2E_STORAGE_KEYS,
      flag: AUTH_SEEDED_FLAG,
      accessToken: session.accessToken,
      refreshToken: session.refreshToken,
      user: session.user,
    },
  );

  if (/^https?:\/\//.test(page.url())) {
    await page.evaluate(
      ({ keys, flag, accessToken, refreshToken, user }) => {
        window.localStorage.setItem(keys.accessToken, accessToken);
        window.localStorage.setItem(keys.refreshToken, refreshToken);
        window.localStorage.setItem(keys.user, JSON.stringify(user));
        window.sessionStorage.setItem(flag, "1");
      },
      {
        keys: E2E_STORAGE_KEYS,
        flag: AUTH_SEEDED_FLAG,
        accessToken: session.accessToken,
        refreshToken: session.refreshToken,
        user: session.user,
      },
    );
  }
}

/**
 * Drive the real `/login` UI form for a staff role and wait for landing redirect.
 */
export async function loginAsRoleViaUi(
  page: Page,
  role: StaffRole,
  options?: RoleLoginOptions & { waitForRoute?: string },
): Promise<SeededAccount> {
  const creds = resolveCredentials(role, options);
  const targetRoute = options?.waitForRoute ?? creds.account.homeRoute;

  await page.goto("/login");

  const presetSelect = page.locator("#tenant-preset");
  if (creds.tenantSlug in E2E_TENANT_DOMAINS) {
    await presetSelect.selectOption(creds.tenantSlug);
  } else {
    await presetSelect.selectOption("custom");
    await page.locator("#tenant-slug").fill(creds.tenantSlug);
  }

  await page.locator("#email").fill(creds.email);
  await page.locator("#password").fill(creds.password);
  await page.getByRole("button", { name: "Sign In" }).click();

  await page.waitForURL((url) => url.pathname === targetRoute);
  return creds.account;
}

/**
 * Fast API login + `localStorage` injection + navigation to the role portal.
 */
export async function loginAndOpenPortal(
  page: Page,
  request: APIRequestContext,
  role: StaffRole,
  options?: RoleLoginOptions & { route?: string },
): Promise<AuthenticatedSession> {
  const session = await loginViaApi(request, role, options);
  await injectSessionIntoPage(page, session);
  await page.goto(options?.route ?? session.account.homeRoute);
  return session;
}

/**
 * Open an isolated authenticated `BrowserContext` + `Page` for multi-role tests.
 */
export async function createAuthenticatedPage(
  browser: Browser,
  request: APIRequestContext,
  role: StaffRole,
  options?: RoleLoginOptions & {
    baseURL?: string;
    route?: string;
    contextOptions?: BrowserContextOptions;
  },
): Promise<AuthenticatedPageHandle> {
  const session = await loginViaApi(request, role, options);
  const context = await browser.newContext({
    ignoreHTTPSErrors: true,
    baseURL: options?.baseURL,
    ...options?.contextOptions,
  });
  await injectSessionIntoContext(context, session);
  const page = await context.newPage();
  await page.goto(options?.route ?? session.account.homeRoute);
  return {
    context,
    page,
    session,
    close: async () => {
      await context.close();
    },
  };
}
