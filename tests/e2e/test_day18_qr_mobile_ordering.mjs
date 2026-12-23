import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import {
  PREVIEW_QR_MENU,
  QR_DEMO_TOKEN,
  QR_INVALID_TOKEN_MESSAGE,
  QR_NETWORK_ERROR_MESSAGE,
  QR_RATE_LIMIT_MESSAGE,
  QR_SOLD_OUT_MESSAGE,
  addItemToQrCart,
  buildQrTrackedOrdersStorageKey,
  classifyQrError,
  createTrackedOrderFromResponse,
  getQrOrderStatusMeta,
  isQrDemoToken,
  markQrMenuItemSoldOut,
  mergeQrOrderStatusUpdate,
  pruneSoldOutItemsFromQrCart,
  shouldPollQrOrders,
} from "../../frontend/src/lib/qrCart.ts";

const __dirname = fileURLToPath(new URL(".", import.meta.url));
const repoRoot = resolve(__dirname, "../..");

test("isQrDemoToken matches only demo-token and rejects JWT or tampered tokens", () => {
  assert.equal(isQrDemoToken(QR_DEMO_TOKEN), true);
  assert.equal(isQrDemoToken("  demo-token  "), true);
  assert.equal(isQrDemoToken("eyJhbGciOiJIUzI1NiJ9.payload.sig"), false);
  assert.equal(isQrDemoToken("tampered-token"), false);
  assert.equal(isQrDemoToken(""), false);
  assert.equal(isQrDemoToken(undefined), false);
  assert.equal(isQrDemoToken(null), false);
});

test("classifyQrError sanitizes raw details/stack traces and maps statuses cleanly", () => {
  const leakedTraceback =
    "Traceback (most recent call last): File '/app/qr_router.py', line 56, TokenError: bad sig";

  for (const status of [400, 401, 403, 404]) {
    const err = classifyQrError(status, leakedTraceback);
    assert.equal(err.kind, "invalid_token");
    assert.equal(err.canRetry, false);
    assert.equal(err.message, QR_INVALID_TOKEN_MESSAGE);
    assert.equal(err.message.includes("Traceback"), false);
    assert.equal(err.title.includes("TokenError"), false);
  }

  const rateErr = classifyQrError(429, "AxiosError: Request failed with 429");
  assert.equal(rateErr.kind, "rate_limited");
  assert.equal(rateErr.canRetry, true);
  assert.equal(rateErr.message, QR_RATE_LIMIT_MESSAGE);

  const soldOutErr = classifyQrError(409, "internal db lock", "item-123");
  assert.equal(soldOutErr.kind, "sold_out");
  assert.equal(soldOutErr.canRetry, false);
  assert.equal(soldOutErr.message, QR_SOLD_OUT_MESSAGE);
  assert.equal(soldOutErr.soldOutItemId, "item-123");

  const soldOut400Err = classifyQrError(
    400,
    "This item is currently sold out",
    "item-400",
  );
  assert.equal(soldOut400Err.kind, "sold_out");
  assert.equal(soldOut400Err.canRetry, false);
  assert.equal(soldOut400Err.message, QR_SOLD_OUT_MESSAGE);
  assert.equal(soldOut400Err.soldOutItemId, "item-400");

  for (const status of [0, 500, 502, 503]) {
    const netErr = classifyQrError(status, leakedTraceback);
    assert.equal(netErr.kind, "network");
    assert.equal(netErr.canRetry, true);
    assert.equal(netErr.message, QR_NETWORK_ERROR_MESSAGE);
    assert.equal(netErr.message.includes("Traceback"), false);
  }

  const unknownErr = classifyQrError(418, "teapot internals");
  assert.equal(unknownErr.kind, "unknown");
  assert.equal(unknownErr.canRetry, true);
  assert.equal(unknownErr.message, QR_NETWORK_ERROR_MESSAGE);
});

