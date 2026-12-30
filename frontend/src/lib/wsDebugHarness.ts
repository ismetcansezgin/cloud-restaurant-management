import type {
  RealtimeEvent,
  RealtimeEventType,
  WsChannel,
} from "../types/api";
import type { WsConnectionStatus } from "./wsClient";

export const WS_DEBUG_ROUTE = "/dev/ws-debug";
export const WS_DEBUG_MAX_LOG_ENTRIES = 100;

export const WS_DEBUG_EVENT_TYPES: readonly RealtimeEventType[] = [
  "new_order",
  "order_ready",
  "order_cancelled",
  "table_status_changed",
  "stock_updated",
] as const;

export type WsDebugEventFilter = RealtimeEventType | "all";
export type WsDebugChannelFilter = WsChannel | "all";

export interface WsDebugLogEntry {
  id: string;
  sequence: number;
  event: RealtimeEventType;
  channel: WsChannel;
  tenantId: string;
  receivedAt: string;
  eventTimestamp: string | null;
  latencyMs: number | null;
  summary: string;
  payload: RealtimeEvent;
  simulated: boolean;
}

export interface WsDebugMetrics {
  totalReceived: number;
  liveCount: number;
  simulatedCount: number;
  countsByEvent: Record<RealtimeEventType, number>;
  lastLatencyMs: number | null;
  avgLatencyMs: number | null;
  maxLatencyMs: number | null;
  subSecondDeliveryRate: number | null;
}

export type ConnectionBadgeVariant =
  | "success"
  | "warning"
  | "info"
  | "danger"
  | "neutral";

/**
 * Infer Redis/WebSocket fan-out channel for each canonical event type (`docs/api-contract.md` §5.7).
 */
export function inferEventChannel(eventType: RealtimeEventType): WsChannel {
  switch (eventType) {
    case "new_order":
    case "order_preparing":
    case "order_ready":
    case "order_cancelled":
      return "kds";
    case "table_status_changed":
    case "stock_updated":
      return "tables";
  }
}

/**
 * Extract the producer ISO-8601 timestamp field carried by each canonical event payload.
 */
export function extractEventTimestamp(event: RealtimeEvent): string | null {
  if (event.event === "new_order") {
    return typeof event.created_at === "string" && event.created_at.length > 0
      ? event.created_at
      : null;
  }
  return typeof event.timestamp === "string" && event.timestamp.length > 0
    ? event.timestamp
    : null;
}

/**
 * Compute non-negative millisecond latency between producer event timestamp and client receipt time.
 */
export function computeDeliveryLatencyMs(
  eventTimestamp: string | null,
  receivedAt: string,
): number | null {
  if (!eventTimestamp) return null;
  const eventMs = Date.parse(eventTimestamp);
  const receivedMs = Date.parse(receivedAt);
  if (!Number.isFinite(eventMs) || !Number.isFinite(receivedMs)) {
    return null;
  }
  return Math.max(0, Math.round(receivedMs - eventMs));
}

/**
 * Format a concise single-line summary for any canonical `RealtimeEvent`.
 */
export function summarizeRealtimeEvent(event: RealtimeEvent): string {
  switch (event.event) {
    case "new_order": {
      const itemCount = Array.isArray(event.items) ? event.items.length : 0;
      return `${event.table_name} (#${event.table_number}) · ${event.source.toUpperCase()} order · ${itemCount} item(s) · status: ${event.status}`;
    }
    case "order_preparing":
      return `${event.table_name} (#${event.table_number}) · order ${event.order_id} started (${event.status})`;
    case "order_ready":
      return `${event.table_name} (#${event.table_number}) · order ${event.order_id} marked ${event.status}`;
    case "order_cancelled":
      return `Table #${event.table_number} · order ${event.order_id} cancelled (${event.reason})`;
    case "table_status_changed":
      return `Table #${event.table_number} (${event.table_id}) -> ${event.status}`;
    case "stock_updated":
      return `Menu item ${event.menu_item_id} · stock_qty=${event.stock_qty} (${event.is_sold_out ? "SOLD OUT" : "in stock"})`;
  }
}

/**
 * Build a normalized log entry from a live or synthetic `RealtimeEvent`.
 */
export function createDebugLogEntry(
  event: RealtimeEvent,
  sequence: number,
  options: { receivedAt?: string; simulated?: boolean } = {},
): WsDebugLogEntry {
  const receivedAt = options.receivedAt ?? new Date().toISOString();
  const eventTimestamp = extractEventTimestamp(event);
  return {
    id: `ws-log-${sequence}-${event.event}`,
    sequence,
    event: event.event,
    channel: inferEventChannel(event.event),
    tenantId: event.tenant_id,
    receivedAt,
    eventTimestamp,
    latencyMs: computeDeliveryLatencyMs(eventTimestamp, receivedAt),
    summary: summarizeRealtimeEvent(event),
    payload: event,
    simulated: Boolean(options.simulated),
  };
}

/**
 * Prepend the newest debug entry and enforce bounded log history capacity.
 */
export function appendDebugLogEntry(
  entries: readonly WsDebugLogEntry[],
  nextEntry: WsDebugLogEntry,
  maxEntries: number = WS_DEBUG_MAX_LOG_ENTRIES,
): WsDebugLogEntry[] {
  const cap = Math.max(1, Math.floor(maxEntries));
  return [nextEntry, ...entries].slice(0, cap);
}

/**
 * Filter captured WebSocket debug entries by event type, channel, and search query.
 */
