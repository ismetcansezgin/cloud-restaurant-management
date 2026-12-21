import type {
  ActiveTableBillSummary,
  ApiErrorPayload,
  BillHistoryItem,
  BlockingOrder,
  ClosedBillResponse,
  OrderStatus,
  PaymentMethod,
  TableBillPreviewResponse,
  UserRole,
} from "../types/api";

export type CashierBillFilter = "all" | "ready" | "blocked";

export interface CashierSummary {
  activeTableCount: number;
  readyToCloseCount: number;
  blockedCount: number;
  totalOpenCents: number;
  totalOpenAmount: string;
  currency: string;
}

export interface CashierOrderStatusMeta {
  label: string;
  badgeVariant: "neutral" | "info" | "warning" | "success" | "danger";
}

export interface UnreadyOrdersAlert {
  detail: string;
  blockingOrders: BlockingOrder[];
}

export const CASHIER_UNREADY_ORDERS_FALLBACK =
  "Cannot close bill: one or more orders are not yet Ready or Delivered.";

export const CASHIER_READ_ONLY_ROLE_MESSAGE =
  "Only Cashier accounts can close bills. Managers have read-only access to open checks and receipt history.";

/**
 * Parse a decimal currency string (e.g. `"245.50"`) into integer minor units without float drift.
 */
export function parseMoneyToCents(value: string): number {
  const trimmed = value.trim();
  const match = /^(\d+)(?:\.(\d+))?$/.exec(trimmed);
  if (!match) {
    return 0;
  }
  const whole = Number.parseInt(match[1], 10);
  const fracRaw = match[2] ?? "";
  const frac = Number.parseInt(fracRaw.padEnd(2, "0").slice(0, 2), 10);
  const total = whole * 100 + frac;
  return Number.isSafeInteger(total) ? total : 0;
}

/**
 * Format non-negative integer minor units into a fixed 2-decimal string.
 */
export function formatCentsToMoney(cents: number): string {
  const safe = Number.isFinite(cents) ? Math.max(0, Math.round(cents)) : 0;
  const whole = Math.floor(safe / 100);
  const frac = String(safe % 100).padStart(2, "0");
  return `${whole}.${frac}`;
}

/**
 * Format a decimal money string with its ISO currency code (e.g. `"450.00 TRY"`).
 */
export function formatCashierMoney(
  amount: string,
  currency: string = "TRY",
): string {
  const normalized = formatCentsToMoney(parseMoneyToCents(amount));
  const code = currency.trim() || "TRY";
  return `${normalized} ${code}`;
}

/**
 * Format a fractional tax rate string (e.g. `"0.1000"` -> `"10%"`, `"0.085"` -> `"8.5%"`).
 */
export function formatTaxRatePercent(taxRate: string): string {
  const parsed = Number.parseFloat(taxRate);
  if (!Number.isFinite(parsed) || parsed < 0) {
    return "0%";
  }
  const percent = parsed * 100;
  const rounded = Math.round(percent * 100) / 100;
  return `${rounded}%`;
}

/**
 * Return `true` only for `cashier` role (`require_cashier` in billing-reports-service).
 */
export function canUserCloseBill(role: UserRole | undefined | null): boolean {
  return role === "cashier";
}

/**
 * Map order status to display label and Badge variant on the itemized check breakdown.
 */
export function getCashierOrderStatusMeta(
  status: OrderStatus,
): CashierOrderStatusMeta {
  switch (status) {
    case "pending":
      return { label: "Pending", badgeVariant: "warning" };
    case "preparing":
      return { label: "Preparing", badgeVariant: "warning" };
    case "ready":
      return { label: "Ready", badgeVariant: "success" };
    case "delivered":
      return { label: "Delivered", badgeVariant: "info" };
    case "paid":
      return { label: "Paid", badgeVariant: "neutral" };
    case "cancelled":
      return { label: "Cancelled", badgeVariant: "danger" };
  }
}

/**
 * Aggregate summary KPIs across all open table bills in the Cashier dashboard.
 */
export function computeCashierSummary(
  tables: readonly ActiveTableBillSummary[],
): CashierSummary {
  let readyToCloseCount = 0;
  let blockedCount = 0;
  let totalOpenCents = 0;
  const currency = tables[0]?.currency?.trim() || "TRY";

  for (const table of tables) {
    if (table.can_close && table.unready_order_count === 0) {
      readyToCloseCount += 1;
    } else {
      blockedCount += 1;
    }
    totalOpenCents += parseMoneyToCents(table.grand_total);
  }

  return {
    activeTableCount: tables.length,
    readyToCloseCount,
    blockedCount,
    totalOpenCents,
    totalOpenAmount: formatCentsToMoney(totalOpenCents),
    currency,
  };
}