test("getQrOrderStatusMeta and shouldPollQrOrders cover all 6 OrderStatus states", () => {
  assert.equal(getQrOrderStatusMeta("pending").stepIndex, 0);
  assert.equal(getQrOrderStatusMeta("pending").isTerminal, false);
  assert.equal(getQrOrderStatusMeta("preparing").stepIndex, 1);
  assert.equal(getQrOrderStatusMeta("preparing").isTerminal, false);
  assert.equal(getQrOrderStatusMeta("ready").stepIndex, 2);
  assert.equal(getQrOrderStatusMeta("ready").isTerminal, false);
  assert.equal(getQrOrderStatusMeta("delivered").stepIndex, 3);
  assert.equal(getQrOrderStatusMeta("delivered").isTerminal, true);
  assert.equal(getQrOrderStatusMeta("paid").stepIndex, 3);
  assert.equal(getQrOrderStatusMeta("paid").isTerminal, true);
  assert.equal(getQrOrderStatusMeta("cancelled").stepIndex, -1);
  assert.equal(getQrOrderStatusMeta("cancelled").isTerminal, true);

  assert.equal(shouldPollQrOrders([]), false);
  assert.equal(
    shouldPollQrOrders([{ status: "delivered" }, { status: "paid" }]),
    false,
  );
  assert.equal(shouldPollQrOrders([{ status: "cancelled" }]), false);
  assert.equal(
    shouldPollQrOrders([{ status: "delivered" }, { status: "preparing" }]),
    true,
  );
  assert.equal(shouldPollQrOrders([{ status: "ready" }]), true);
});

test("createTrackedOrderFromResponse and mergeQrOrderStatusUpdate update immutably without float drift", () => {
  const response = {
    order_id: "ord-qr-001",
    tenant_id: "t-1",
    table_id: "tbl-5",
    table_number: 5,
    table_name: "Table 5",
    source: "qr",
    status: "pending",
    items: [
      {
        menu_item_id: "m-1",
        name: "Adana Kebap",
        quantity: 1,
        unit_price: "0.10",
        line_total: "0.10",
        notes: "Extra spicy",
      },
    ],
    subtotal: "0.10",
    currency: "TRY",
    message: "Your order has been sent to the kitchen",
    created_at: "2026-12-20T10:00:00.000Z",
  };

  const tracked = createTrackedOrderFromResponse(response);
  assert.equal(tracked.updated_at, response.created_at);
  response.items[0].name = "Mutated";
  assert.equal(tracked.items[0].name, "Adana Kebap");

  const orders = [tracked];
  const unchanged = mergeQrOrderStatusUpdate(orders, {
    order_id: "unknown-id",
    status: "ready",
    items: [],
    updated_at: "2026-12-20T10:05:00.000Z",
  });
  assert.equal(unchanged, orders);

  const merged = mergeQrOrderStatusUpdate(orders, {
    order_id: "ord-qr-001",
    status: "preparing",
    items: [
      {
        menu_item_id: "m-1",
        name: "Adana Kebap",
        quantity: 1,
        unit_price: "0.10",
        line_total: "0.10",
        notes: "Extra spicy",
      },
      {
        menu_item_id: "m-2",
        name: "Ayran",
        quantity: 1,
        unit_price: "0.20",
        line_total: "0.20",
        notes: null,
      },
    ],
    updated_at: "2026-12-20T10:04:00.000Z",
  });
  assert.notEqual(merged, orders);
  assert.equal(orders[0].status, "pending");
  assert.equal(merged[0].status, "preparing");
  assert.equal(merged[0].subtotal, "0.30");
  assert.equal(merged[0].updated_at, "2026-12-20T10:04:00.000Z");
});

test("markQrMenuItemSoldOut and pruneSoldOutItemsFromQrCart handle 409 conflicts immutably", () => {
  const adana = PREVIEW_QR_MENU.items.find((i) => i.name === "Adana Kebap");
  const ayran = PREVIEW_QR_MENU.items.find((i) => i.name === "Ayran");
  assert.ok(adana && ayran);

  assert.equal(markQrMenuItemSoldOut(null, adana.id), null);
  assert.equal(
    markQrMenuItemSoldOut(PREVIEW_QR_MENU, "missing-id"),
    PREVIEW_QR_MENU,
  );

  const updatedMenu = markQrMenuItemSoldOut(PREVIEW_QR_MENU, adana.id);
  assert.notEqual(updatedMenu, PREVIEW_QR_MENU);
  assert.equal(adana.is_sold_out, false);
  assert.equal(
    updatedMenu.items.find((i) => i.id === adana.id)?.is_sold_out,
    true,
  );
  assert.equal(markQrMenuItemSoldOut(updatedMenu, adana.id), updatedMenu);

  let cart = addItemToQrCart([], adana, 1).items;
  cart = addItemToQrCart(cart, ayran, 2).items;
  const pruned = pruneSoldOutItemsFromQrCart(cart, updatedMenu.items);
  assert.deepEqual(pruned.removedNames, ["Adana Kebap"]);
  assert.deepEqual(
    pruned.items.map((line) => line.name),
    ["Ayran"],
  );

  const noOp = pruneSoldOutItemsFromQrCart(pruned.items, updatedMenu.items);
  assert.equal(noOp.items, pruned.items);
  assert.deepEqual(noOp.removedNames, []);
});

