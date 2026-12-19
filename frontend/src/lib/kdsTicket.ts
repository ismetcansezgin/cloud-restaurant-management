import type {
  KdsOrderDto,
  NewOrderEvent,
  OrderCancelledEvent,
  OrderReadyEvent,
  OrderSource,
  SnapshotOrderDto,
} from "../types/api";

export const KDS_WARNING_THRESHOLD_SECONDS = 600;
export const KDS_URGENT_THRESHOLD_SECONDS = 1_200;

export type KdsUrgencyLevel = "normal" | "warning" | "urgent";

export type KdsSourceFilter = "all" | OrderSource;

export type KdsStatusFilter = "all" | "pending" | "preparing";

export interface KdsQueueFilterOptions {
  sourceFilter?: KdsSourceFilter;
  statusFilter?: KdsStatusFilter;
}

export interface KdsSourceMeta {
  label: "QR" | "Waiter";
  badgeVariant: "brand" | "info";
}

export interface KdsTicketSummary {
  total: number;
  pending: number;
  preparing: number;
  qrCount: number;
  waiterCount: number;
  urgentCount: number;
}

/**
 * Sort active KDS orders chronologically FIFO (`created_at ASC`), tie-breaking by `order_id`.
 */
export function sortKdsOrdersFifo(
  orders: readonly KdsOrderDto[],
): KdsOrderDto[] {
  return [...orders].sort((a, b) => {
    const aMs = Date.parse(a.created_at);
    const bMs = Date.parse(b.created_at);

    if (Number.isFinite(aMs) && Number.isFinite(bMs)) {
      if (aMs !== bMs) {
        return aMs - bMs;
      }
    } else {
      const lex = a.created_at.localeCompare(b.created_at);
      if (lex !== 0) return lex;
    }

    return a.order_id.localeCompare(b.order_id);
  });
}

/**
 * Compute non-negative elapsed seconds since `createdAt`; returns `0` for invalid dates.
 */
export function computeElapsedSeconds(
  createdAt: string,
  nowMs: number = Date.now(),
): number {
  const createdMs = Date.parse(createdAt);
  if (!Number.isFinite(createdMs) || !Number.isFinite(nowMs)) {
    return 0;
  }
  return Math.max(0, Math.floor((nowMs - createdMs) / 1_000));
}

/**
 * Format elapsed seconds into `MM:SS` (< 1 hour) or `H:MM:SS` (>= 1 hour).
 */
export function formatElapsedTimer(elapsedSeconds: number): string {
  const safe = Number.isFinite(elapsedSeconds)
    ? Math.max(0, Math.floor(elapsedSeconds))
    : 0;
  const hours = Math.floor(safe / 3_600);
  const minutes = Math.floor((safe % 3_600) / 60);
  const seconds = safe % 60;

  if (hours > 0) {
    return `${hours}:${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}`;
  }
  return `${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}`;
}

/**
 * Derive kitchen urgency tier from elapsed ticket seconds (`10m` warning, `20m` urgent).
 */
export function getKdsUrgencyLevel(elapsedSeconds: number): KdsUrgencyLevel {
  const safe = Number.isFinite(elapsedSeconds) ? elapsedSeconds : 0;
  if (safe >= KDS_URGENT_THRESHOLD_SECONDS) {
    return "urgent";
  }
  if (safe >= KDS_WARNING_THRESHOLD_SECONDS) {
    return "warning";
  }
  return "normal";
}

/**
 * Return badge label and visual variant for `qr` vs `waiter` ticket origins.
 */
export function getOrderSourceMeta(source: OrderSource): KdsSourceMeta {
  if (source === "qr") {
    return { label: "QR", badgeVariant: "brand" };
  }
  return { label: "Waiter", badgeVariant: "info" };
}

/**
 * Count total unit quantities across all dish lines on a kitchen ticket.
 */
export function countOrderItemUnits(order: Pick<KdsOrderDto, "items">): number {
  let total = 0;
  for (const item of order.items) {
    if (Number.isFinite(item.quantity) && item.quantity > 0) {
      total += Math.floor(item.quantity);
    }
  }
  return total;
}

