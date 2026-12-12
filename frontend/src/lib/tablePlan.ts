import type {
  TableDto,
  TableStatus,
  TableStatusChangedEvent,
} from "../types/api";

export type TableStatusFilter = TableStatus | "all";

export interface TableBillSummaryHint {
  grand_total: string;
  currency: string;
  open_order_count?: number;
  unready_order_count?: number;
}

export interface TablePlanItem extends TableDto {
  billSummary?: TableBillSummaryHint | null;
  hasReadyAlert?: boolean;
}

export interface TableStatusSummary {
  total: number;
  empty: number;
  occupied: number;
  awaiting_order: number;
}

export interface TableStatusVisualMeta {
  status: TableStatus;
  label: string;
  colorName: "Green" | "Blue" | "Yellow";
  description: string;
  cardClass: string;
  accentBarClass: string;
  numberBadgeClass: string;
  dotClass: string;
}

export const TABLE_STATUS_ORDER: readonly TableStatus[] = [
  "awaiting_order",
  "occupied",
  "empty",
] as const;

export const TABLE_STATUS_META: Readonly<
  Record<TableStatus, TableStatusVisualMeta>
> = {
  empty: {
    status: "empty",
    label: "Empty",
    colorName: "Green",
    description: "Ready to seat guests",
    cardClass:
      "bg-table-emptyBg border-table-emptyBorder text-table-emptyFg hover:brightness-[0.98]",
    accentBarClass: "bg-emerald-500",
    numberBadgeClass: "bg-emerald-600 text-white dark:bg-emerald-500",
    dotClass: "bg-emerald-500",
  },
  occupied: {
    status: "occupied",
    label: "Occupied",
    colorName: "Blue",
    description: "Guests seated · active check",
    cardClass:
      "bg-table-occupiedBg border-table-occupiedBorder text-table-occupiedFg hover:brightness-[0.98]",
    accentBarClass: "bg-blue-500",
    numberBadgeClass: "bg-blue-600 text-white dark:bg-blue-500",
    dotClass: "bg-blue-500",
  },
  awaiting_order: {
    status: "awaiting_order",
    label: "Awaiting Order",
    colorName: "Yellow",
    description: "Kitchen ticket in progress",
    cardClass:
      "bg-table-awaitingBg border-table-awaitingBorder text-table-awaitingFg hover:brightness-[0.98]",
    accentBarClass: "bg-amber-500",
    numberBadgeClass: "bg-amber-500 text-slate-950 dark:bg-amber-400",
    dotClass: "bg-amber-500",
  },
} as const;

export const PREVIEW_TABLES: readonly TablePlanItem[] = [
  {
    id: "00000000-0000-4000-8000-000000000101",
    table_number: 1,
    name: "Table 1",
    capacity: 2,
    status: "empty",
    qr_version: 1,
    updated_at: "2026-12-12T12:00:00Z",
    billSummary: null,
  },
  {
    id: "00000000-0000-4000-8000-000000000102",
    table_number: 2,
    name: "Table 2",
    capacity: 2,
    status: "occupied",
    qr_version: 1,
    updated_at: "2026-12-12T12:10:00Z",
    billSummary: {
      grand_total: "264.00",
      currency: "TRY",
      open_order_count: 1,
      unready_order_count: 0,
    },
    hasReadyAlert: true,
  },
  {
    id: "00000000-0000-4000-8000-000000000103",
    table_number: 3,
    name: "Table 3",
    capacity: 4,
    status: "awaiting_order",
    qr_version: 1,
    updated_at: "2026-12-12T12:15:00Z",
    billSummary: {
      grand_total: "495.00",
      currency: "TRY",
      open_order_count: 2,
      unready_order_count: 1,
    },
  },
  {
    id: "00000000-0000-4000-8000-000000000104",
    table_number: 4,
    name: "Table 4",
    capacity: 4,
    status: "empty",
    qr_version: 1,
    updated_at: "2026-12-12T12:00:00Z",
    billSummary: null,
  },
  {
    id: "00000000-0000-4000-8000-000000000105",
    table_number: 5,
    name: "Window Table 5",
    capacity: 4,
    status: "awaiting_order",
    qr_version: 1,
    updated_at: "2026-12-12T12:18:00Z",
    billSummary: {
      grand_total: "620.00",
      currency: "TRY",
      open_order_count: 2,
      unready_order_count: 2,
    },
  },
  {
    id: "00000000-0000-4000-8000-000000000106",
    table_number: 6,
    name: "Table 6",
    capacity: 4,
    status: "occupied",
    qr_version: 1,
    updated_at: "2026-12-12T12:05:00Z",
    billSummary: {
      grand_total: "385.00",
      currency: "TRY",
      open_order_count: 1,
      unready_order_count: 0,
    },
  },
  {
    id: "00000000-0000-4000-8000-000000000107",
    table_number: 7,
    name: "Table 7",
    capacity: 6,
    status: "empty",
    qr_version: 1,
    updated_at: "2026-12-12T12:00:00Z",
    billSummary: null,
  },
  {
    id: "00000000-0000-4000-8000-000000000108",
    table_number: 8,
    name: "Patio 8",
    capacity: 6,
    status: "occupied",
    qr_version: 1,
    updated_at: "2026-12-12T12:12:00Z",
    billSummary: {
      grand_total: "840.50",
      currency: "TRY",
      open_order_count: 3,
      unready_order_count: 0,
    },
  },
  {
    id: "00000000-0000-4000-8000-000000000109",
    table_number: 9,
    name: "Table 9",
    capacity: 2,
    status: "empty",
    qr_version: 1,
    updated_at: "2026-12-12T12:00:00Z",
    billSummary: null,
  },
  {
    id: "00000000-0000-4000-8000-000000000110",
    table_number: 10,
    name: "Table 10",
    capacity: 4,
    status: "awaiting_order",
    qr_version: 1,
    updated_at: "2026-12-12T12:20:00Z",
    billSummary: {
      grand_total: "198.00",
      currency: "TRY",
      open_order_count: 1,
      unready_order_count: 1,
    },
  },
  {
    id: "00000000-0000-4000-8000-000000000111",
    table_number: 11,
    name: "Table 11",
    capacity: 4,
    status: "empty",
    qr_version: 1,
    updated_at: "2026-12-12T12:00:00Z",
    billSummary: null,
  },
  {
    id: "00000000-0000-4000-8000-000000000112",
    table_number: 12,
    name: "Terrace 12",
    capacity: 6,
    status: "occupied",
    qr_version: 1,
    updated_at: "2026-12-12T12:14:00Z",
    billSummary: {
      grand_total: "530.00",
      currency: "TRY",
      open_order_count: 2,
      unready_order_count: 0,
    },
    hasReadyAlert: true,
  },
] as const;

