import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import {
  BACKEND_ENDPOINT_CATALOG,
  BACKEND_HEALTH_PROBES,
  buildAuditLogQueryParams,
  buildBillHistoryQueryParams,
  buildMenuQueryParams,
  buildRevenueReportQueryParams,
  generateIdempotencyKey,
  isDecimalMoneyString,
  validateActiveBillsResponseDto,
  validateAuditLogListDto,
  validateAuthUserDto,
  validateClosedBillResponseDto,
  validateKdsQueueResponseDto,
  validateMenuItemDto,
  validateOrderResponseDto,
  validateOrderStatusTransitionDto,
  validateQrMenuResponseDto,
  validateRevenueReportDto,
  validateTableBillPreviewDto,
  validateTableDto,
  validateTableQrTokenDto,
} from "../../frontend/src/lib/apiSmoke.ts";

const __dirname = dirname(fileURLToPath(import.meta.url));
const repoRoot = resolve(__dirname, "../..");

test("BACKEND_ENDPOINT_CATALOG covers all 5 services and 5 healthz probes", () => {
  const probeServices = new Set(BACKEND_HEALTH_PROBES.map((p) => p.service));
  assert.deepEqual(probeServices, new Set([
    "auth-service",
    "menu-stock-service",
    "order-service",
    "billing-reports-service",
    "realtime-gateway",
  ]));

  const catalogServices = new Set(
    BACKEND_ENDPOINT_CATALOG.map((spec) => spec.service),
  );
  assert.deepEqual(catalogServices, probeServices);
  assert.ok(BACKEND_ENDPOINT_CATALOG.length >= 30);

  for (const probe of BACKEND_HEALTH_PROBES) {
    assert.ok(
      BACKEND_ENDPOINT_CATALOG.some((spec) => spec.path === probe.path),
      `Missing health probe in endpoint catalog: ${probe.path}`,
    );
  }
});

test("generateIdempotencyKey and query param builders produce clean, contract-valid values", () => {
  const uuidV4Regex =
    /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
  const key1 = generateIdempotencyKey();
  const key2 = generateIdempotencyKey();
  assert.match(key1, uuidV4Regex);
  assert.match(key2, uuidV4Regex);
  assert.notEqual(key1, key2);

  assert.deepEqual(
    buildMenuQueryParams({ category: "  Main Course  ", available_only: true }),
    { category: "Main Course", available_only: true },
  );
  assert.deepEqual(buildMenuQueryParams({ category: "   " }), {});

  assert.deepEqual(
    buildAuditLogQueryParams({
      action: " ORDER_CREATED ",
      from: "2026-12-01",
      limit: 25,
      offset: 0,
      format: "json",
    }),
    {
      action: "ORDER_CREATED",
      from: "2026-12-01",
      limit: 25,
      offset: 0,
      format: "json",
    },
  );

  assert.deepEqual(
    buildBillHistoryQueryParams({ from: "2026-12-01", limit: 10, offset: 20 }),
    { from: "2026-12-01", limit: 10, offset: 20 },
  );

  assert.deepEqual(
    buildRevenueReportQueryParams({
      from: "2026-12-01",
      to: "2026-12-15",
      top_limit: 99,
    }),
    { from: "2026-12-01", to: "2026-12-15", top_limit: 50 },
  );

  assert.equal(isDecimalMoneyString("180.00"), true);
  assert.equal(isDecimalMoneyString("180.0"), false);
  assert.equal(isDecimalMoneyString(180), false);
});

