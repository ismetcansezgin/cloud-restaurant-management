import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import {
  LOW_STOCK_THRESHOLD,
  PREVIEW_MANAGER_MENU,
  PREVIEW_MANAGER_TABLES,
  applyStockUpdateToMenu,
  applyTableStatusToManagerTables,
  buildFullQrUrl,
  computeChartBarPercent,
  computeManagerMenuSummary,
  extractMenuCategories,
  filterManagerMenuItems,
  formatAuditMetadataSummary,
  formatManagerMoney,
  getDefaultReportDateRange,
  parseMoneyCents,
  upsertMenuItem,
  upsertTableDto,
  validateReportDateRange,
} from "../../frontend/src/lib/managerDashboard.ts";
import {
  buildQrSvgPathData,
  generateQrCodeMatrix,
  renderQrCodeSvgString,
} from "../../frontend/src/lib/qrCodeMatrix.ts";

const __dirname = fileURLToPath(new URL(".", import.meta.url));
const repoRoot = resolve(__dirname, "../..");

test("generateQrCodeMatrix encodes short text and long JWT URLs with valid ISO finder/timing/dark modules", () => {
  const shortMatrix = generateQrCodeMatrix("https://localhost/qr/demo-token");
  assert.ok(shortMatrix.version >= 2 && shortMatrix.version <= 5);
  assert.equal(shortMatrix.size, 17 + shortMatrix.version * 4);

  const jwtUrl = `https://restaurant.local/qr/${"eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.".repeat(3)}${"A".repeat(160)}`;
  const longMatrix = generateQrCodeMatrix(jwtUrl);
  assert.ok(longMatrix.version >= 10 && longMatrix.version <= 20);
  assert.equal(longMatrix.size, 17 + longMatrix.version * 4);

  for (const m of [shortMatrix, longMatrix]) {
    // Top-left finder corners and center dot.
    assert.equal(m.modules[0][0], true);
    assert.equal(m.modules[0][6], true);
    assert.equal(m.modules[6][0], true);
    assert.equal(m.modules[6][6], true);
    assert.equal(m.modules[3][3], true);
    assert.equal(m.modules[1][1], false);

    // Dark module per ISO/IEC 18004: (4 * version + 9, 8).
    assert.equal(m.modules[4 * m.version + 9][8], true);

    // Alternating timing pattern along row 6 between finders.
    for (let col = 8; col < m.size - 8; col += 1) {
      assert.equal(m.modules[6][col], col % 2 === 0);
    }
  }

  assert.throws(() => generateQrCodeMatrix(""), /empty/i);
  assert.throws(() => generateQrCodeMatrix("x".repeat(900)), /too long/i);
});

test("buildQrSvgPathData and renderQrCodeSvgString emit escaped standalone SVG", () => {
  const matrix = generateQrCodeMatrix("https://localhost/qr/table-5");
  const pathData = buildQrSvgPathData(matrix.modules, 4);
  assert.match(pathData, /^M\d+,\d+h1v1h-1z/);

  const svg = renderQrCodeSvgString("https://localhost/qr/table-5", {
    title: "Table 5 <VIP> & Patio",
    subtitle: "Scan to Order",
  });
  assert.match(svg, /^<\?xml version="1\.0" encoding="UTF-8"\?><svg /);
  assert.match(svg, /Table 5 &lt;VIP&gt; &amp; Patio/);
  assert.match(svg, /<\/svg>$/);
});

test("money, date range validation, and chart helpers work without float drift", () => {
  assert.equal(parseMoneyCents("0.10") + parseMoneyCents("0.20"), 30);
  assert.equal(formatManagerMoney("14850.5", "TRY"), "14850.50 TRY");

  const range = getDefaultReportDateRange(new Date("2026-12-22T12:00:00Z"), 7);
  assert.deepEqual(range, { from: "2026-12-16", to: "2026-12-22" });

  assert.equal(validateReportDateRange("2026-12-16", "2026-12-22"), null);
  assert.match(
    validateReportDateRange("2026-12-23", "2026-12-22") ?? "",
    /not be after/,
  );
  assert.match(
    validateReportDateRange("2025-01-01", "2026-12-22") ?? "",
    /366 days/,
  );
  assert.match(validateReportDateRange("bad", "2026-12-22") ?? "", /YYYY-MM-DD/);

  assert.equal(computeChartBarPercent(0, 1000), 0);
  assert.equal(computeChartBarPercent(500, 1000), 50);
  assert.equal(computeChartBarPercent(1000, 1000), 100);
  assert.equal(computeChartBarPercent(1, 1000), 2);
});

