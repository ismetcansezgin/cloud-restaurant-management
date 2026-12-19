import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import {
  applyKdsOrderCancelledEvent,
  applyKdsOrderReadyEvent,
  computeKdsDeliveryLatencyMs,
  filterKdsOrders,
  normalizeSnapshotKdsOrders,
  updateKdsOrderStatus,
} from "../../frontend/src/lib/kdsTicket.ts";

const __dirname = fileURLToPath(new URL(".", import.meta.url));
const repoRoot = resolve(__dirname, "../..");

function makeOrder(overrides = {}) {
  return {
    order_id: "00000000-0000-4000-8000-000000000001",
    table_id: "00000000-0000-4000-8000-000000000101",
    table_number: 1,
    table_name: "Table 1",
    source: "waiter",
    status: "pending",
    items: [
      {
        menu_item_id: "00000000-0000-4000-8000-000000000201",
        name: "Adana Kebap",
        quantity: 2,
        notes: null,
      },
    ],
    created_at: "2026-12-19T12:00:00.000Z",
    ...overrides,
  };
}

test("filterKdsOrders filters by source and status while preserving strict FIFO order", () => {
  const orders = [
    makeOrder({
      order_id: "ord-3",
      source: "qr",
      status: "pending",
      created_at: "2026-12-19T12:10:00.000Z",
    }),
    makeOrder({
      order_id: "ord-1",
      source: "waiter",
      status: "preparing",
      created_at: "2026-12-19T12:01:00.000Z",
    }),
    makeOrder({
      order_id: "ord-2",
      source: "qr",
      status: "preparing",
      created_at: "2026-12-19T12:05:00.000Z",
    }),
    makeOrder({
      order_id: "ord-4",
      source: "waiter",
      status: "pending",
      created_at: "2026-12-19T12:12:00.000Z",
    }),
  ];

  assert.deepEqual(
    filterKdsOrders(orders).map((o) => o.order_id),
    ["ord-1", "ord-2", "ord-3", "ord-4"],
  );
  assert.deepEqual(
    filterKdsOrders(orders, { sourceFilter: "qr" }).map((o) => o.order_id),
    ["ord-2", "ord-3"],
  );
  assert.deepEqual(
    filterKdsOrders(orders, { sourceFilter: "waiter" }).map((o) => o.order_id),
    ["ord-1", "ord-4"],
  );
  assert.deepEqual(
    filterKdsOrders(orders, { statusFilter: "pending" }).map((o) => o.order_id),
    ["ord-3", "ord-4"],
  );
  assert.deepEqual(
    filterKdsOrders(orders, { sourceFilter: "qr", statusFilter: "preparing" }).map(
      (o) => o.order_id,
    ),
    ["ord-2"],
  );
});

test("updateKdsOrderStatus transitions immutably without altering FIFO order", () => {
  const orders = [
    makeOrder({
      order_id: "ord-1",
      status: "pending",
      created_at: "2026-12-19T12:01:00.000Z",
    }),
    makeOrder({
      order_id: "ord-2",
      status: "pending",
      created_at: "2026-12-19T12:02:00.000Z",
    }),
  ];

  const updated = updateKdsOrderStatus(orders, "ord-1", "preparing");
  assert.notEqual(updated, orders);
  assert.equal(orders[0].status, "pending");
  assert.equal(updated[0].status, "preparing");
  assert.deepEqual(
    updated.map((o) => o.order_id),
    ["ord-1", "ord-2"],
  );

  assert.equal(updateKdsOrderStatus(updated, "ord-1", "preparing"), updated);
  assert.equal(updateKdsOrderStatus(updated, "missing-id", "preparing"), updated);
});