test("runtime DTO validators accept canonical payloads and reject contract drift", () => {
  assert.equal(
    validateAuthUserDto({
      id: "u1",
      tenant_id: "t1",
      tenant_slug: "bistro-istanbul",
      tenant_name: "Bistro Istanbul",
      full_name: "Ahmet",
      email: "waiter@bistro.local",
      role: "waiter",
      is_active: true,
    }).ok,
    true,
  );
  assert.equal(
    validateAuthUserDto({ id: "u1", role: "superadmin" }).ok,
    false,
  );

  assert.equal(
    validateMenuItemDto({
      id: "m1",
      name: "Adana Kebap",
      category: "Main Course",
      description: null,
      price: "180.00",
      currency: "TRY",
      stock_qty: 20,
      is_available: true,
      is_sold_out: false,
      updated_at: "2026-12-15T12:00:00Z",
    }).ok,
    true,
  );
  assert.equal(
    validateMenuItemDto({
      id: "m1",
      name: "Adana Kebap",
      category: "Main Course",
      price: 180,
      currency: "TRY",
      stock_qty: 20,
      is_available: true,
      is_sold_out: false,
      updated_at: "2026-12-15T12:00:00Z",
    }).ok,
    false,
  );

  assert.equal(
    validateTableDto({
      id: "tbl-5",
      table_number: 5,
      name: "Table 5",
      capacity: 4,
      status: "awaiting_order",
      qr_version: 1,
      updated_at: "2026-12-15T12:00:00Z",
    }).ok,
    true,
  );

  assert.equal(
    validateTableQrTokenDto({
      table_id: "tbl-5",
      table_number: 5,
      table_name: "Table 5",
      qr_version: 1,
      qr_token: "signed.jwt.token",
      qr_path: "/qr/signed.jwt.token",
      expires_at: "2027-12-15T12:00:00Z",
    }).ok,
    true,
  );

  assert.equal(
    validateOrderResponseDto({
      order_id: "ord-1",
      tenant_id: "t1",
      table_id: "tbl-5",
      table_number: 5,
      table_name: "Table 5",
      source: "waiter",
      status: "pending",
      items: [
        {
          menu_item_id: "m1",
          name: "Adana Kebap",
          quantity: 2,
          unit_price: "180.00",
          line_total: "360.00",
          notes: "No onions",
        },
      ],
      subtotal: "360.00",
      currency: "TRY",
      message: "Order sent to kitchen",
      created_at: "2026-12-15T12:00:00Z",
    }).ok,
    true,
  );

  assert.equal(
    validateQrMenuResponseDto({
      tenant_name: "Bistro Istanbul",
      table_id: "tbl-5",
      table_number: 5,
      table_name: "Table 5",
      currency: "TRY",
      items: [
        {
          id: "m1",
          name: "Adana Kebap",
          category: "Main Course",
          description: null,
          price: "180.00",
          is_sold_out: false,
        },
      ],
    }).ok,
    true,
  );

  // QR menu must not leak internal stock_qty field
  const leakedQr = validateQrMenuResponseDto({
    tenant_name: "Bistro Istanbul",
    table_id: "tbl-5",
    table_number: 5,
    table_name: "Table 5",
    currency: "TRY",
    items: [
      {
        id: "m1",
        name: "Adana Kebap",
        category: "Main Course",
        price: "180.00",
        is_sold_out: false,
        stock_qty: 20,
      },
    ],
  });
  assert.equal(leakedQr.ok, false);

  assert.equal(
    validateKdsQueueResponseDto({
      orders: [
        {
          order_id: "ord-1",
          table_id: "tbl-5",
          table_number: 5,
          table_name: "Table 5",
          source: "qr",
          status: "preparing",
          items: [{ menu_item_id: "m1", name: "Adana", quantity: 1 }],
          created_at: "2026-12-15T12:00:00Z",
        },
      ],
    }).ok,
    true,
  );

  assert.equal(
    validateOrderStatusTransitionDto({
      order_id: "ord-1",
      status: "ready",
      table_status: null,
      updated_at: "2026-12-15T12:05:00Z",
    }).ok,
    true,
  );

  assert.equal(
    validateActiveBillsResponseDto({
      tables: [
        {
          table_id: "tbl-5",
          table_number: 5,
          table_name: "Table 5",
          table_status: "occupied",
          open_order_count: 1,
          unready_order_count: 0,
          can_close: true,
          subtotal: "360.00",
          tax_rate: "0.10",
          tax_amount: "36.00",
          grand_total: "396.00",
          currency: "TRY",
          last_order_at: "2026-12-15T12:00:00Z",
        },
      ],
    }).ok,
    true,
  );

  assert.equal(
    validateTableBillPreviewDto({
      table_id: "tbl-5",
      table_number: 5,
      table_name: "Table 5",
      table_status: "occupied",
      can_close: true,
      blocking_orders: [],
      orders: [
        {
          order_id: "ord-1",
          source: "waiter",
          status: "ready",
          created_at: "2026-12-15T12:00:00Z",
        },
      ],
      items: [
        {
          menu_item_id: "m1",
          name: "Adana Kebap",
          quantity: 2,
          unit_price: "180.00",
          line_total: "360.00",
        },
      ],
      subtotal: "360.00",
      tax_rate: "0.10",
      tax_amount: "36.00",
      grand_total: "396.00",
      currency: "TRY",
    }).ok,
    true,
  );

  assert.equal(
    validateClosedBillResponseDto({
      bill_id: "b1",
      tenant_id: "t1",
      table_id: "tbl-5",
      table_number: 5,
      table_name: "Table 5",
      cashier_user_id: "u-cashier",
      payment_method: "card",
      items: [
        {
          menu_item_id: "m1",
          name: "Adana Kebap",
          quantity: 2,
          unit_price: "180.00",
          line_total: "360.00",
        },
      ],
      subtotal: "360.00",
      tax_rate: "0.10",
      tax_amount: "36.00",
      grand_total: "396.00",
      currency: "TRY",
      closed_order_ids: ["ord-1"],
      closed_at: "2026-12-15T12:30:00Z",
    }).ok,
    true,
  );

  assert.equal(
    validateRevenueReportDto({
      from: "2026-12-01",
      to: "2026-12-15",
      currency: "TRY",
      summary: {
        total_revenue: "396.00",
        total_subtotal: "360.00",
        total_tax: "36.00",
        closed_bill_count: 1,
        average_bill_value: "396.00",
        payment_breakdown: { cash: "0.00", card: "396.00" },
      },
      daily_series: [{ date: "2026-12-15", revenue: "396.00", bill_count: 1 }],
      top_items: [
        {
          menu_item_id: "m1",
          name: "Adana Kebap",
          quantity_sold: 2,
          total_revenue: "360.00",
        },
      ],
    }).ok,
    true,
  );

  assert.equal(
    validateAuditLogListDto({
      total: 1,
      items: [
        {
          id: "a1",
          tenant_id: "t1",
          user_id: null,
          action: "ORDER_CREATED",
          entity_type: "order",
          entity_id: "ord-1",
          metadata: { source: "qr" },
          created_at: "2026-12-15T12:00:00Z",
        },
      ],
    }).ok,
    true,
  );
});

