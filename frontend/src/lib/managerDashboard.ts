import type {
  AuditAction,
  AuditLogEntry,
  MenuItemDto,
  RevenueReportResponse,
  StockUpdatedEvent,
  TableDto,
  TableQrTokenResponse,
  TableStatusChangedEvent,
  UpdateMenuStockResponse,
} from "../types/api";

export type ManagerTabId = "menu" | "tables" | "reports";

export type ManagerStockFilter = "all" | "in_stock" | "low_stock" | "sold_out";

export interface ManagerMenuFilterOptions {
  category?: string;
  search?: string;
  stockFilter?: ManagerStockFilter;
}

export interface ManagerMenuSummary {
  total: number;
  available: number;
  soldOut: number;
  lowStock: number;
}

export const LOW_STOCK_THRESHOLD = 5;
export const MANAGER_MENU_CATEGORY_ALL = "All";
export const MAX_REPORT_SPAN_DAYS = 366;

export const AUDIT_ACTION_OPTIONS: readonly AuditAction[] = [
  "LOGIN_SUCCEEDED",
  "LOGIN_FAILED",
  "USER_CREATED",
  "USER_ANONYMIZED",
  "STOCK_UPDATED",
  "QR_TOKEN_ROTATED",
  "ORDER_CREATED",
  "ORDER_READY",
  "ORDER_DELIVERED",
  "ORDER_CANCELLED",
  "BILL_CLOSED",
];

/**
 * Parse a decimal currency string into integer minor units without float drift.
 */