test("menu filters, summary, stock_updated sync, table upsert, and QR URL builder behave immutably", () => {
  assert.deepEqual(extractMenuCategories(PREVIEW_MANAGER_MENU), [
    "All",
    "Drinks",
    "Main Course",
  ]);

  const summary = computeManagerMenuSummary(PREVIEW_MANAGER_MENU);
  assert.equal(summary.total, 4);
  assert.equal(summary.soldOut, 1);
  assert.equal(summary.lowStock, 1);
  assert.equal(LOW_STOCK_THRESHOLD, 5);

  assert.equal(
    filterManagerMenuItems(PREVIEW_MANAGER_MENU, { stockFilter: "sold_out" })
      .length,
    1,
  );
  assert.equal(
    filterManagerMenuItems(PREVIEW_MANAGER_MENU, { stockFilter: "low_stock" })
      .length,
    1,
  );
  assert.equal(
    filterManagerMenuItems(PREVIEW_MANAGER_MENU, {
      category: "Drinks",
      search: "yogurt",
    }).length,
    1,
  );

  // Live stock_updated WebSocket deduction event.
  const target = PREVIEW_MANAGER_MENU[0];
  const afterWs = applyStockUpdateToMenu(PREVIEW_MANAGER_MENU, {
    event: "stock_updated",
    tenant_id: "t-1",
    menu_item_id: target.id,
    stock_qty: 0,
    is_sold_out: true,
    timestamp: "2026-12-22T12:30:00.000Z",
  });
  assert.equal(target.stock_qty, 24);
  assert.equal(afterWs[0].stock_qty, 0);
  assert.equal(afterWs[0].is_sold_out, true);

  // Upsert sorts deterministically.
  const added = upsertMenuItem(PREVIEW_MANAGER_MENU, {
    ...target,
    id: "new-appetizer",
    name: "Humus",
    category: "Appetizers",
  });
  assert.equal(added[0].name, "Humus");

  // Table upsert & status update.
  const withTable2 = upsertTableDto(PREVIEW_MANAGER_TABLES, {
    id: "tbl-2",
    table_number: 2,
    name: "Table 2",
    capacity: 2,
    status: "empty",
    qr_version: 1,
    updated_at: "2026-12-22T12:00:00.000Z",
  });
  assert.deepEqual(
    withTable2.map((t) => t.table_number),
    [1, 2, 3, 5],
  );

  const afterTableWs = applyTableStatusToManagerTables(withTable2, {
    event: "table_status_changed",
    tenant_id: "t-1",
    table_id: "tbl-2",
    table_number: 2,
    status: "occupied",
    timestamp: "2026-12-22T12:35:00.000Z",
  });
  assert.equal(afterTableWs[1].status, "occupied");

  assert.equal(
    buildFullQrUrl("/qr/abc", "https://restaurant.local/"),
    "https://restaurant.local/qr/abc",
  );
  assert.equal(
    formatAuditMetadataSummary({ table_number: 3, total: "495.00" }),
    "table_number: 3 · total: 495.00",
  );
});

test("useManagerDashboard, Manager tab components, barrel, and RouteViews satisfy Day 20 contracts", () => {
  const hookSource = readFileSync(
    resolve(repoRoot, "frontend/src/hooks/useManagerDashboard.ts"),
    "utf8",
  );
  for (const needle of [
    "menuApi.list()",
    "menuApi.create(",
    "menuApi.update(",
    "menuApi.updateStock(",
    "tablesApi.list()",
    "tablesApi.create(",
    "tablesApi.update(",
    "tablesApi.getQrToken(",
    "tablesApi.rotateQrToken(",
    "billingApi.getRevenueReport(",
    "auditApi.list(",
    "auditApi.exportCsv(",
    '"stock_updated"',
    '"table_status_changed"',
  ]) {
    assert.ok(hookSource.includes(needle), `Missing ${needle} in useManagerDashboard.ts`);
  }

  const hooksBarrel = readFileSync(
    resolve(repoRoot, "frontend/src/hooks/index.ts"),
    "utf8",
  );
  assert.match(hooksBarrel, /\buseManagerDashboard\b/);

  const managerBarrel = readFileSync(
    resolve(repoRoot, "frontend/src/components/manager/index.ts"),
    "utf8",
  );
  for (const symbol of [
    "ManagerMenuStockTab",
    "ManagerTablesQrTab",
    "PrintableQrModal",
    "ManagerRevenueAuditTab",
  ]) {
    assert.match(managerBarrel, new RegExp(`\\b${symbol}\\b`));
  }

  const qrModal = readFileSync(
    resolve(repoRoot, "frontend/src/components/manager/PrintableQrModal.tsx"),
    "utf8",
  );
  assert.match(qrModal, /data-testid="printable-qr-modal"/);
  assert.match(qrModal, /data-testid="table-qr-svg"/);
  assert.match(qrModal, /Download SVG/);
  assert.match(qrModal, /Print QR/);
  assert.match(qrModal, /Rotate QR Code/);

  const routeViews = readFileSync(
    resolve(repoRoot, "frontend/src/pages/RouteViews.tsx"),
    "utf8",
  );
  assert.match(routeViews, /\buseManagerDashboard\b/);
  assert.match(routeViews, /data-testid="manager-sync-toolbar"/);
  assert.match(routeViews, /data-testid="manager-tabs"/);
  assert.match(routeViews, /Menu & Stock/);
  assert.match(routeViews, /Tables & QR Codes/);
  assert.match(routeViews, /Revenue & Audit/);
});