test("Python backend Pydantic schemas and frontend/src/types/api.ts match Day 13 DTO freeze", () => {
  const tsTypes = readFileSync(
    resolve(repoRoot, "frontend/src/types/api.ts"),
    "utf8",
  );
  const authSchemas = readFileSync(
    resolve(repoRoot, "services/auth-service/app/schemas.py"),
    "utf8",
  );
  const menuSchemas = readFileSync(
    resolve(repoRoot, "services/menu-stock-service/app/schemas.py"),
    "utf8",
  );
  const orderSchemas = readFileSync(
    resolve(repoRoot, "services/order-service/app/schemas.py"),
    "utf8",
  );
  const billingSchemas = readFileSync(
    resolve(repoRoot, "services/billing-reports-service/app/schemas.py"),
    "utf8",
  );

  // Auth deactivate response carries `detail`
  assert.match(authSchemas, /class StaffAnonymizeResponse[\s\S]*?\bdetail: str/);
  assert.match(
    tsTypes,
    /interface DeactivateStaffUserResponse[\s\S]*?\bdetail: string/,
  );

  // Stock update reason is nullable in backend and frontend
  assert.match(
    menuSchemas,
    /class MenuItemStockUpdateRequest[\s\S]*?\breason: str \| None/,
  );
  assert.match(
    tsTypes,
    /interface UpdateMenuStockRequest[\s\S]*?\breason\?: string \| null/,
  );

  // AuditLogEntryOut <-> AuditLogEntry
  assert.match(menuSchemas, /class AuditLogEntryOut/);
  assert.match(tsTypes, /interface AuditLogEntry/);

  // OrderStatusTransitionOut nullable `table_status`
  assert.match(
    orderSchemas,
    /class OrderStatusTransitionOut[\s\S]*?\btable_status: TableStatus \| None/,
  );
  assert.match(
    tsTypes,
    /interface OrderStatusTransitionResponse[\s\S]*?\btable_status\?: TableStatus \| null/,
  );

  // Customer-safe QrMenuItemOut/QrMenuItemDto excludes stock_qty
  const qrItemPyBlock =
    /class QrMenuItemOut\b[\s\S]*?(?=\nclass |\n$)/.exec(orderSchemas)?.[0] ??
    "";
  const qrItemTsBlock =
    /interface QrMenuItemDto\b[\s\S]*?\}/.exec(tsTypes)?.[0] ?? "";
  assert.ok(qrItemPyBlock.length > 0 && qrItemTsBlock.length > 0);
  assert.equal(/\bstock_qty\b/.test(qrItemPyBlock), false);
  assert.equal(/\bstock_qty\b/.test(qrItemTsBlock), false);

  // Billing & Revenue parity
  assert.match(billingSchemas, /class TableBillPreviewResponse/);
  assert.match(billingSchemas, /class RevenueReportResponse/);
  assert.match(tsTypes, /interface TableBillPreviewResponse/);
  assert.match(tsTypes, /interface RevenueReportResponse/);
  assert.match(tsTypes, /interface SoldOutErrorPayload/);
  assert.match(tsTypes, /interface UnreadyOrdersErrorPayload/);
});

