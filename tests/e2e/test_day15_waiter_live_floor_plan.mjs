import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import {
  applyLiveNewOrderToTables,
  applyLiveOrderReadyToTables,
  applyLiveTableStatusEvent,
  applyTableBillPreview,
  clearTableReadyAlert,
  getBillPreviewFetchTargetIds,
  mergeTablesWithSnapshotAndBills,
} from "../../frontend/src/lib/tablePlan.ts";

const __dirname = dirname(fileURLToPath(import.meta.url));
const repoRoot = resolve(__dirname, "../..");

function makeTable(tableNumber, status = "empty") {
  return {
    id: `tbl-${tableNumber}`,
    table_number: tableNumber,
    name: `Table ${tableNumber}`,
    capacity: 4,
    status,
    qr_version: 1,
    updated_at: "2026-12-18T10:00:00Z",
  };
}

function makeBillPreview(tableNumber, status = "occupied") {
  return {
    table_id: `tbl-${tableNumber}`,
    table_number: tableNumber,
    table_name: `Table ${tableNumber}`,
    table_status: status,
    can_close: status !== "awaiting_order",
    blocking_orders:
      status === "awaiting_order"
        ? [{ order_id: "ord-1", status: "preparing", created_at: "2026-12-18T10:01:00Z" }]
        : [],
    orders: [
      {
        order_id: "ord-1",
        source: "waiter",
        status: status === "awaiting_order" ? "preparing" : "ready",
        created_at: "2026-12-18T10:01:00Z",
      },
    ],
    items: [
      {
        menu_item_id: "item-1",
        name: "Adana Kebap",
        quantity: 2,
        unit_price: "250.00",
        line_total: "500.00",
      },
    ],
    subtotal: "500.00",
    tax_rate: "0.10",
    tax_amount: "50.00",
    grand_total: "550.00",
    currency: "TRY",
  };
}

test("mergeTablesWithSnapshotAndBills prioritizes bill previews, then active bills, then snapshot counts, and sorts tables", () => {
  const rawTables = [makeTable(5, "awaiting_order"), makeTable(1, "empty"), makeTable(2, "occupied")];
  const snapshotTables = [
    { ...makeTable(1, "empty"), active_order_count: 0, ready_order_count: 0, unready_order_count: 0 },
    { ...makeTable(2, "occupied"), active_order_count: 1, ready_order_count: 1, unready_order_count: 0 },
    { ...makeTable(5, "awaiting_order"), active_order_count: 2, ready_order_count: 0, unready_order_count: 2 },
  ];
  const activeBills = [
    {
      table_id: "tbl-5",
      table_number: 5,
      table_name: "Table 5",
      table_status: "awaiting_order",
      open_order_count: 2,
      unready_order_count: 2,
      can_close: false,
      subtotal: "300.00",
      tax_rate: "0.10",
      tax_amount: "30.00",
      grand_total: "330.00",
      currency: "TRY",
      last_order_at: "2026-12-18T10:02:00Z",
    },
  ];
  const billPreviews = {
    "tbl-2": makeBillPreview(2, "occupied"),
  };

  const merged = mergeTablesWithSnapshotAndBills(rawTables, {
    snapshotTables,
    activeBills,
    billPreviews,
  });

  assert.deepEqual(
    merged.map((t) => t.table_number),
    [1, 2, 5],
  );
  assert.equal(merged[0].billSummary, null);
  assert.equal(merged[0].hasReadyAlert, false);

  assert.equal(merged[1].billSummary?.grand_total, "550.00");
  assert.equal(merged[1].billSummary?.open_order_count, 1);
  assert.equal(merged[1].hasReadyAlert, true);

  assert.equal(merged[2].billSummary?.grand_total, "330.00");
  assert.equal(merged[2].billSummary?.unready_order_count, 2);
  assert.equal(merged[2].hasReadyAlert, false);
});

test("mergeTablesWithSnapshotAndBills falls back cleanly when activeBills is omitted (Waiter RBAC)", () => {
  const rawTables = [makeTable(3, "awaiting_order")];
  const snapshotTables = [
    { ...makeTable(3, "awaiting_order"), active_order_count: 1, ready_order_count: 0, unready_order_count: 1 },
  ];

  const merged = mergeTablesWithSnapshotAndBills(rawTables, { snapshotTables });
  assert.equal(merged[0].billSummary?.open_order_count, 1);
  assert.equal(merged[0].billSummary?.unready_order_count, 1);
  assert.equal(merged[0].billSummary?.grand_total, "0.00");
});