/**
 * Upsert an inbound `new_order` WebSocket payload into active FIFO queue without duplicates.
 */
export function upsertNewOrderEventFifo(
  orders: readonly KdsOrderDto[],
  event: NewOrderEvent,
): KdsOrderDto[] {
  const nextOrder: KdsOrderDto = {
    order_id: event.order_id,
    table_id: event.table_id,
    table_number: event.table_number,
    table_name: event.table_name,
    source: event.source,
    status: event.status,
    items: [...event.items],
    created_at: event.created_at,
  };

  const existingIndex = orders.findIndex(
    (order) => order.order_id === event.order_id,
  );
  if (existingIndex === -1) {
    return sortKdsOrdersFifo([...orders, nextOrder]);
  }

  const replaced = [...orders];
  replaced[existingIndex] = nextOrder;
  return sortKdsOrdersFifo(replaced);
}

/**
 * Remove a completed or cancelled ticket immutably from the active KDS queue.
 */
export function removeKdsOrderById(
  orders: readonly KdsOrderDto[],
  orderId: string,
): KdsOrderDto[] {
  return orders.filter((order) => order.order_id !== orderId);
}

/**
 * Filter active KDS tickets by source and/or status while preserving strict FIFO order.
 */
export function filterKdsOrders(
  orders: readonly KdsOrderDto[],
  options: KdsQueueFilterOptions = {},
): KdsOrderDto[] {
  const { sourceFilter = "all", statusFilter = "all" } = options;
  const filtered = orders.filter((order) => {
    if (sourceFilter !== "all" && order.source !== sourceFilter) {
      return false;
    }
    if (statusFilter !== "all" && order.status !== statusFilter) {
      return false;
    }
    return true;
  });
  return sortKdsOrdersFifo(filtered);
}

/**
 * Immutably update a ticket's status without changing its FIFO chronological position.
 * Returns the original array reference if the order is missing or already has `nextStatus`.
 */
export function updateKdsOrderStatus(
  orders: readonly KdsOrderDto[],
  orderId: string,
  nextStatus: "pending" | "preparing",
): KdsOrderDto[] {
  const index = orders.findIndex((order) => order.order_id === orderId);
  if (index === -1 || orders[index].status === nextStatus) {
    return orders as KdsOrderDto[];
  }
  const next = [...orders];
  next[index] = { ...orders[index], status: nextStatus };
  return next;
}

/**
 * Apply an `order_ready` WebSocket event by removing the ticket from the active queue.
 * Returns the original array reference if the ticket is not present.
 */
export function applyKdsOrderReadyEvent(
  orders: readonly KdsOrderDto[],
  event: OrderReadyEvent,
): KdsOrderDto[] {
  const index = orders.findIndex((order) => order.order_id === event.order_id);
  if (index === -1) {
    return orders as KdsOrderDto[];
  }
  return orders.filter((order) => order.order_id !== event.order_id);
}

/**
 * Apply an `order_cancelled` WebSocket event by removing the ticket from the active queue.
 * Returns the original array reference if the ticket is not present.
 */
export function applyKdsOrderCancelledEvent(
  orders: readonly KdsOrderDto[],
  event: OrderCancelledEvent,
): KdsOrderDto[] {
  const index = orders.findIndex((order) => order.order_id === event.order_id);
  if (index === -1) {
    return orders as KdsOrderDto[];
  }
  return orders.filter((order) => order.order_id !== event.order_id);
}

/**
 * Compute non-negative clamped delivery latency in ms between `createdAt` and receipt time.
 * Returns `null` when either timestamp is invalid.
 */
export function computeKdsDeliveryLatencyMs(
  createdAt: string,
  receivedAtMs: number = Date.now(),
): number | null {
  const createdMs = Date.parse(createdAt);
  if (!Number.isFinite(createdMs) || !Number.isFinite(receivedAtMs)) {
    return null;
  }
  return Math.max(0, Math.round(receivedAtMs - createdMs));
}

/**
 * Normalize snapshot `kds_orders` into strictly FIFO-sorted active (`pending` | `preparing`) tickets.
 */