export function filterDebugLogEntries(
  entries: readonly WsDebugLogEntry[],
  options: {
    eventFilter?: WsDebugEventFilter;
    channelFilter?: WsDebugChannelFilter;
    search?: string;
  } = {},
): WsDebugLogEntry[] {
  const eventFilter = options.eventFilter ?? "all";
  const channelFilter = options.channelFilter ?? "all";
  const query = options.search?.trim().toLowerCase() ?? "";

  return entries.filter((entry) => {
    if (eventFilter !== "all" && entry.event !== eventFilter) {
      return false;
    }
    if (channelFilter !== "all" && entry.channel !== channelFilter) {
      return false;
    }
    if (!query) {
      return true;
    }

    const haystack = [
      entry.event,
      entry.tenantId,
      entry.summary,
      JSON.stringify(entry.payload),
    ]
      .join(" ")
      .toLowerCase();

    return haystack.includes(query);
  });
}

/**
 * Aggregate counts and NFR-1 sub-second latency metrics across captured entries (newest first).
 */
export function computeDebugMetrics(
  entries: readonly WsDebugLogEntry[],
): WsDebugMetrics {
  const countsByEvent: Record<RealtimeEventType, number> = {
    new_order: 0,
    order_preparing: 0,
    order_ready: 0,
    order_cancelled: 0,
    table_status_changed: 0,
    stock_updated: 0,
  };

  let liveCount = 0;
  let simulatedCount = 0;
  let lastLatencyMs: number | null = null;
  let latencySum = 0;
  let timedCount = 0;
  let maxLatencyMs: number | null = null;
  let subSecondCount = 0;

  for (const entry of entries) {
    countsByEvent[entry.event] += 1;
    if (entry.simulated) {
      simulatedCount += 1;
    } else {
      liveCount += 1;
    }

    if (entry.latencyMs !== null) {
      if (lastLatencyMs === null) {
        lastLatencyMs = entry.latencyMs;
      }
      latencySum += entry.latencyMs;
      timedCount += 1;
      if (maxLatencyMs === null || entry.latencyMs > maxLatencyMs) {
        maxLatencyMs = entry.latencyMs;
      }
      if (entry.latencyMs <= 1_000) {
        subSecondCount += 1;
      }
    }
  }

  return {
    totalReceived: entries.length,
    liveCount,
    simulatedCount,
    countsByEvent,
    lastLatencyMs,
    avgLatencyMs: timedCount > 0 ? Math.round(latencySum / timedCount) : null,
    maxLatencyMs,
    subSecondDeliveryRate:
      timedCount > 0 ? Math.round((subSecondCount / timedCount) * 100) : null,
  };
}

/**
 * Generate a contract-valid sample event for local dev harness verification when offline.
 */
export function createSyntheticSampleEvent(
  eventType: RealtimeEventType,
  tenantId: string,
  nowIso: string = new Date().toISOString(),
): RealtimeEvent {
  switch (eventType) {
    case "new_order":
      return {
        event: "new_order",
        tenant_id: tenantId,
        order_id: "00000000-0000-4000-8000-000000000101",
        table_id: "00000000-0000-4000-8000-000000000005",
        table_number: 5,
        table_name: "Table 5",
        source: "qr",
        status: "pending",
        items: [
          {
            menu_item_id: "00000000-0000-4000-8000-000000000201",
            name: "Adana Kebap",
            quantity: 2,
            notes: "No onions",
          },
        ],
        created_at: nowIso,
      };
    case "order_preparing":
      return {
        event: "order_preparing",
        tenant_id: tenantId,
        order_id: "00000000-0000-4000-8000-000000000101",
        table_id: "00000000-0000-4000-8000-000000000005",
        table_number: 5,
        table_name: "Table 5",
        status: "preparing",
        timestamp: nowIso,
      };
    case "order_ready":
      return {
        event: "order_ready",
        tenant_id: tenantId,
        order_id: "00000000-0000-4000-8000-000000000101",
        table_id: "00000000-0000-4000-8000-000000000005",
        table_number: 5,
        table_name: "Table 5",
        status: "ready",
        timestamp: nowIso,
      };
    case "order_cancelled":
      return {
        event: "order_cancelled",
        tenant_id: tenantId,
        order_id: "00000000-0000-4000-8000-000000000102",
        table_id: "00000000-0000-4000-8000-000000000003",
        table_number: 3,
        reason: "Customer changed mind",
        timestamp: nowIso,
      };
    case "table_status_changed":
      return {
        event: "table_status_changed",
        tenant_id: tenantId,
        table_id: "00000000-0000-4000-8000-000000000005",
        table_number: 5,
        status: "awaiting_order",
        timestamp: nowIso,
      };
    case "stock_updated":
      return {
        event: "stock_updated",
        tenant_id: tenantId,
        menu_item_id: "00000000-0000-4000-8000-000000000201",
        stock_qty: 0,
        is_sold_out: true,
        timestamp: nowIso,
      };
  }
}

/**
 * Map `WsConnectionStatus` to semantic `Badge` visual variant.
 */
export function getConnectionBadgeVariant(
  status: WsConnectionStatus,
): ConnectionBadgeVariant {
  switch (status) {
    case "connected":
      return "success";
    case "reconnecting":
      return "warning";
    case "connecting":
      return "info";
    case "error":
      return "danger";
    case "idle":
    case "disconnected":
      return "neutral";
  }
}
