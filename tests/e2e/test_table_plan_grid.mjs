import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import {
  PREVIEW_TABLES,
  TABLE_STATUS_META,
  applyTableStatusEvent,
  computeTableStatusSummary,
  filterTables,
  formatTableCurrency,
  sortTablesByNumber,
} from "../../frontend/src/lib/tablePlan.ts";

const __dirname = dirname(fileURLToPath(import.meta.url));
const repoRoot = resolve(__dirname, "../..");

test("TABLE_STATUS_META defines Green Empty, Blue Occupied, and Yellow Awaiting Order per FR-5", () => {
  assert.equal(TABLE_STATUS_META.empty.colorName, "Green");
  assert.equal(TABLE_STATUS_META.empty.label, "Empty");
  assert.equal(TABLE_STATUS_META.occupied.colorName, "Blue");
  assert.equal(TABLE_STATUS_META.occupied.label, "Occupied");
  assert.equal(TABLE_STATUS_META.awaiting_order.colorName, "Yellow");
  assert.equal(TABLE_STATUS_META.awaiting_order.label, "Awaiting Order");
});

test("sortTablesByNumber sorts ascending by table_number without mutating input", () => {
  const input = [
    { id: "t-10", table_number: 10, name: "Table 10" },
    { id: "t-2", table_number: 2, name: "Table 2" },
    { id: "t-5", table_number: 5, name: "Window 5" },
    { id: "t-1", table_number: 1, name: "Table 1" },
  ];
  const snapshot = [...input];
  const sorted = sortTablesByNumber(input);

  assert.deepEqual(
    sorted.map((t) => t.table_number),
    [1, 2, 5, 10],
  );
  assert.deepEqual(input, snapshot);
});

test("computeTableStatusSummary aggregates totals across custom lists and PREVIEW_TABLES", () => {
  const summary = computeTableStatusSummary(PREVIEW_TABLES);
  assert.equal(summary.total, 12);
  assert.equal(summary.empty, 5);
  assert.equal(summary.occupied, 4);
  assert.equal(summary.awaiting_order, 3);
  assert.equal(
    summary.empty + summary.occupied + summary.awaiting_order,
    summary.total,
  );
});

test("filterTables filters by status pill and case-insensitive search query", () => {
  assert.equal(filterTables(PREVIEW_TABLES, { statusFilter: "all" }).length, 12);
  assert.equal(filterTables(PREVIEW_TABLES, { statusFilter: "empty" }).length, 5);
  assert.equal(
    filterTables(PREVIEW_TABLES, { statusFilter: "occupied" }).length,
    4,
  );
  assert.equal(
    filterTables(PREVIEW_TABLES, { statusFilter: "awaiting_order" }).length,
    3,
  );

  const windowMatches = filterTables(PREVIEW_TABLES, { search: "window" });
  assert.deepEqual(
    windowMatches.map((t) => t.table_number),
    [5],
  );

  const patioOccupied = filterTables(PREVIEW_TABLES, {
    statusFilter: "occupied",
    search: "PATIO 8",
  });
  assert.deepEqual(
    patioOccupied.map((t) => t.table_number),
    [8],
  );

  const tableThree = filterTables(PREVIEW_TABLES, { search: "table 3" });
  assert.deepEqual(
    tableThree.map((t) => t.table_number),
    [3],
  );
});

test("applyTableStatusEvent immutably updates matching table and preserves reference when unmatched", () => {
  const original = [
    {
      id: "tbl-1",
      table_number: 1,
      name: "Table 1",
      capacity: 2,
      status: "empty",
      qr_version: 1,
      updated_at: "2026-12-12T10:00:00Z",
    },
    {
      id: "tbl-5",
      table_number: 5,
      name: "Table 5",
      capacity: 4,
      status: "occupied",
      qr_version: 1,
      updated_at: "2026-12-12T10:05:00Z",
    },
  ];

  const unchanged = applyTableStatusEvent(original, {
    event: "table_status_changed",
    tenant_id: "tenant-1",
    table_id: "tbl-missing",
    table_number: 99,
    status: "awaiting_order",
    timestamp: "2026-12-12T10:10:00Z",
  });
  assert.equal(unchanged, original);

  const updated = applyTableStatusEvent(original, {
    event: "table_status_changed",
    tenant_id: "tenant-1",
    table_id: "tbl-5",
    table_number: 5,
    status: "awaiting_order",
    timestamp: "2026-12-12T10:15:00Z",
  });
  assert.notEqual(updated, original);
  assert.equal(updated[0], original[0]);
  assert.equal(updated[1].status, "awaiting_order");
  assert.equal(updated[1].updated_at, "2026-12-12T10:15:00Z");
  assert.equal(original[1].status, "occupied");
});

test("formatTableCurrency preserves decimal string precision without float drift", () => {
  assert.equal(formatTableCurrency("495.00", "TRY"), "495.00 TRY");
  assert.equal(formatTableCurrency(" 840.50 ", "USD"), "840.50 USD");
  assert.equal(formatTableCurrency(""), "0.00 TRY");
});

test("TablePlanGrid component, barrel, and WaiterView integrate UI primitives and state hooks", () => {
  const gridSource = readFileSync(
    resolve(repoRoot, "frontend/src/components/waiter/TablePlanGrid.tsx"),
    "utf8",
  );
  assert.match(gridSource, /export\s+function\s+TablePlanGrid\b/);
  assert.match(gridSource, /\bTableStatusBadge\b/);
  assert.match(gridSource, /\bTableGridSkeleton\b/);
  assert.match(gridSource, /\bErrorState\b/);
  assert.match(gridSource, /\bEmptyState\b/);
  assert.match(gridSource, /data-table-status/);

  const barrelSource = readFileSync(
    resolve(repoRoot, "frontend/src/components/waiter/index.ts"),
    "utf8",
  );
  assert.match(barrelSource, /\bTablePlanGrid\b/);

  const routeViewsSource = readFileSync(
    resolve(repoRoot, "frontend/src/pages/RouteViews.tsx"),
    "utf8",
  );
  assert.match(routeViewsSource, /\bTablePlanGrid\b/);
  assert.match(routeViewsSource, /\bPREVIEW_TABLES\b/);
});
