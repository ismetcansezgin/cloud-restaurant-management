import type { Page } from "@playwright/test";
import {
  DEFAULT_E2E_TEST_TABLES,
  E2E_DEFAULT_TENANT_SLUG,
  E2E_LIVE_STACK_ENABLED,
  expect,
  getSeededAccountForTenant,
  injectSessionIntoContext,
  loginAsRoleViaUi,
  resetTableToEmpty,
  test,
  type AuthenticatedSession,
  type StaffRole,
  type TableDto,
} from "../fixtures/index.js";

const NOW_ISO = "2026-12-26T12:00:00Z";
const TENANT_ID = "00000000-0000-4000-8000-000000000001";

const MOCK_TABLES: TableDto[] = DEFAULT_E2E_TEST_TABLES.map((spec, index) => ({
  id: `00000000-0000-4000-8000-00000000009${index + 1}`,
  table_number: spec.table_number,
  name: spec.name,
  capacity: spec.capacity,
  status: "empty",
  qr_version: 1,
  updated_at: NOW_ISO,
}));

function buildMockSession(role: StaffRole): AuthenticatedSession {
  const account = getSeededAccountForTenant(role, E2E_DEFAULT_TENANT_SLUG);
  const label = role.charAt(0).toUpperCase() + role.slice(1);
  return {
    role,
    tenantSlug: E2E_DEFAULT_TENANT_SLUG,
    account,
    accessToken: `mock-access-${role}`,
    refreshToken: `mock-refresh-${role}`,
    user: {
      id: `00000000-0000-4000-8000-00000000010${role.length}`,
      tenant_id: TENANT_ID,
      tenant_slug: E2E_DEFAULT_TENANT_SLUG,
      tenant_name: "Bistro Istanbul",
      full_name: `Mock ${label}`,
      email: account.email,
      role,
      is_active: true,
    },
  };
}

async function stubPortalApi(
  page: Page,
  session: AuthenticatedSession,
): Promise<void> {
  await page.route("**/api/v1/**", async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    const path = url.pathname;
    const method = req.method();

    if (path.endsWith("/auth/healthz")) {
      return route.fulfill({
        json: { status: "ok", service: "auth-service" },
      });
    }
    if (path.endsWith("/auth/login") && method === "POST") {
      return route.fulfill({
        json: {
          access_token: session.accessToken,
          refresh_token: session.refreshToken,
          token_type: "bearer",
          expires_in: 900,
          user: session.user,
        },
      });
    }
    if (path.endsWith("/auth/me")) {
      return route.fulfill({ json: session.user });
    }
    if (path.endsWith("/tables") && method === "GET") {
      return route.fulfill({ json: { items: MOCK_TABLES } });
    }
    if (path.endsWith("/menu") && method === "GET") {
      return route.fulfill({ json: { items: [] } });
    }
    if (path.endsWith("/orders/kds")) {
      return route.fulfill({ json: { orders: [] } });
    }
    if (path.endsWith("/orders/snapshot")) {
      return route.fulfill({
        json: {
          tenant_id: TENANT_ID,
          role: session.role,
          channels: ["kds", "tables"],
          synced_at: NOW_ISO,
          tables: MOCK_TABLES.map((t) => ({
            ...t,
            active_order_count: 0,
            ready_order_count: 0,
            unready_order_count: 0,
          })),
          menu_items: [],
          kds_orders: [],
          ready_orders: [],
        },
      });
    }
    if (path.endsWith("/bills/active")) {
      return route.fulfill({ json: { tables: [] } });
    }
    if (path.endsWith("/bills/history")) {
      return route.fulfill({ json: { total: 0, items: [] } });
    }
    if (path.endsWith("/reports/revenue")) {
      return route.fulfill({
        json: {
          from: "2026-12-01",
          to: "2026-12-26",
          currency: "TRY",
          summary: {
            total_revenue: "0.00",
            total_subtotal: "0.00",
            total_tax: "0.00",
            closed_bill_count: 0,
            average_bill_value: "0.00",
            payment_breakdown: { cash: "0.00", card: "0.00" },
          },
          daily_series: [],
          top_items: [],
        },
      });
    }
    if (path.endsWith("/audit-logs")) {
      return route.fulfill({ json: { total: 0, items: [] } });
    }
    if (path.endsWith("/auth/users")) {
      return route.fulfill({ json: { items: [] } });
    }
    return route.fulfill({ json: { status: "ok" } });
  });
}

test("injected sessions authenticate all 4 staff roles and render seeded E2E table 91", async ({
  browser,
  baseURL,
}) => {
  const roles: StaffRole[] = ["waiter", "chef", "cashier", "manager"];

  for (const role of roles) {
    const session = buildMockSession(role);
    const context = await browser.newContext({
      ignoreHTTPSErrors: true,
      baseURL,
    });
    try {
      await injectSessionIntoContext(context, session);
      const page = await context.newPage();
      await stubPortalApi(page, session);

      await page.goto(session.account.homeRoute);
      await expect(page).toHaveURL(
        new RegExp(`${session.account.homeRoute}$`),
      );
      await expect(page.locator(`[data-role-shell="${role}"]`)).toBeVisible();
      await expect(
        page
          .locator("main")
          .getByText(`Signed in as ${session.user.full_name} (${role})`),
      ).toBeVisible();

      if (role === "waiter") {
        await expect(
          page.locator("main").getByText("E2E Table 91").first(),
        ).toBeVisible();
      }
    } finally {
      await context.close();
    }
  }
});

test("loginAsRoleViaUi submits credentials and lands on waiter portal", async ({
  page,
}) => {
  const session = buildMockSession("waiter");
  await stubPortalApi(page, session);

  const account = await loginAsRoleViaUi(page, "waiter");
  expect(account.homeRoute).toBe("/waiter");
  await expect(page).toHaveURL(/\/waiter$/);
  await expect(page.locator('[data-role-shell="waiter"]')).toBeVisible();
});

test("live stack fixtures authenticate all 4 roles and seed idempotent E2E tables", async ({
  loginAs,
  openRolePage,
  seedTables,
  request,
}) => {
  test.skip(
    !E2E_LIVE_STACK_ENABLED,
    "Set E2E_LIVE_STACK=true or LIVE_TLS_BASE_URL to run live auth/table fixture checks",
  );

  const roles: StaffRole[] = ["waiter", "chef", "cashier", "manager"];
  for (const role of roles) {
    const session = await loginAs(role);
    expect(session.user.role).toBe(role);
    expect(session.accessToken.length).toBeGreaterThan(0);
  }

  const managerSession = await loginAs("manager");
  const seeded = await seedTables(DEFAULT_E2E_TEST_TABLES, {
    resetStatus: true,
    includeQrTokens: true,
  });

  try {
    expect(seeded).toHaveLength(DEFAULT_E2E_TEST_TABLES.length);
    for (const entry of seeded) {
      expect(entry.table.status).toBe("empty");
      expect(entry.qrToken?.qr_path).toMatch(/^\/qr\//);
    }

    const waiterHandle = await openRolePage("waiter");
    await expect(waiterHandle.page).toHaveURL(/\/waiter$/);
    await expect(
      waiterHandle.page.getByText(DEFAULT_E2E_TEST_TABLES[0].name).first(),
    ).toBeVisible();
  } finally {
    await Promise.allSettled(
      seeded.map((entry) =>
        resetTableToEmpty(request, managerSession.accessToken, entry.table.id),
      ),
    );
  }
});
