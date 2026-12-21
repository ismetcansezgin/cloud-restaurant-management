import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import {
  CASHIER_UNREADY_ORDERS_FALLBACK,
  PREVIEW_ACTIVE_BILLS,
  PREVIEW_BILL_PREVIEWS,
  buildPreviewClosedBill,
  canUserCloseBill,
  closedBillToHistoryItem,
  computeCashierSummary,
  extractUnreadyOrdersPayload,
  filterActiveBills,
  formatBlockingOrdersWarning,
  formatCashierMoney,
  formatCentsToMoney,
  formatTaxRatePercent,
  getCashierOrderStatusMeta,
  parseMoneyToCents,
} from "../../frontend/src/lib/cashierBilling.ts";

const __dirname = fileURLToPath(new URL(".", import.meta.url));
const repoRoot = resolve(__dirname, "../..");

test("money and tax helpers avoid IEEE-754 float drift", () => {
  assert.equal(parseMoneyToCents("0.10") + parseMoneyToCents("0.20"), 30);
  assert.equal(formatCentsToMoney(30), "0.30");
  assert.equal(formatCashierMoney("495.5", "TRY"), "495.50 TRY");
  assert.equal(formatCashierMoney("abc", "USD"), "0.00 USD");
  assert.equal(formatTaxRatePercent("0.1000"), "10%");
  assert.equal(formatTaxRatePercent("0.085"), "8.5%");
  assert.equal(formatTaxRatePercent("invalid"), "0%");
});

test("canUserCloseBill enforces Cashier-only close RBAC", () => {
  assert.equal(canUserCloseBill("cashier"), true);
  assert.equal(canUserCloseBill("manager"), false);
  assert.equal(canUserCloseBill("waiter"), false);
  assert.equal(canUserCloseBill("chef"), false);
  assert.equal(canUserCloseBill(null), false);
  assert.equal(canUserCloseBill(undefined), false);
});

test("computeCashierSummary and filterActiveBills aggregate and sort open checks", () => {
  const summary = computeCashierSummary(PREVIEW_ACTIVE_BILLS);
  assert.equal(summary.activeTableCount, 2);
  assert.equal(summary.readyToCloseCount, 1);
  assert.equal(summary.blockedCount, 1);
  assert.equal(summary.totalOpenAmount, "863.50");
  assert.equal(summary.currency, "TRY");

  const readyOnly = filterActiveBills(PREVIEW_ACTIVE_BILLS, "ready");
  assert.deepEqual(
    readyOnly.map((b) => b.table_number),
    [3],
  );
  const blockedOnly = filterActiveBills(PREVIEW_ACTIVE_BILLS, "blocked");
  assert.deepEqual(
    blockedOnly.map((b) => b.table_number),
    [5],
  );

  const reversed = [...PREVIEW_ACTIVE_BILLS].reverse();
  assert.deepEqual(
    filterActiveBills(reversed, "all").map((b) => b.table_number),
    [3, 5],
  );
});

test("Scenario 2 Alt Flow A blocking warning and 409 payload extractor work accurately", () => {
  assert.equal(formatBlockingOrdersWarning([]), CASHIER_UNREADY_ORDERS_FALLBACK);
  assert.match(
    formatBlockingOrdersWarning([
      {
        order_id: "ord-1",
        status: "preparing",
        created_at: "2026-12-21T18:22:00.000Z",
      },
    ]),
    /1 order is still in the kitchen/,
  );

  const parsed = extractUnreadyOrdersPayload({
    detail: "Cannot close bill while orders are still pending/preparing.",
    blocking_orders: [
      {
        order_id: "ord-1",
        status: "pending",
        created_at: "2026-12-21T18:00:00.000Z",
      },
      {
        order_id: "ord-2",
        status: "preparing",
        created_at: "2026-12-21T18:05:00.000Z",
      },
    ],
  });
  assert.ok(parsed);
  assert.equal(parsed.blockingOrders.length, 2);
  assert.equal(extractUnreadyOrdersPayload(undefined), null);
  assert.equal(extractUnreadyOrdersPayload({ detail: "No open orders" }), null);
});

