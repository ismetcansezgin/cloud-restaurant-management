import type { Page } from "@playwright/test";
import {
  E2E_DEFAULT_TENANT_SLUG,
  E2E_LIVE_STACK_ENABLED,
  expect,
  getSeededAccountForTenant,
  injectSessionIntoContext,
  loginViaApi,
  test,
  type AuthenticatedSession,
  type StaffRole,
} from "../fixtures/index.js";

const NOW_ISO = "2026-12-28T12:00:00Z";
const TENANT_ID = "00000000-0000-4000-8000-000000000001";
const MOCK_TABLE_ID = "00000000-0000-4000-8000-000000000101";
const MOCK_MENU_ID = "00000000-0000-4000-8000-000000000201";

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

async function stubAllPortalApis(
  page: Page,
  session: AuthenticatedSession,
): Promise<void> {
  await page.route("**/api/v1/**", async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    const path = url.pathname;
    const method = req.method();

    if (path.endsWith("/auth/me")) {
      return route.fulfill({ json: session.user });
    }
    if (path.endsWith("/tables") && method === "GET") {
      return route.fulfill({
        json: {
          items: [
            {
              id: MOCK_TABLE_ID,
              table_number: 1,
              name: "Table 1",
              capacity: 4,
              status: "awaiting_order",
              qr_version: 1,
              updated_at: NOW_ISO,
            },
          ],
        },
      });
    }
    if (path.endsWith("/menu") && method === "GET") {
      return route.fulfill({
        json: {
          items: [
            {
              id: MOCK_MENU_ID,
              name: "Adana Kebap",
              category: "Mains",
              description: "Charcoal-grilled kebab",
              price: "180.00",
              currency: "TRY",
              stock_qty: 12,
              is_available: true,
              is_sold_out: false,
              updated_at: NOW_ISO,
            },
          ],
        },
      });
    }
    if (path.includes("/qr/") && path.endsWith("/menu")) {
      return route.fulfill({
        json: {
          tenant_name: "Bistro Istanbul",
          table_id: MOCK_TABLE_ID,
          table_number: 1,
          table_name: "Table 1",
          currency: "TRY",
          items: [
            {
              id: MOCK_MENU_ID,
              name: "Adana Kebap",
              category: "Mains",
              description: "Charcoal-grilled kebab",
              price: "180.00",
              is_sold_out: false,
            },
          ],
        },
      });
    }
    if (path.endsWith("/orders/kds")) {
      return route.fulfill({
        json: {
          orders: [
            {
              order_id: "00000000-0000-4000-8000-000000000301",
              table_id: MOCK_TABLE_ID,
              table_number: 1,
              table_name: "Table 1",
              source: "waiter",
              status: "pending",
              items: [
                {
                  menu_item_id: MOCK_MENU_ID,
                  name: "Adana Kebap",
                  quantity: 1,
                  notes: null,
                },
              ],
              created_at: NOW_ISO,
            },
          ],
        },
      });
    }
    if (path.endsWith("/orders/snapshot")) {
      return route.fulfill({
        json: { tables: [], kds_orders: [], menu_stock: [], generated_at: NOW_ISO },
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
          from: "2026-12-22",
          to: "2026-12-28",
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
    return route.fulfill({ json: {} });
  });
}

test.describe("Day 31 5-Portal Regression Contracts (offline deterministic)", () => {
  test("login, waiter, kds, cashier, manager, and qr render with zero pageerrors", async ({
    browser,
  }) => {
    const staffPortals: ReadonlyArray<{
      role: StaffRole;
      path: string;
      testId: string;
    }> = [
      { role: "waiter", path: "/waiter", testId: "waiter-sync-toolbar" },
      { role: "chef", path: "/kds", testId: "kds-sync-toolbar" },
      { role: "cashier", path: "/cashier", testId: "cashier-sync-toolbar" },
      { role: "manager", path: "/manager", testId: "manager-tabs" },
    ];

    for (const portal of staffPortals) {
      const context = await browser.newContext({ ignoreHTTPSErrors: true });
      const page = await context.newPage();
      const errors: string[] = [];
      page.on("pageerror", (err) => errors.push(err.message));

      const session = buildMockSession(portal.role);
      await stubAllPortalApis(page, session);
      await injectSessionIntoContext(context, session);
      await page.goto(portal.path, { waitUntil: "domcontentloaded" });
      await expect(page.getByTestId(portal.testId)).toBeVisible();
      expect(errors, `Unexpected pageerror on ${portal.path}`).toEqual([]);
      await context.close();
    }

    // Public Customer QR menu route renders with zero authentication wall
    const qrContext = await browser.newContext({ ignoreHTTPSErrors: true });
    const qrPage = await qrContext.newPage();
    const qrErrors: string[] = [];
    qrPage.on("pageerror", (err) => qrErrors.push(err.message));
    await stubAllPortalApis(qrPage, buildMockSession("waiter"));
    await qrPage.goto("/qr/mock-table-token", { waitUntil: "domcontentloaded" });
    await expect(qrPage.getByText("Adana Kebap")).toBeVisible();
    expect(qrErrors).toEqual([]);
    await qrContext.close();
  });
});

test.describe("Day 31 Live Full-Stack 5-Portal Walkthrough", () => {
  test.skip(
    !E2E_LIVE_STACK_ENABLED,
    "Set E2E_LIVE_STACK=true against a running seeded stack to run live portal walkthrough.",
  );

  test("walks Manager audit UI, Waiter/KDS/Cashier Alt Flow A checkout, and public QR menu", async ({
    browser,
    request,
  }) => {
    const mgrSession = await loginViaApi(request, "manager");
    const waiterSession = await loginViaApi(request, "waiter");
    const chefSession = await loginViaApi(request, "chef");
    const cashierSession = await loginViaApi(request, "cashier");

    const mgrAuth = { Authorization: `Bearer ${mgrSession.accessToken}` };
    const waiterAuth = { Authorization: `Bearer ${waiterSession.accessToken}` };
    const chefAuth = { Authorization: `Bearer ${chefSession.accessToken}` };

    // 1. Provision isolated table and fetch in-stock item + signed QR token
    const tableNumber = 2900 + Math.floor(Math.random() * 800);
    const tblRes = await request.post("/api/v1/tables", {
      headers: mgrAuth,
      data: {
        table_number: tableNumber,
        name: `E2E Table ${tableNumber}`,
        capacity: 4,
      },
    });
    expect(tblRes.status()).toBe(201);
    const table = (await tblRes.json()) as { id: string; name: string };

    const qrRes = await request.get(`/api/v1/tables/${table.id}/qr-token`, {
      headers: mgrAuth,
    });
    expect(qrRes.status()).toBe(200);
    const qrPayload = (await qrRes.json()) as { qr_path: string };

    const menuRes = await request.get("/api/v1/menu", { headers: waiterAuth });
    expect(menuRes.status()).toBe(200);
    const menuData = (await menuRes.json()) as {
      items: Array<{ id: string; is_available: boolean; stock_qty: number }>;
    };
    const menuItem = menuData.items.find(
      (i) => i.is_available && i.stock_qty >= 2,
    );
    expect(menuItem).toBeTruthy();

    // 2. Submit a Waiter order via API with UUID Idempotency-Key
    const ordRes = await request.post("/api/v1/orders", {
      headers: {
        ...waiterAuth,
        "Idempotency-Key": crypto.randomUUID(),
      },
      data: {
        table_id: table.id,
        items: [{ menu_item_id: menuItem!.id, quantity: 1 }],
      },
    });
    expect(ordRes.status()).toBe(201);
    const order = (await ordRes.json()) as { order_id: string };

    // 3. Manager Portal (/manager) — verify Audit Log retention badge, filter, search, CSV export
    const mgrCtx = await browser.newContext({ ignoreHTTPSErrors: true });
    const mgrPage = await mgrCtx.newPage();
    await injectSessionIntoContext(mgrCtx, mgrSession);
    await mgrPage.goto("/manager", { waitUntil: "domcontentloaded" });
    await expect(mgrPage.getByTestId("manager-tabs")).toBeVisible();
    await mgrPage.getByRole("button", { name: /revenue|audit/i }).first().click();
    await expect(mgrPage.getByTestId("manager-audit-retention-badge")).toBeVisible();
    await expect(mgrPage.getByTestId("manager-audit-search")).toBeVisible();
    await expect(mgrPage.getByTestId("manager-audit-action-filter")).toBeVisible();
    await expect(mgrPage.getByTestId("manager-audit-export-csv")).toBeVisible();
    await mgrCtx.close();

    // 4. Waiter Portal (/waiter) — verify live floor plan renders the new table
    const waiterCtx = await browser.newContext({ ignoreHTTPSErrors: true });
    const waiterPage = await waiterCtx.newPage();
    await injectSessionIntoContext(waiterCtx, waiterSession);
    await waiterPage.goto("/waiter", { waitUntil: "domcontentloaded" });
    await expect(waiterPage.getByTestId("waiter-sync-toolbar")).toBeVisible();
    await expect(waiterPage.getByText(table.name)).toBeVisible();
    await waiterCtx.close();

    // 5. KDS Portal (/kds) — verify active ticket card renders
    const kdsCtx = await browser.newContext({ ignoreHTTPSErrors: true });
    const kdsPage = await kdsCtx.newPage();
    await injectSessionIntoContext(kdsCtx, chefSession);
    await kdsPage.goto("/kds", { waitUntil: "domcontentloaded" });
    await expect(kdsPage.getByTestId("kds-ticket-grid")).toBeVisible();
    await expect(kdsPage.getByText(table.name)).toBeVisible();
    await kdsCtx.close();

    // 6. Cashier Portal (/cashier) — verify Alt Flow A unready warning blocks closing
    const cashierCtx = await browser.newContext({ ignoreHTTPSErrors: true });
    const cashierPage = await cashierCtx.newPage();
    await injectSessionIntoContext(cashierCtx, cashierSession);
    await cashierPage.goto("/cashier", { waitUntil: "domcontentloaded" });
    await expect(cashierPage.getByTestId("cashier-active-bills-list")).toBeVisible();
    await cashierPage.getByText(table.name).first().click();
    await expect(cashierPage.getByTestId("cashier-unready-warning")).toBeVisible();

    // Advance order to ready so Cashier can close bill cleanly
    const prepRes = await request.patch(`/api/v1/orders/${order.order_id}/preparing`, {
      headers: chefAuth,
    });
    expect(prepRes.status()).toBe(200);
    const readyRes = await request.patch(`/api/v1/orders/${order.order_id}/ready`, {
      headers: chefAuth,
    });
    expect(readyRes.status()).toBe(200);

    await cashierPage.reload({ waitUntil: "domcontentloaded" });
    await cashierPage.getByText(table.name).first().click();
    await expect(cashierPage.getByTestId("cashier-close-bill-button")).toBeEnabled();
    await cashierPage.getByTestId("cashier-close-bill-button").click();
    await expect(cashierPage.getByTestId("cashier-closed-banner")).toBeVisible();
    await cashierCtx.close();

    // 7. Customer QR Portal (/qr/:token) — unauthenticated public menu loads cleanly
    const qrCtx = await browser.newContext({ ignoreHTTPSErrors: true });
    const qrPage = await qrCtx.newPage();
    await qrPage.goto(qrPayload.qr_path, { waitUntil: "domcontentloaded" });
    await expect(qrPage.getByText(table.name)).toBeVisible();
    await qrCtx.close();
  });
});