test("applyKdsOrderReadyEvent and applyKdsOrderCancelledEvent remove tickets immutably", () => {
  const orders = [
    makeOrder({ order_id: "ord-1", table_number: 1 }),
    makeOrder({ order_id: "ord-2", table_number: 2 }),
  ];

  const afterReady = applyKdsOrderReadyEvent(orders, {
    event: "order_ready",
    tenant_id: "t-1",
    order_id: "ord-1",
    table_id: "tbl-1",
    table_number: 1,
    table_name: "Table 1",
    status: "ready",
    timestamp: "2026-12-19T12:15:00.000Z",
  });
  assert.notEqual(afterReady, orders);
  assert.deepEqual(
    afterReady.map((o) => o.order_id),
    ["ord-2"],
  );
  assert.equal(
    applyKdsOrderReadyEvent(afterReady, {
      event: "order_ready",
      tenant_id: "t-1",
      order_id: "unknown",
      table_id: "tbl-9",
      table_number: 9,
      table_name: "Table 9",
      status: "ready",
      timestamp: "2026-12-19T12:15:00.000Z",
    }),
    afterReady,
  );

  const afterCancel = applyKdsOrderCancelledEvent(afterReady, {
    event: "order_cancelled",
    tenant_id: "t-1",
    order_id: "ord-2",
    table_id: "tbl-2",
    table_number: 2,
    reason: "Guest left",
    timestamp: "2026-12-19T12:16:00.000Z",
  });
  assert.deepEqual(afterCancel, []);
  assert.equal(
    applyKdsOrderCancelledEvent(afterReady, {
      event: "order_cancelled",
      tenant_id: "t-1",
      order_id: "unknown",
      table_id: "tbl-9",
      table_number: 9,
      reason: "Test",
      timestamp: "2026-12-19T12:16:00.000Z",
    }),
    afterReady,
  );
});

test("computeKdsDeliveryLatencyMs tracks sub-second latency and handles clock skew / invalid input", () => {
  const createdAt = "2026-12-19T12:00:00.000Z";
  const createdMs = Date.parse(createdAt);

  assert.equal(computeKdsDeliveryLatencyMs(createdAt, createdMs + 420), 420);
  assert.equal(computeKdsDeliveryLatencyMs(createdAt, createdMs - 250), 0);
  assert.equal(computeKdsDeliveryLatencyMs("not-a-date", createdMs), null);
  assert.equal(computeKdsDeliveryLatencyMs(createdAt, Number.NaN), null);
});

test("normalizeSnapshotKdsOrders keeps only pending/preparing tickets sorted FIFO", () => {
  const snapshotOrders = [
    makeOrder({
      order_id: "ord-ready",
      status: "ready",
      created_at: "2026-12-19T12:00:00.000Z",
    }),
    makeOrder({
      order_id: "ord-late",
      status: "pending",
      created_at: "2026-12-19T12:08:00.000Z",
    }),
    makeOrder({
      order_id: "ord-delivered",
      status: "delivered",
      created_at: "2026-12-19T11:55:00.000Z",
    }),
    makeOrder({
      order_id: "ord-early",
      status: "preparing",
      created_at: "2026-12-19T12:02:00.000Z",
    }),
    makeOrder({
      order_id: "ord-cancelled",
      status: "cancelled",
      created_at: "2026-12-19T12:01:00.000Z",
    }),
  ];

  const normalized = normalizeSnapshotKdsOrders(snapshotOrders);
  assert.deepEqual(
    normalized.map((o) => ({ id: o.order_id, status: o.status })),
    [
      { id: "ord-early", status: "preparing" },
      { id: "ord-late", status: "pending" },
    ],
  );
  // Clones line items so mutating snapshot input cannot mutate queue state.
  snapshotOrders[3].items[0].name = "Mutated";
  assert.equal(normalized[0].items[0].name, "Adana Kebap");
});