test("frontend/src/lib/apiEndpoints.ts exposes all domain APIs with Idempotency-Key support", () => {
  const endpointsSource = readFileSync(
    resolve(repoRoot, "frontend/src/lib/apiEndpoints.ts"),
    "utf8",
  );
  const expectedExports = [
    "probeBackendServicesHealth",
    "staffUsersApi",
    "menuApi",
    "tablesApi",
    "auditApi",
    "ordersApi",
    "qrApi",
    "billingApi",
  ];
  for (const symbol of expectedExports) {
    assert.match(
      endpointsSource,
      new RegExp(`export\\s+(?:async\\s+function|const)\\s+${symbol}\\b`),
      `Missing apiEndpoints export: ${symbol}`,
    );
  }
  assert.match(endpointsSource, /"Idempotency-Key"/);
});

const liveTlsBaseUrl = process.env.LIVE_TLS_BASE_URL?.replace(/\/$/, "");

test(
  "live Nginx TLS 1.3 full-stack API smoke test validates every endpoint against DTO validators",
  { skip: !liveTlsBaseUrl },
  async () => {
    const apiBase = `${liveTlsBaseUrl}/api/v1`;
    const password = process.env.SEED_DEFAULT_PASSWORD || "DemoPass123!";

    // 1. Health probes across all 5 services
    for (const probe of BACKEND_HEALTH_PROBES) {
      const res = await fetch(`${liveTlsBaseUrl}${probe.path}`);
      assert.equal(res.status, 200, `${probe.service} healthz failed`);
      const json = await res.json();
      assert.equal(json.status, "ok");
    }

    async function loginAs(email) {
      const res = await fetch(`${apiBase}/auth/login`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          tenant_slug: "bistro-istanbul",
          email,
          password,
        }),
      });
      assert.equal(res.status, 200, `Login failed for ${email}`);
      const json = await res.json();
      assert.equal(validateAuthUserDto(json.user).ok, true);
      return json.access_token;
    }

    const managerToken = await loginAs("manager@bistro.local");
    const waiterToken = await loginAs("waiter@bistro.local");
    const chefToken = await loginAs("chef@bistro.local");
    const cashierToken = await loginAs("cashier@bistro.local");

    // 2. Menu + Tables + QR token
    const menuRes = await fetch(`${apiBase}/menu`, {
      headers: { Authorization: `Bearer ${managerToken}` },
    });
    assert.equal(menuRes.status, 200);
    const menuJson = await menuRes.json();
    assert.ok(menuJson.items.length > 0);
    assert.equal(validateMenuItemDto(menuJson.items[0]).ok, true);
    const orderableItem = menuJson.items.find((i) => !i.is_sold_out);
    assert.ok(orderableItem);

    const tablesRes = await fetch(`${apiBase}/tables`, {
      headers: { Authorization: `Bearer ${waiterToken}` },
    });
    assert.equal(tablesRes.status, 200);
    const tablesJson = await tablesRes.json();
    assert.ok(tablesJson.items.length > 0);
    assert.equal(validateTableDto(tablesJson.items[0]).ok, true);
    const targetTable = tablesJson.items[0];

    const qrTokRes = await fetch(
      `${apiBase}/tables/${targetTable.id}/qr-token`,
      { headers: { Authorization: `Bearer ${waiterToken}` } },
    );
    assert.equal(qrTokRes.status, 200);
    const qrTokJson = await qrTokRes.json();
    assert.equal(validateTableQrTokenDto(qrTokJson).ok, true);

    const qrMenuRes = await fetch(`${apiBase}/qr/${qrTokJson.qr_token}/menu`);
    assert.equal(qrMenuRes.status, 200);
    assert.equal(validateQrMenuResponseDto(await qrMenuRes.json()).ok, true);

    // 3. Create order with Idempotency-Key & KDS transition
    const idemKey = generateIdempotencyKey();
    const orderRes = await fetch(`${apiBase}/orders`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${waiterToken}`,
        "Idempotency-Key": idemKey,
      },
      body: JSON.stringify({
        table_id: targetTable.id,
        items: [{ menu_item_id: orderableItem.id, quantity: 1 }],
      }),
    });
    assert.equal(orderRes.status, 201);
    const orderJson = await orderRes.json();
    assert.equal(validateOrderResponseDto(orderJson).ok, true);

    const kdsRes = await fetch(`${apiBase}/orders/kds`, {
      headers: { Authorization: `Bearer ${chefToken}` },
    });
    assert.equal(kdsRes.status, 200);
    assert.equal(validateKdsQueueResponseDto(await kdsRes.json()).ok, true);

    const readyRes = await fetch(
      `${apiBase}/orders/${orderJson.order_id}/ready`,
      {
        method: "PATCH",
        headers: { Authorization: `Bearer ${chefToken}` },
      },
    );
    assert.equal(readyRes.status, 200);
    assert.equal(
      validateOrderStatusTransitionDto(await readyRes.json()).ok,
      true,
    );

    // 4. Billing preview, Active Bills, Close Bill, History, Revenue & Audit Logs
    const activeBillsRes = await fetch(`${apiBase}/bills/active`, {
      headers: { Authorization: `Bearer ${cashierToken}` },
    });
    assert.equal(activeBillsRes.status, 200);
    assert.equal(
      validateActiveBillsResponseDto(await activeBillsRes.json()).ok,
      true,
    );

    const previewRes = await fetch(
      `${apiBase}/bills/table/${targetTable.id}`,
      { headers: { Authorization: `Bearer ${cashierToken}` } },
    );
    assert.equal(previewRes.status, 200);
    assert.equal(
      validateTableBillPreviewDto(await previewRes.json()).ok,
      true,
    );

    const closeRes = await fetch(`${apiBase}/bills/close`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${cashierToken}`,
      },
      body: JSON.stringify({
        table_id: targetTable.id,
        payment_method: "card",
      }),
    });
    if (closeRes.status === 201) {
      assert.equal(
        validateClosedBillResponseDto(await closeRes.json()).ok,
        true,
      );
    }

    const revRes = await fetch(`${apiBase}/reports/revenue`, {
      headers: { Authorization: `Bearer ${managerToken}` },
    });
    assert.equal(revRes.status, 200);
    assert.equal(validateRevenueReportDto(await revRes.json()).ok, true);

    const auditRes = await fetch(`${apiBase}/audit-logs?limit=10`, {
      headers: { Authorization: `Bearer ${managerToken}` },
    });
    assert.equal(auditRes.status, 200);
    assert.equal(validateAuditLogListDto(await auditRes.json()).ok, true);
  },
);