export function parseMoneyCents(amount: string): number {
  const trimmed = amount.trim();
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
 * Format a decimal currency string with its ISO currency code (e.g. `"1240.50 TRY"`).
 */
export function formatManagerMoney(
  amount: string,
  currency: string = "TRY",
): string {
  const cents = parseMoneyCents(amount);
  const whole = Math.floor(cents / 100);
  const frac = String(cents % 100).padStart(2, "0");
  const code = currency.trim() || "TRY";
  return `${whole}.${frac} ${code}`;
}

/**
 * Format a Date object as UTC `YYYY-MM-DD`.
 */
export function formatIsoDateUtc(date: Date): string {
  const year = date.getUTCFullYear();
  const month = String(date.getUTCMonth() + 1).padStart(2, "0");
  const day = String(date.getUTCDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}

/**
 * Compute default UTC inclusive date range ending today (`spanDays` defaults to 7).
 */
export function getDefaultReportDateRange(
  now: Date = new Date(),
  spanDays: number = 7,
): { from: string; to: string } {
  const safeSpan = Math.max(1, Math.floor(spanDays));
  const end = new Date(
    Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate()),
  );
  const start = new Date(end.getTime() - (safeSpan - 1) * 86_400_000);
  return {
    from: formatIsoDateUtc(start),
    to: formatIsoDateUtc(end),
  };
}

/**
 * Validate `YYYY-MM-DD` revenue report date range matching `reports_router.py`.
 */
export function validateReportDateRange(
  from: string,
  to: string,
): string | null {
  const isoPattern = /^\d{4}-\d{2}-\d{2}$/;
  if (!isoPattern.test(from) || !isoPattern.test(to)) {
    return "Dates must use YYYY-MM-DD format.";
  }
  const fromMs = Date.parse(`${from}T00:00:00.000Z`);
  const toMs = Date.parse(`${to}T00:00:00.000Z`);
  if (!Number.isFinite(fromMs) || !Number.isFinite(toMs)) {
    return "Invalid calendar date.";
  }
  if (fromMs > toMs) {
    return "'From' date must not be after 'To' date.";
  }
  const diffDays = Math.round((toMs - fromMs) / 86_400_000);
  if (diffDays > MAX_REPORT_SPAN_DAYS) {
    return `Date range cannot exceed ${MAX_REPORT_SPAN_DAYS} days.`;
  }
  return null;
}

/**
 * Extract sorted unique menu categories prefixed with `"All"`.
 */
export function extractMenuCategories(
  items: readonly MenuItemDto[],
): string[] {
  const seen = new Set<string>();
  for (const item of items) {
    const trimmed = item.category.trim();
    if (trimmed && trimmed !== MANAGER_MENU_CATEGORY_ALL) {
      seen.add(trimmed);
    }
  }
  return [MANAGER_MENU_CATEGORY_ALL, ...Array.from(seen).sort()];
}

/**
 * Filter manager menu items by category, search query, and stock tier.
 */
export function filterManagerMenuItems(
  items: readonly MenuItemDto[],
  options: ManagerMenuFilterOptions = {},
): MenuItemDto[] {
  const category = options.category ?? MANAGER_MENU_CATEGORY_ALL;
  const query = options.search?.trim().toLowerCase() ?? "";
  const stockFilter = options.stockFilter ?? "all";

  return items.filter((item) => {
    if (category !== MANAGER_MENU_CATEGORY_ALL && item.category !== category) {
      return false;
    }
    if (stockFilter === "sold_out" && !item.is_sold_out) {
      return false;
    }
    if (
      stockFilter === "low_stock" &&
      (item.is_sold_out || item.stock_qty > LOW_STOCK_THRESHOLD)
    ) {
      return false;
    }
    if (stockFilter === "in_stock" && item.is_sold_out) {
      return false;
    }
    if (!query) {
      return true;
    }
    const haystack = [item.name, item.category, item.description ?? ""]
      .join(" ")
      .toLowerCase();
    return haystack.includes(query);
  });
}

/**
 * Compute summary KPIs across the tenant's menu items.
 */
export function computeManagerMenuSummary(
  items: readonly MenuItemDto[],
): ManagerMenuSummary {
  let available = 0;
  let soldOut = 0;
  let lowStock = 0;

  for (const item of items) {
    if (item.is_sold_out) {
      soldOut += 1;
    } else if (item.stock_qty <= LOW_STOCK_THRESHOLD) {
      lowStock += 1;
    }
    if (item.is_available) {
      available += 1;
    }
  }

  return {
    total: items.length,
    available,
    soldOut,
    lowStock,
  };
}

/**
 * Apply a stock adjustment REST response or live `stock_updated` WebSocket event immutably.
 */
export function applyStockUpdateToMenu(
  items: readonly MenuItemDto[],
  update:
    | Pick<
        UpdateMenuStockResponse,
        "id" | "stock_qty" | "is_available" | "is_sold_out" | "updated_at"
      >
    | StockUpdatedEvent,
): MenuItemDto[] {
  const targetId = "menu_item_id" in update ? update.menu_item_id : update.id;
  const index = items.findIndex((item) => item.id === targetId);
  if (index === -1) {
    return items as MenuItemDto[];
  }

  const current = items[index];
  const updatedAt =
    "timestamp" in update ? update.timestamp : update.updated_at;
  const isAvailable =
    "is_available" in update ? update.is_available : current.is_available;

  const next = [...items];
  next[index] = {
    ...current,
    stock_qty: update.stock_qty,
    is_available: isAvailable,
    is_sold_out: update.is_sold_out,
    updated_at: updatedAt,
  };
  return next;
}

/**
 * Upsert a menu item and sort deterministically by `category ASC, name ASC`.
 */
export function upsertMenuItem(
  items: readonly MenuItemDto[],
  nextItem: MenuItemDto,
): MenuItemDto[] {
  const existingIndex = items.findIndex((item) => item.id === nextItem.id);
  const next =
    existingIndex === -1
      ? [...items, nextItem]
      : items.map((item, idx) => (idx === existingIndex ? nextItem : item));

  return next.sort((a, b) => {
    const catCmp = a.category.localeCompare(b.category);
    if (catCmp !== 0) return catCmp;
    return a.name.localeCompare(b.name);
  });
}

/**
 * Upsert a table and sort deterministically by `table_number ASC`.
 */
export function upsertTableDto(
  tables: readonly TableDto[],
  nextTable: TableDto,
): TableDto[] {
  const existingIndex = tables.findIndex((t) => t.id === nextTable.id);
  const next =
    existingIndex === -1
      ? [...tables, nextTable]
      : tables.map((t, idx) => (idx === existingIndex ? nextTable : t));

  return next.sort((a, b) => {
    if (a.table_number !== b.table_number) {
      return a.table_number - b.table_number;
    }
    return a.id.localeCompare(b.id);
  });
}

/**
 * Apply a live `table_status_changed` WebSocket event immutably.
 */
export function applyTableStatusToManagerTables(
  tables: readonly TableDto[],
  event: TableStatusChangedEvent,
): TableDto[] {
  const index = tables.findIndex((t) => t.id === event.table_id);
  if (index === -1) {
    return tables as TableDto[];
  }
  if (tables[index].status === event.status) {
    return tables as TableDto[];
  }
  const next = [...tables];
  next[index] = {
    ...tables[index],
    status: event.status,
    updated_at: event.timestamp,
  };
  return next;
}

/**
 * Combine an origin URL and a relative QR path (`/qr/<token>`) without double slashes.
 */
export function buildFullQrUrl(qrPath: string, origin?: string): string {
  if (/^https?:\/\//i.test(qrPath)) {
    return qrPath;
  }
  const fallbackOrigin =
    origin ??
    (typeof window !== "undefined"
      ? window.location.origin
      : "https://localhost");
  const cleanOrigin = fallbackOrigin.replace(/\/+$/, "");
  const cleanPath = qrPath.startsWith("/") ? qrPath : `/${qrPath}`;
  return `${cleanOrigin}${cleanPath}`;
}

/**
 * Compute clamped bar percentage (0–100) for revenue charts.
 */
export function computeChartBarPercent(
  valueCents: number,
  maxCents: number,
): number {
  if (!Number.isFinite(valueCents) || !Number.isFinite(maxCents) || maxCents <= 0) {
    return 0;
  }
  if (valueCents <= 0) {
    return 0;
  }
  return Math.max(2, Math.min(100, Math.round((valueCents / maxCents) * 100)));
}

export const AUDIT_CSV_HEADERS = [
  "id",
  "tenant_id",
  "user_id",
  "action",
  "entity_type",
  "entity_id",
  "metadata",
  "created_at",
] as const;

export interface AuditLogFilterOptions {
  action?: string;
  search?: string;
}

/**
 * Filter audit log entries by exact action and case-insensitive substring match across
 * action, entity type/id, actor id, and formatted metadata (`NFR-11`).
 */
export function filterAuditLogEntries(
  entries: readonly AuditLogEntry[],
  options: AuditLogFilterOptions = {},
): AuditLogEntry[] {
  const action = options.action?.trim().toUpperCase() ?? "";
  const query = options.search?.trim().toLowerCase() ?? "";

  return entries.filter((entry) => {
    if (action && entry.action.toUpperCase() !== action) {
      return false;
    }
    if (!query) {
      return true;
    }
    const haystack = [
      entry.action,
      entry.entity_type,
      entry.entity_id ?? "",
      entry.user_id ?? "public/qr",
      formatAuditMetadataSummary(entry.metadata, 1000),
    ]
      .join(" ")
      .toLowerCase();
    return haystack.includes(query);
  });
}

function escapeCsvCell(value: string): string {
  if (/[",\r\n]/.test(value)) {
    return `"${value.replace(/"/g, '""')}"`;
  }
  return value;
}

/**
 * Serialize audit log entries into RFC 4180 CSV matching `GET /api/v1/audit-logs?format=csv`.
 */
export function buildAuditLogsCsv(entries: readonly AuditLogEntry[]): string {
  const lines: string[] = [AUDIT_CSV_HEADERS.join(",")];
  for (const entry of entries) {
    const metadataJson = JSON.stringify(
      entry.metadata && typeof entry.metadata === "object"
        ? entry.metadata
        : {},
    );
    const row = [
      entry.id,
      entry.tenant_id,
      entry.user_id ?? "",
      entry.action,
      entry.entity_type,
      entry.entity_id ?? "",
      metadataJson,
      entry.created_at,
    ];
    lines.push(row.map((cell) => escapeCsvCell(cell)).join(","));
  }
  return `${lines.join("\n")}\n`;
}

/**
 * Format an audit log metadata object into a compact, single-line summary.
 */
export function formatAuditMetadataSummary(
  metadata: Record<string, unknown>,
  maxLength: number = 120,
): string {
  try {
    const entries = Object.entries(metadata);
    if (entries.length === 0) {
      return "—";
    }
    const text = entries
      .map(([key, value]) =>
        `${key}: ${typeof value === "string" ? value : JSON.stringify(value)}`,
      )
      .join(" · ");
    return text.length > maxLength ? `${text.slice(0, maxLength - 1)}…` : text;
  } catch {
    return "—";
  }
}

/**
 * Offline Preview fixtures for all 3 Manager tabs (`FR-7`, `FR-9`, `US-5`, `NFR-11`).
 */
export const PREVIEW_MANAGER_MENU: readonly MenuItemDto[] = [
  {
    id: "00000000-0000-4000-8000-000000000201",
    name: "Adana Kebap",
    category: "Main Course",
    description: "Charcoal-grilled spiced minced lamb kebab with lavash.",
    price: "180.00",
    currency: "TRY",
    stock_qty: 24,
    is_available: true,
    is_sold_out: false,
    updated_at: "2026-12-22T10:00:00.000Z",
  },
  {
    id: "00000000-0000-4000-8000-000000000202",
    name: "Iskender Kebap",
    category: "Main Course",
    description: "Sliced doner over pita bread with tomato sauce and butter.",
    price: "225.00",
    currency: "TRY",
    stock_qty: 4,
    is_available: true,
    is_sold_out: false,
    updated_at: "2026-12-22T10:05:00.000Z",
  },
  {
    id: "00000000-0000-4000-8000-000000000203",
    name: "Kuzu Tandir",
    category: "Main Course",
    description: "Slow-roasted lamb shoulder with seasoned rice pilaf.",
    price: "290.00",
    currency: "TRY",
    stock_qty: 0,
    is_available: true,
    is_sold_out: true,
    updated_at: "2026-12-22T10:12:00.000Z",
  },
  {
    id: "00000000-0000-4000-8000-000000000208",
    name: "Ayran",
    category: "Drinks",
    description: "Chilled house-churned yogurt drink.",
    price: "30.00",
    currency: "TRY",
    stock_qty: 60,
    is_available: true,
    is_sold_out: false,
    updated_at: "2026-12-22T09:50:00.000Z",
  },
];

export const PREVIEW_MANAGER_TABLES: readonly TableDto[] = [
  {
    id: "00000000-0000-4000-8000-000000000101",
    table_number: 1,
    name: "Table 1",
    capacity: 2,
    status: "empty",
    qr_version: 1,
    updated_at: "2026-12-22T10:00:00.000Z",
  },
  {
    id: "00000000-0000-4000-8000-000000000103",
    table_number: 3,
    name: "Table 3",
    capacity: 4,
    status: "occupied",
    qr_version: 2,
    updated_at: "2026-12-22T11:10:00.000Z",
  },
  {
    id: "00000000-0000-4000-8000-000000000105",
    table_number: 5,
    name: "Window Table 5",
    capacity: 4,
    status: "awaiting_order",
    qr_version: 3,
    updated_at: "2026-12-22T11:25:00.000Z",
  },
];

export const PREVIEW_REVENUE_REPORT: RevenueReportResponse = {
  from: "2026-12-16",
  to: "2026-12-22",
  currency: "TRY",
  summary: {
    total_revenue: "14850.00",
    total_subtotal: "13500.00",
    total_tax: "1350.00",
    closed_bill_count: 24,
    average_bill_value: "618.75",
    payment_breakdown: {
      cash: "5450.00",
      card: "9400.00",
    },
  },
  daily_series: [
    { date: "2026-12-16", revenue: "1420.00", bill_count: 3 },
    { date: "2026-12-17", revenue: "1890.00", bill_count: 3 },
    { date: "2026-12-18", revenue: "2340.00", bill_count: 4 },
    { date: "2026-12-19", revenue: "2910.00", bill_count: 5 },
    { date: "2026-12-20", revenue: "2150.00", bill_count: 3 },
    { date: "2026-12-21", revenue: "2490.00", bill_count: 4 },
    { date: "2026-12-22", revenue: "1650.00", bill_count: 2 },
  ],
  top_items: [
    {
      menu_item_id: "00000000-0000-4000-8000-000000000201",
      name: "Adana Kebap",
      quantity_sold: 38,
      total_revenue: "6840.00",
    },
    {
      menu_item_id: "00000000-0000-4000-8000-000000000202",
      name: "Iskender Kebap",
      quantity_sold: 22,
      total_revenue: "4950.00",
    },
    {
      menu_item_id: "00000000-0000-4000-8000-000000000208",
      name: "Ayran",
      quantity_sold: 57,
      total_revenue: "1710.00",
    },
  ],
};

export const PREVIEW_AUDIT_LOGS: readonly AuditLogEntry[] = [
  {
    id: "00000000-0000-4000-8000-00000000a001",
    tenant_id: "00000000-0000-4000-8000-000000000001",
    user_id: "00000000-0000-4000-8000-000000000099",
    action: "BILL_CLOSED",
    entity_type: "bill",
    entity_id: "00000000-0000-4000-8000-000000009101",
    metadata: { table_number: 3, payment_method: "card", grand_total: "495.00" },
    created_at: "2026-12-22T12:15:00.000Z",
  },
  {
    id: "00000000-0000-4000-8000-00000000a002",
    tenant_id: "00000000-0000-4000-8000-000000000001",
    user_id: "00000000-0000-4000-8000-000000000001",
    action: "STOCK_UPDATED",
    entity_type: "menu_item",
    entity_id: "00000000-0000-4000-8000-000000000202",
    metadata: { stock_qty: 4, reason: "Lunch restock" },
    created_at: "2026-12-22T11:45:00.000Z",
  },
  {
    id: "00000000-0000-4000-8000-00000000a003",
    tenant_id: "00000000-0000-4000-8000-000000000001",
    user_id: "00000000-0000-4000-8000-000000000001",
    action: "QR_TOKEN_ROTATED",
    entity_type: "table",
    entity_id: "00000000-0000-4000-8000-000000000105",
    metadata: { table_number: 5, new_qr_version: 3 },
    created_at: "2026-12-22T11:20:00.000Z",
  },
];

export function buildPreviewTableQrToken(
  table: TableDto,
): TableQrTokenResponse {
  const token = `preview-qr-t${table.table_number}-v${table.qr_version}`;
  return {
    table_id: table.id,
    table_number: table.table_number,
    table_name: table.name,
    qr_version: table.qr_version,
    qr_token: token,
    qr_path: `/qr/${token}`,
    expires_at: new Date(Date.now() + 90 * 86_400_000).toISOString(),
  };
}