/**
 * Filter active table bills by readiness and sort deterministically by `table_number ASC`.
 */
export function filterActiveBills(
  tables: readonly ActiveTableBillSummary[],
  filter: CashierBillFilter = "all",
): ActiveTableBillSummary[] {
  const filtered = tables.filter((table) => {
    const isReady = table.can_close && table.unready_order_count === 0;
    if (filter === "ready") return isReady;
    if (filter === "blocked") return !isReady;
    return true;
  });

  return [...filtered].sort((a, b) => {
    if (a.table_number !== b.table_number) {
      return a.table_number - b.table_number;
    }
    return a.table_id.localeCompare(b.table_id);
  });
}

/**
 * Format a concise Scenario 2 Alt Flow A warning message listing blocking order count.
 */
export function formatBlockingOrdersWarning(
  blockingOrders: readonly BlockingOrder[],
): string {
  const count = blockingOrders.length;
  if (count === 0) {
    return CASHIER_UNREADY_ORDERS_FALLBACK;
  }
  const noun = count === 1 ? "order is" : "orders are";
  return `Cannot close bill: ${count} ${noun} still in the kitchen (not yet Ready or Delivered).`;
}

/**
 * Extract structured `blocking_orders` payload from a `409 Conflict` Close Bill error.
 */
export function extractUnreadyOrdersPayload(
  payload: ApiErrorPayload | undefined,
): UnreadyOrdersAlert | null {
  if (!payload) {
    return null;
  }
  const rawBlocking = payload.blocking_orders;
  if (!Array.isArray(rawBlocking)) {
    return null;
  }
  const blockingOrders: BlockingOrder[] = [];
  for (const entry of rawBlocking) {
    if (
      typeof entry === "object" &&
      entry !== null &&
      typeof (entry as BlockingOrder).order_id === "string" &&
      ((entry as BlockingOrder).status === "pending" ||
        (entry as BlockingOrder).status === "preparing")
    ) {
      blockingOrders.push({
        order_id: (entry as BlockingOrder).order_id,
        status: (entry as BlockingOrder).status,
        created_at:
          typeof (entry as BlockingOrder).created_at === "string"
            ? (entry as BlockingOrder).created_at
            : "",
      });
    }
  }
  const detail =
    typeof payload.detail === "string" && payload.detail.trim().length > 0
      ? payload.detail.trim()
      : formatBlockingOrdersWarning(blockingOrders);
  return { detail, blockingOrders };
}

/**
 * Convert a `ClosedBillResponse` into a `BillHistoryItem` for immediate UI history updates.
 */
export function closedBillToHistoryItem(
  bill: ClosedBillResponse,
): BillHistoryItem {
  return {
    bill_id: bill.bill_id,
    table_number: bill.table_number,
    table_name: bill.table_name,
    payment_method: bill.payment_method,
    subtotal: bill.subtotal,
    tax_amount: bill.tax_amount,
    grand_total: bill.grand_total,
    currency: bill.currency,
    cashier_user_id: bill.cashier_user_id,
    closed_at: bill.closed_at,
  };
}

/**
 * Build a synthetic `ClosedBillResponse` for Offline Preview mode.
 */
export function buildPreviewClosedBill(
  preview: TableBillPreviewResponse,
  paymentMethod: PaymentMethod,
  cashierUserId: string,
  nowIso: string = new Date().toISOString(),
): ClosedBillResponse {
  const shortTable = String(preview.table_number).padStart(4, "0");
  return {
    bill_id: `preview-bill-${shortTable}-${nowIso.replace(/\D/g, "").slice(-6)}`,
    tenant_id: "00000000-0000-4000-8000-000000000001",
    table_id: preview.table_id,
    table_number: preview.table_number,
    table_name: preview.table_name,
    cashier_user_id: cashierUserId,
    payment_method: paymentMethod,
    items: preview.items.map((item) => ({ ...item })),
    subtotal: preview.subtotal,
    tax_rate: preview.tax_rate,
    tax_amount: preview.tax_amount,
    grand_total: preview.grand_total,
    currency: preview.currency,
    closed_order_ids: preview.orders.map((order) => order.order_id),
    closed_at: nowIso,
  };
}

/**
 * Offline preview fixtures covering Scenario 2 Main Flow (ready table with merged orders)
 * and Scenario 2 Alternative Flow A (blocked table with pending/preparing kitchen orders).
 */