test("live WebSocket floor-plan reducers handle new_order, order_ready, table_status_changed, preview updates, and clearTableReadyAlert", () => {
  let tables = [
    { ...makeTable(1, "empty"), billSummary: null, hasReadyAlert: false },
    { ...makeTable(2, "occupied"), billSummary: null, hasReadyAlert: false },
  ];

  tables = applyLiveNewOrderToTables(tables, {
    event: "new_order",
    tenant_id: "t-1",
    order_id: "ord-9",
    table_id: "tbl-1",
    table_number: 1,
    table_name: "Table 1",
    source: "qr",
    status: "pending",
    items: [{ menu_item_id: "m-1", name: "Soup", quantity: 1 }],
    created_at: "2026-12-18T10:05:00Z",
  });
  assert.equal(tables[0].status, "awaiting_order");
  assert.equal(tables[0].billSummary?.open_order_count, 1);
  assert.equal(tables[0].billSummary?.unready_order_count, 1);

  tables = applyLiveOrderReadyToTables(tables, {
    event: "order_ready",
    tenant_id: "t-1",
    order_id: "ord-9",
    table_id: "tbl-1",
    table_number: 1,
    table_name: "Table 1",
    status: "ready",
    timestamp: "2026-12-18T10:10:00Z",
  });
  assert.equal(tables[0].hasReadyAlert, true);
  assert.equal(tables[0].billSummary?.unready_order_count, 0);

  tables = applyTableBillPreview(tables, makeBillPreview(1, "occupied"));
  assert.equal(tables[0].status, "occupied");
  assert.equal(tables[0].billSummary?.grand_total, "550.00");
  assert.equal(tables[0].hasReadyAlert, true);

  tables = clearTableReadyAlert(tables, "tbl-1");
  assert.equal(tables[0].hasReadyAlert, false);

  tables = applyLiveTableStatusEvent(tables, {
    event: "table_status_changed",
    tenant_id: "t-1",
    table_id: "tbl-1",
    table_number: 1,
    status: "empty",
    timestamp: "2026-12-18T10:20:00Z",
  });
  assert.equal(tables[0].status, "empty");
  assert.equal(tables[0].billSummary, null);
  assert.equal(tables[0].hasReadyAlert, false);

  assert.deepEqual(getBillPreviewFetchTargetIds(tables), ["tbl-2"]);
});

test("Day 15 live floor plan contracts, Waiter RBAC guard, and component wiring exist", () => {
  const apiTypesSrc = readFileSync(
    resolve(repoRoot, "frontend/src/types/api.ts"),
    "utf8",
  );
  assert.match(apiTypesSrc, /export\s+interface\s+SnapshotTableDto\b/);
  assert.match(apiTypesSrc, /export\s+interface\s+RealtimeSnapshotResponse\b/);

  const endpointsSrc = readFileSync(
    resolve(repoRoot, "frontend/src/lib/apiEndpoints.ts"),
    "utf8",
  );
  assert.match(endpointsSrc, /getSnapshot\(/);
  assert.ok(endpointsSrc.includes('"/orders/snapshot"'));

  const hookSrc = readFileSync(
    resolve(repoRoot, "frontend/src/hooks/useWaiterFloorPlan.ts"),
    "utf8",
  );
  assert.match(hookSrc, /export\s+function\s+useWaiterFloorPlan\b/);
  assert.match(hookSrc, /tablesApi\.list\(\)/);
  assert.match(hookSrc, /tablesApi\.update\(/);
  assert.match(hookSrc, /ordersApi\.getSnapshot\(/);
  assert.match(hookSrc, /billingApi\.getTablePreview\(/);
  assert.match(hookSrc, /user\?\.role\s*===\s*"manager"\s*\|\|\s*user\?\.role\s*===\s*"cashier"/);
  assert.match(hookSrc, /table_status_changed/);
  assert.match(hookSrc, /new_order/);
  assert.match(hookSrc, /order_ready/);
  assert.match(hookSrc, /reconnectCount/);

  const detailPanelSrc = readFileSync(
    resolve(repoRoot, "frontend/src/components/waiter/TableDetailPanel.tsx"),
    "utf8",
  );
  assert.match(detailPanelSrc, /export\s+function\s+TableDetailPanel\b/);
  assert.match(detailPanelSrc, /data-testid="waiter-table-detail"/);
  assert.match(detailPanelSrc, /Mark Delivered/);

  const waiterBarrelSrc = readFileSync(
    resolve(repoRoot, "frontend/src/components/waiter/index.ts"),
    "utf8",
  );
  assert.match(waiterBarrelSrc, /\bTableDetailPanel\b/);
  assert.match(waiterBarrelSrc, /\bTablePlanGrid\b/);

  const routeViewsSrc = readFileSync(
    resolve(repoRoot, "frontend/src/pages/RouteViews.tsx"),
    "utf8",
  );
  assert.match(routeViewsSrc, /\buseWaiterFloorPlan\b/);
  assert.match(routeViewsSrc, /\bTableDetailPanel\b/);
  assert.match(routeViewsSrc, /\bTablePlanGrid\b/);
  assert.match(routeViewsSrc, /\bPREVIEW_TABLES\b/);
});