export function normalizeSnapshotKdsOrders(
  orders: readonly SnapshotOrderDto[],
): KdsOrderDto[] {
  const active: KdsOrderDto[] = [];
  for (const order of orders) {
    if (order.status === "pending" || order.status === "preparing") {
      active.push({
        order_id: order.order_id,
        table_id: order.table_id,
        table_number: order.table_number,
        table_name: order.table_name,
        source: order.source,
        status: order.status,
        items: order.items.map((item) => ({ ...item })),
        created_at: order.created_at,
      });
    }
  }
  return sortKdsOrdersFifo(active);
}

/**
 * Aggregate active queue tallies across statuses, sources, and urgent tickets.
 */
export function computeKdsSummary(
  orders: readonly KdsOrderDto[],
  nowMs: number = Date.now(),
): KdsTicketSummary {
  let pending = 0;
  let preparing = 0;
  let qrCount = 0;
  let waiterCount = 0;
  let urgentCount = 0;

  for (const order of orders) {
    if (order.status === "pending") {
      pending += 1;
    } else if (order.status === "preparing") {
      preparing += 1;
    }

    if (order.source === "qr") {
      qrCount += 1;
    } else if (order.source === "waiter") {
      waiterCount += 1;
    }

    const elapsed = computeElapsedSeconds(order.created_at, nowMs);
    if (getKdsUrgencyLevel(elapsed) === "urgent") {
      urgentCount += 1;
    }
  }

  return {
    total: orders.length,
    pending,
    preparing,
    qrCount,
    waiterCount,
    urgentCount,
  };
}

/**
 * Build 4 realistic active FIFO kitchen orders (`2m`, `8m`, `14m`, `23m` old) for KDS preview.
 */
export function createPreviewKdsOrders(
  nowMs: number = Date.now(),
): KdsOrderDto[] {
  const isoAgo = (minutes: number): string =>
    new Date(nowMs - minutes * 60 * 1_000).toISOString();

  return sortKdsOrdersFifo([
    {
      order_id: "00000000-0000-4000-8000-000000001001",
      table_id: "00000000-0000-4000-8000-000000000105",
      table_number: 5,
      table_name: "Window Table 5",
      source: "qr",
      status: "preparing",
      items: [
        {
          menu_item_id: "00000000-0000-4000-8000-000000000201",
          name: "Adana Kebap",
          quantity: 2,
          notes: "No onions",
        },
        {
          menu_item_id: "00000000-0000-4000-8000-000000000206",
          name: "Coban Salata",
          quantity: 1,
          notes: null,
        },
      ],
      created_at: isoAgo(23),
    },
    {
      order_id: "00000000-0000-4000-8000-000000001002",
      table_id: "00000000-0000-4000-8000-000000000103",
      table_number: 3,
      table_name: "Table 3",
      source: "waiter",
      status: "preparing",
      items: [
        {
          menu_item_id: "00000000-0000-4000-8000-000000000202",
          name: "Iskender Kebap",
          quantity: 1,
          notes: "Extra butter sauce",
        },
      ],
      created_at: isoAgo(14),
    },
    {
      order_id: "00000000-0000-4000-8000-000000001003",
      table_id: "00000000-0000-4000-8000-000000000110",
      table_number: 10,
      table_name: "Table 10",
      source: "qr",
      status: "pending",
      items: [
        {
          menu_item_id: "00000000-0000-4000-8000-000000000204",
          name: "Mercimek Corbasi",
          quantity: 3,
          notes: "Extra spicy",
        },
        {
          menu_item_id: "00000000-0000-4000-8000-000000000207",
          name: "Patates Kizartmasi",
          quantity: 2,
          notes: null,
        },
      ],
      created_at: isoAgo(8),
    },
    {
      order_id: "00000000-0000-4000-8000-000000001004",
      table_id: "00000000-0000-4000-8000-000000000108",
      table_number: 8,
      table_name: "Patio 8",
      source: "waiter",
      status: "pending",
      items: [
        {
          menu_item_id: "00000000-0000-4000-8000-000000000210",
          name: "Fistikli Baklava",
          quantity: 2,
          notes: null,
        },
      ],
      created_at: isoAgo(2),
    },
  ]);
}