test("getCashierOrderStatusMeta, buildPreviewClosedBill, and closedBillToHistoryItem cover Scenario 2 Main Flow", () => {
  assert.equal(getCashierOrderStatusMeta("pending").badgeVariant, "warning");
  assert.equal(getCashierOrderStatusMeta("preparing").badgeVariant, "warning");
  assert.equal(getCashierOrderStatusMeta("ready").badgeVariant, "success");
  assert.equal(getCashierOrderStatusMeta("delivered").badgeVariant, "info");
  assert.equal(getCashierOrderStatusMeta("paid").badgeVariant, "neutral");
  assert.equal(getCashierOrderStatusMeta("cancelled").badgeVariant, "danger");

  const table3 = PREVIEW_BILL_PREVIEWS["00000000-0000-4000-8000-000000000103"];
  const closed = buildPreviewClosedBill(
    table3,
    "card",
    "cashier-1",
    "2026-12-21T18:30:00.000Z",
  );
  assert.equal(closed.payment_method, "card");
  assert.equal(closed.grand_total, "495.00");
  assert.equal(closed.closed_order_ids.length, 2);

  const hist = closedBillToHistoryItem(closed);
  assert.equal(hist.bill_id, closed.bill_id);
  assert.equal(hist.table_number, 3);
  assert.equal(hist.payment_method, "card");
  assert.equal(hist.grand_total, "495.00");
});

test("useCashierBilling, Cashier components, barrel, and RouteViews satisfy Day 19 contracts", () => {
  const hookSource = readFileSync(
    resolve(repoRoot, "frontend/src/hooks/useCashierBilling.ts"),
    "utf8",
  );
  assert.match(hookSource, /billingApi\.listActiveBills\(/);
  assert.match(hookSource, /billingApi\.getTablePreview\(/);
  assert.match(hookSource, /billingApi\.closeBill\(/);
  assert.match(hookSource, /billingApi\.listHistory\(/);
  assert.match(hookSource, /billingApi\.getClosedBill\(/);
  assert.match(hookSource, /"table_status_changed"/);
  assert.match(hookSource, /"order_ready"/);
  assert.match(hookSource, /extractUnreadyOrdersPayload/);

  const hooksBarrel = readFileSync(
    resolve(repoRoot, "frontend/src/hooks/index.ts"),
    "utf8",
  );
  assert.match(hooksBarrel, /\buseCashierBilling\b/);

  const checkPanel = readFileSync(
    resolve(repoRoot, "frontend/src/components/cashier/CashierCheckPanel.tsx"),
    "utf8",
  );
  assert.match(checkPanel, /data-testid="cashier-check-panel"/);
  assert.match(checkPanel, /data-testid="cashier-unready-warning"/);
  assert.match(checkPanel, /data-testid="cashier-close-bill-button"/);
  assert.match(checkPanel, /role="radiogroup"/);
  assert.match(checkPanel, /Printable Check/);

  const printableModal = readFileSync(
    resolve(repoRoot, "frontend/src/components/cashier/PrintableCheckModal.tsx"),
    "utf8",
  );
  assert.match(printableModal, /data-testid="printable-check-modal"/);
  assert.match(printableModal, /window\.print/);
  assert.match(printableModal, /Print Check/);

  const historyTable = readFileSync(
    resolve(repoRoot, "frontend/src/components/cashier/CashierHistoryTable.tsx"),
    "utf8",
  );
  assert.match(historyTable, /data-testid="cashier-history-section"/);
  assert.match(historyTable, /View Receipt/);

  const cashierBarrel = readFileSync(
    resolve(repoRoot, "frontend/src/components/cashier/index.ts"),
    "utf8",
  );
  for (const symbol of [
    "CashierActiveBillsList",
    "CashierCheckPanel",
    "CashierHistoryTable",
    "PrintableCheckModal",
  ]) {
    assert.match(cashierBarrel, new RegExp(`\\b${symbol}\\b`));
  }

  const routeViews = readFileSync(
    resolve(repoRoot, "frontend/src/pages/RouteViews.tsx"),
    "utf8",
  );
  assert.match(routeViews, /\buseCashierBilling\b/);
  assert.match(routeViews, /\bCashierActiveBillsList\b/);
  assert.match(routeViews, /\bCashierCheckPanel\b/);
  assert.match(routeViews, /\bCashierHistoryTable\b/);
  assert.match(routeViews, /\bPrintableCheckModal\b/);
  assert.match(routeViews, /data-testid="cashier-sync-toolbar"/);
  assert.match(routeViews, /data-testid="cashier-closed-banner"/);
});