/**
 * Sort tables deterministically ascending by `table_number`, tie-breaking by `name` and `id`.
 */
export function sortTablesByNumber<
  T extends Pick<TableDto, "id" | "table_number" | "name">,
>(tables: readonly T[]): T[] {
  return [...tables].sort((a, b) => {
    if (a.table_number !== b.table_number) {
      return a.table_number - b.table_number;
    }
    const nameCompare = a.name.localeCompare(b.name);
    if (nameCompare !== 0) return nameCompare;
    return a.id.localeCompare(b.id);
  });
}

/**
 * Compute aggregate counts across all table statuses for legend pills and badges.
 */
export function computeTableStatusSummary(
  tables: readonly Pick<TableDto, "status">[],
): TableStatusSummary {
  let empty = 0;
  let occupied = 0;
  let awaitingOrder = 0;

  for (const table of tables) {
    if (table.status === "empty") {
      empty += 1;
    } else if (table.status === "occupied") {
      occupied += 1;
    } else if (table.status === "awaiting_order") {
      awaitingOrder += 1;
    }
  }

  return {
    total: tables.length,
    empty,
    occupied,
    awaiting_order: awaitingOrder,
  };
}

/**
 * Filter tables by status pill and case-insensitive substring query (`name`, `#`, or `table <num>`).
 */
export function filterTables<
  T extends Pick<TableDto, "table_number" | "name" | "status">,
>(
  tables: readonly T[],
  options: { statusFilter?: TableStatusFilter; search?: string } = {},
): T[] {
  const statusFilter = options.statusFilter ?? "all";
  const query = options.search?.trim().toLowerCase() ?? "";

  return tables.filter((table) => {
    if (statusFilter !== "all" && table.status !== statusFilter) {
      return false;
    }
    if (!query) {
      return true;
    }

    const haystack = `${table.name} table ${table.table_number} ${table.table_number}`
      .toLowerCase();
    return haystack.includes(query);
  });
}

/**
 * Apply an inbound `table_status_changed` WebSocket event immutably; preserves array reference if unchanged.
 */
export function applyTableStatusEvent<T extends TableDto>(
  tables: readonly T[],
  event: TableStatusChangedEvent,
): T[] {
  const index = tables.findIndex((table) => table.id === event.table_id);
  if (index === -1) {
    return tables as T[];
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
 * Format a frozen decimal currency string without IEEE-754 float rounding drift.
 */
export function formatTableCurrency(
  amount: string,
  currency: string = "TRY",
): string {
  const trimmedAmount = amount.trim() || "0.00";
  const trimmedCurrency = currency.trim() || "TRY";
  return `${trimmedAmount} ${trimmedCurrency}`;
}