test("useKdsQueue hook and barrel export wire live KDS REST APIs and WebSocket events", () => {
  const hookSource = readFileSync(
    resolve(repoRoot, "frontend/src/hooks/useKdsQueue.ts"),
    "utf8",
  );
  assert.match(hookSource, /ordersApi\.listKdsQueue\(/);
  assert.match(hookSource, /ordersApi\.getSnapshot\(\["kds"\]\)/);
  assert.match(hookSource, /ordersApi\.markPreparing\(/);
  assert.match(hookSource, /ordersApi\.markReady\(/);
  assert.match(hookSource, /"new_order"/);
  assert.match(hookSource, /"order_ready"/);
  assert.match(hookSource, /"order_cancelled"/);
  assert.match(hookSource, /reconnectCount/);
  assert.match(hookSource, /updatingOrderIds/);

  const barrelSource = readFileSync(
    resolve(repoRoot, "frontend/src/hooks/index.ts"),
    "utf8",
  );
  assert.match(barrelSource, /\buseKdsQueue\b/);
});

test("RouteViews KdsView wires live queue hook and gates Simulate New Order to preview mode", () => {
  const routeViewsSource = readFileSync(
    resolve(repoRoot, "frontend/src/pages/RouteViews.tsx"),
    "utf8",
  );
  assert.match(routeViewsSource, /\buseKdsQueue\b/);
  assert.match(routeViewsSource, /\bKdsTicketCard\b/);
  assert.match(routeViewsSource, /\bKdsAudioControls\b/);
  assert.match(routeViewsSource, /\bcreateKdsAudioAlert\b/);
  assert.match(routeViewsSource, /isUpdating=\{updatingOrderIds\.has\(/);
  assert.match(routeViewsSource, /data-testid="kds-sync-toolbar"/);
  assert.match(routeViewsSource, /data-testid="kds-ticket-grid"/);

  // Confirm Simulate New Order is inside the else (preview) branch of `mode === "live"`.
  const modeBranchIndex = routeViewsSource.indexOf('mode === "live" ? (');
  const simulateIndex = routeViewsSource.indexOf("Simulate New Order");
  assert.ok(modeBranchIndex !== -1, 'Expected `mode === "live" ? (` branch in RouteViews.tsx');
  assert.ok(
    simulateIndex > modeBranchIndex,
    "Expected Simulate New Order button to render only in preview mode branch",
  );
});

test("PR #60 static contracts for KDS audio autoplay and pulsing cards remain intact", () => {
  const controlsSource = readFileSync(
    resolve(repoRoot, "frontend/src/components/kds/KdsAudioControls.tsx"),
    "utf8",
  );
  for (const token of [
    'aria-label="Kitchen audio unlock prompt"',
    "Enable Kitchen Sound Alerts",
    "Audio Locked",
    "Sound On",
    "Muted",
    "Mute Alerts",
    "Unmute Alerts",
    "Test Chime",
    "showAutoplayBanner",
  ]) {
    assert.ok(controlsSource.includes(token), `Missing ${token} in KdsAudioControls.tsx`);
  }

  const audioSource = readFileSync(
    resolve(repoRoot, "frontend/src/lib/kdsAudioAlert.ts"),
    "utf8",
  );
  for (const token of [
    'KDS_AUDIO_MUTE_STORAGE_KEY = "crm_kds_audio_muted"',
    "AudioContext",
    "webkitAudioContext",
    "ctx.resume()",
    "createOscillator()",
    "createGain()",
    "new_order:",
    "urgent:",
    "659.25",
    "880.0",
    "dispose()",
  ]) {
    assert.ok(audioSource.includes(token), `Missing ${token} in kdsAudioAlert.ts`);
  }

  const cardSource = readFileSync(
    resolve(repoRoot, "frontend/src/components/kds/KdsTicketCard.tsx"),
    "utf8",
  );
  for (const token of [
    "isNewPulse",
    "animate-pulse",
    "ring-2",
    "data-order-id",
    "data-order-source",
    "data-urgency",
  ]) {
    assert.ok(cardSource.includes(token), `Missing ${token} in KdsTicketCard.tsx`);
  }
});