test("buildQrTrackedOrdersStorageKey hashes JWT tokens deterministically without leaking token", () => {
  const jwt =
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJ0YWJsZS01In0.signatureSecretXYZ";
  const keyA = buildQrTrackedOrdersStorageKey(jwt);
  const keyB = buildQrTrackedOrdersStorageKey(`  ${jwt}  `);
  const keyOther = buildQrTrackedOrdersStorageKey(`${jwt}-other`);

  assert.equal(keyA, keyB);
  assert.notEqual(keyA, keyOther);
  assert.match(keyA, /^crm_qr_orders_[0-9a-f]{8}$/);
  assert.equal(keyA.includes("eyJhbGci"), false);
  assert.equal(keyA.includes("signatureSecretXYZ"), false);
});

test("useQrOrdering hook, QR UI components, QrShell, and RouteViews satisfy Day 18 contracts", () => {
  const hookSource = readFileSync(
    resolve(repoRoot, "frontend/src/hooks/useQrOrdering.ts"),
    "utf8",
  );
  assert.match(hookSource, /qrApi\.getMenu\(/);
  assert.match(hookSource, /qrApi\.createOrder\(/);
  assert.match(hookSource, /qrApi\.getOrderStatus\(/);
  assert.match(hookSource, /\bgenerateIdempotencyKey\b/);
  assert.match(hookSource, /\bclassifyQrError\b/);
  assert.match(hookSource, /\bQR_STATUS_POLL_INTERVAL_MS\b/);
  assert.match(hookSource, /\bisQrDemoToken\b/);
  assert.match(hookSource, /err\.status === 409/);
  assert.match(hookSource, /err\.status === 400/);
  assert.match(hookSource, /sold out/);
  assert.match(hookSource, /sessionStorage/);

  const hooksBarrel = readFileSync(
    resolve(repoRoot, "frontend/src/hooks/index.ts"),
    "utf8",
  );
  assert.match(hooksBarrel, /\buseQrOrdering\b/);

  const invalidView = readFileSync(
    resolve(repoRoot, "frontend/src/components/qr/QrInvalidTokenView.tsx"),
    "utf8",
  );
  assert.match(invalidView, /data-testid="qr-invalid-token-error"/);
  assert.match(invalidView, /role="alert"/);
  assert.match(invalidView, /overflow-x-hidden|break-words/);

  const statusPanel = readFileSync(
    resolve(repoRoot, "frontend/src/components/qr/QrOrderStatusPanel.tsx"),
    "utf8",
  );
  assert.match(statusPanel, /data-testid="qr-order-status-panel"/);
  assert.match(statusPanel, /data-testid="qr-tracked-order"/);
  assert.match(statusPanel, /data-order-status/);
  assert.match(statusPanel, /Auto-updating/);

  const qrBarrel = readFileSync(
    resolve(repoRoot, "frontend/src/components/qr/index.ts"),
    "utf8",
  );
  assert.match(qrBarrel, /\bQrInvalidTokenView\b/);
  assert.match(qrBarrel, /\bQrOrderStatusPanel\b/);

  const layoutSource = readFileSync(
    resolve(repoRoot, "frontend/src/components/qr/QrMobileMenuLayout.tsx"),
    "utf8",
  );
  assert.match(layoutSource, /\bQrInvalidTokenView\b/);
  assert.match(layoutSource, /\bQrOrderStatusPanel\b/);
  assert.match(layoutSource, /overflow-x-(?:hidden|clip)/);
  assert.match(layoutSource, /min-w-0/);
  assert.match(layoutSource, /overflow-x-auto/);
  assert.match(layoutSource, /flex-wrap/);

  const qrShellSource = readFileSync(
    resolve(repoRoot, "frontend/src/components/QrShell.tsx"),
    "utf8",
  );
  assert.match(qrShellSource, /max-w-2xl/);
  assert.match(qrShellSource, /overflow-x-(?:hidden|clip)/);

  const routeViewsSource = readFileSync(
    resolve(repoRoot, "frontend/src/pages/RouteViews.tsx"),
    "utf8",
  );
  assert.match(routeViewsSource, /\buseQrOrdering\b/);
  assert.match(routeViewsSource, /\bQrMobileMenuLayout\b/);
  assert.match(routeViewsSource, /\bQR_ORDER_CONFIRMED_MESSAGE\b/);
  assert.match(
    routeViewsSource,
    /tokenLabel=\{mode === "preview" \? "demo-token" : null\}/,
  );
});