export const PREVIEW_ACTIVE_BILLS: readonly ActiveTableBillSummary[] = [
  {
    table_id: "00000000-0000-4000-8000-000000000103",
    table_number: 3,
    table_name: "Table 3",
    table_status: "occupied",
    open_order_count: 2,
    unready_order_count: 0,
    can_close: true,
    subtotal: "450.00",
    tax_rate: "0.1000",
    tax_amount: "45.00",
    grand_total: "495.00",
    currency: "TRY",
    last_order_at: "2026-12-21T18:10:00.000Z",
  },
  {
    table_id: "00000000-0000-4000-8000-000000000105",
    table_number: 5,
    table_name: "Window Table 5",
    table_status: "awaiting_order",
    open_order_count: 2,
    unready_order_count: 1,
    can_close: false,
    subtotal: "335.00",
    tax_rate: "0.1000",
    tax_amount: "33.50",
    grand_total: "368.50",
    currency: "TRY",
    last_order_at: "2026-12-21T18:22:00.000Z",
  },
];

export const PREVIEW_BILL_PREVIEWS: Readonly<
  Record<string, TableBillPreviewResponse>
> = {
  "00000000-0000-4000-8000-000000000103": {
    table_id: "00000000-0000-4000-8000-000000000103",
    table_number: 3,
    table_name: "Table 3",
    table_status: "occupied",
    can_close: true,
    blocking_orders: [],
    orders: [
      {
        order_id: "00000000-0000-4000-8000-000000003001",
        source: "waiter",
        status: "delivered",
        created_at: "2026-12-21T17:55:00.000Z",
      },
      {
        order_id: "00000000-0000-4000-8000-000000003002",
        source: "qr",
        status: "ready",
        created_at: "2026-12-21T18:10:00.000Z",
      },
    ],
    items: [
      {
        menu_item_id: "00000000-0000-4000-8000-000000000201",
        name: "Adana Kebap",
        quantity: 2,
        unit_price: "180.00",
        line_total: "360.00",
      },
      {
        menu_item_id: "00000000-0000-4000-8000-000000000208",
        name: "Ayran",
        quantity: 3,
        unit_price: "30.00",
        line_total: "90.00",
      },
    ],
    subtotal: "450.00",
    tax_rate: "0.1000",
    tax_amount: "45.00",
    grand_total: "495.00",
    currency: "TRY",
  },
  "00000000-0000-4000-8000-000000000105": {
    table_id: "00000000-0000-4000-8000-000000000105",
    table_number: 5,
    table_name: "Window Table 5",
    table_status: "awaiting_order",
    can_close: false,
    blocking_orders: [
      {
        order_id: "00000000-0000-4000-8000-000000005002",
        status: "preparing",
        created_at: "2026-12-21T18:22:00.000Z",
      },
    ],
    orders: [
      {
        order_id: "00000000-0000-4000-8000-000000005001",
        source: "qr",
        status: "delivered",
        created_at: "2026-12-21T18:05:00.000Z",
      },
      {
        order_id: "00000000-0000-4000-8000-000000005002",
        source: "qr",
        status: "preparing",
        created_at: "2026-12-21T18:22:00.000Z",
      },
    ],
    items: [
      {
        menu_item_id: "00000000-0000-4000-8000-000000000202",
        name: "Iskender Kebap",
        quantity: 1,
        unit_price: "225.00",
        line_total: "225.00",
      },
      {
        menu_item_id: "00000000-0000-4000-8000-000000000204",
        name: "Mercimek Corbasi",
        quantity: 1,
        unit_price: "85.00",
        line_total: "85.00",
      },
      {
        menu_item_id: "00000000-0000-4000-8000-000000000209",
        name: "Turkish Tea",
        quantity: 1,
        unit_price: "25.00",
        line_total: "25.00",
      },
    ],
    subtotal: "335.00",
    tax_rate: "0.1000",
    tax_amount: "33.50",
    grand_total: "368.50",
    currency: "TRY",
  },
};

export const PREVIEW_BILL_HISTORY: readonly BillHistoryItem[] = [
  {
    bill_id: "00000000-0000-4000-8000-000000009101",
    table_number: 2,
    table_name: "Table 2",
    payment_method: "card",
    subtotal: "290.00",
    tax_amount: "29.00",
    grand_total: "319.00",
    currency: "TRY",
    cashier_user_id: "00000000-0000-4000-8000-000000000099",
    closed_at: "2026-12-21T17:40:00.000Z",
  },
];
