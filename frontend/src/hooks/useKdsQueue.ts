import { useCallback, useEffect, useRef, useState } from "react";
import { useToast } from "@/components/ui";
import { useAuth } from "@/context/AuthContext";
import { useRealtime } from "@/context/RealtimeContext";
import { ApiClientError } from "@/lib/apiClient";
import { ordersApi } from "@/lib/apiEndpoints";
import {
  applyKdsOrderCancelledEvent,
  applyKdsOrderReadyEvent,
  computeKdsDeliveryLatencyMs,
  createPreviewKdsOrders,
  normalizeSnapshotKdsOrders,
  removeKdsOrderById,
  sortKdsOrdersFifo,
  updateKdsOrderStatus,
  upsertNewOrderEventFifo,
} from "@/lib/kdsTicket";
import type {
  KdsOrderDto,
  NewOrderEvent,
  OrderCancelledEvent,
  OrderPreparingEvent,
  OrderReadyEvent,
} from "@/types/api";

export type KdsQueueMode = "live" | "preview";

export interface UseKdsQueueOptions {
  onNewOrder?: (event: NewOrderEvent, latencyMs: number | null) => void;
  onOrderRemoved?: (orderId: string) => void;
}

export interface UseKdsQueueResult {
  mode: KdsQueueMode;
  orders: KdsOrderDto[];
  isLoading: boolean;
  isRefreshing: boolean;
  error: string | null;
  lastSyncedAt: string | null;
  lastDeliveryLatencyMs: number | null;
  completedCount: number;
  updatingOrderIds: ReadonlySet<string>;
  refreshQueue: (options?: {
    silent?: boolean;
    useSnapshot?: boolean;
  }) => Promise<void>;
  startPreparing: (order: KdsOrderDto) => Promise<void>;
  markReady: (order: KdsOrderDto) => Promise<void>;
  enterPreviewMode: () => void;
  exitPreviewMode: () => void;
  simulatePreviewOrder: (event: NewOrderEvent) => void;
  resetPreviewQueue: () => void;
}

function formatErrorMessage(error: unknown, fallback: string): string {
  if (error instanceof ApiClientError && error.detail) {
    return error.detail;
  }
  if (error instanceof Error && error.message) {
    return error.message;
  }
  return fallback;
}

/**
 * Live Kitchen Display System (KDS) queue controller (`FR-3`, `US-2`, `NFR-1`):
 * fetches `/api/v1/orders/kds`, subscribes to `new_order`, `order_ready`, and
 * `order_cancelled` WebSocket events, resyncs via `/api/v1/orders/snapshot?channels=kds`
 * on reconnect, and dispatches `preparing` / `ready` transitions with per-ticket locking.
 */
export function useKdsQueue(
  options: UseKdsQueueOptions = {},
): UseKdsQueueResult {
  const { isAuthenticated } = useAuth();
  const realtime = useRealtime();
  const { showToast } = useToast();

  const [mode, setMode] = useState<KdsQueueMode>("live");
  const [orders, setOrders] = useState<KdsOrderDto[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  const [isRefreshing, setIsRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [lastSyncedAt, setLastSyncedAt] = useState<string | null>(null);
  const [lastDeliveryLatencyMs, setLastDeliveryLatencyMs] = useState<
    number | null
  >(null);
  const [completedCount, setCompletedCount] = useState(0);
  const [updatingOrderIds, setUpdatingOrderIds] = useState<ReadonlySet<string>>(
    () => new Set(),
  );

  const mountedRef = useRef(true);
  const hasLoadedRef = useRef(false);
  const fetchSeqRef = useRef(0);
  const modeRef = useRef<KdsQueueMode>(mode);
  modeRef.current = mode;

  const updatingIdsRef = useRef<Set<string>>(new Set());

  const onNewOrderRef = useRef(options.onNewOrder);
  onNewOrderRef.current = options.onNewOrder;

  const onOrderRemovedRef = useRef(options.onOrderRemoved);
  onOrderRemovedRef.current = options.onOrderRemoved;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const addUpdatingId = useCallback((orderId: string) => {
    updatingIdsRef.current.add(orderId);
    setUpdatingOrderIds(new Set(updatingIdsRef.current));
  }, []);

  const removeUpdatingId = useCallback((orderId: string) => {
    updatingIdsRef.current.delete(orderId);
    if (mountedRef.current) {
      setUpdatingOrderIds(new Set(updatingIdsRef.current));
    }
  }, []);

  const refreshQueue = useCallback(
    async (refreshOptions: { silent?: boolean; useSnapshot?: boolean } = {}) => {
      if (!isAuthenticated || modeRef.current !== "live") {
        setIsLoading(false);
        setIsRefreshing(false);
        return;
      }

      const seq = ++fetchSeqRef.current;
      if (!refreshOptions.silent && !hasLoadedRef.current) {
        setIsLoading(true);
      }
      setIsRefreshing(true);

      try {
        let nextOrders: KdsOrderDto[];
        let syncedAt: string;

        if (refreshOptions.useSnapshot) {
          try {
            const snapshot = await ordersApi.getSnapshot(["kds"]);
            nextOrders = normalizeSnapshotKdsOrders(snapshot.kds_orders);
            syncedAt = snapshot.synced_at || new Date().toISOString();
          } catch {
            const res = await ordersApi.listKdsQueue();
            nextOrders = sortKdsOrdersFifo(res.orders);
            syncedAt = new Date().toISOString();
          }
        } else {
          const res = await ordersApi.listKdsQueue();
          nextOrders = sortKdsOrdersFifo(res.orders);
          syncedAt = new Date().toISOString();
        }

        if (
          !mountedRef.current ||
          seq !== fetchSeqRef.current ||
          modeRef.current !== "live"
        ) {
          return;
        }

        hasLoadedRef.current = true;
        setOrders(nextOrders);
        setError(null);
        setLastSyncedAt(syncedAt);
        setIsLoading(false);
        setIsRefreshing(false);
      } catch (err: unknown) {
        if (
          !mountedRef.current ||
          seq !== fetchSeqRef.current ||
          modeRef.current !== "live"
        ) {
          return;
        }
        setError(formatErrorMessage(err, "Unable to load kitchen queue."));
        setIsLoading(false);
        setIsRefreshing(false);
      }
    },
    [isAuthenticated],
  );

  // Initial load in live mode.
  useEffect(() => {
    if (mode === "live") {
      void refreshQueue();
    }
  }, [mode, refreshQueue]);

  // Reconnect resync using `/api/v1/orders/snapshot?channels=kds`.
  const prevReconnectCountRef = useRef(realtime.reconnectCount);
  useEffect(() => {
    if (
      mode === "live" &&
      realtime.reconnectCount > prevReconnectCountRef.current
    ) {
      void refreshQueue({ silent: true, useSnapshot: true });
    }
    prevReconnectCountRef.current = realtime.reconnectCount;
  }, [mode, realtime.reconnectCount, refreshQueue]);

  // Subscribe to live WebSocket events in live mode.
  useEffect(() => {
    if (mode !== "live") {
      return;
    }

    const unsubNewOrder = realtime.subscribe(
      "new_order",
      (event: NewOrderEvent) => {
        const latencyMs = computeKdsDeliveryLatencyMs(event.created_at);
        setOrders((prev) => upsertNewOrderEventFifo(prev, event));
        setLastDeliveryLatencyMs(latencyMs);
        setLastSyncedAt(new Date().toISOString());
        onNewOrderRef.current?.(event, latencyMs);
      },
    );

    const unsubOrderPreparing = realtime.subscribe(
      "order_preparing",
      (event: OrderPreparingEvent) => {
        setOrders((prev) =>
          updateKdsOrderStatus(prev, event.order_id, "preparing"),
        );
        setLastSyncedAt(event.timestamp || new Date().toISOString());
      },
    );

    const unsubOrderReady = realtime.subscribe(
      "order_ready",
      (event: OrderReadyEvent) => {
        setOrders((prev) => applyKdsOrderReadyEvent(prev, event));
        setLastSyncedAt(event.timestamp || new Date().toISOString());
        onOrderRemovedRef.current?.(event.order_id);
      },
    );

    const unsubOrderCancelled = realtime.subscribe(
      "order_cancelled",
      (event: OrderCancelledEvent) => {
        setOrders((prev) => applyKdsOrderCancelledEvent(prev, event));
        setLastSyncedAt(event.timestamp || new Date().toISOString());
        onOrderRemovedRef.current?.(event.order_id);
      },
    );

    return () => {
      unsubNewOrder();
      unsubOrderPreparing();
      unsubOrderReady();
      unsubOrderCancelled();
    };
  }, [mode, realtime]);

  const startPreparing = useCallback(
    async (order: KdsOrderDto) => {
      if (modeRef.current === "preview") {
        setOrders((prev) =>
          updateKdsOrderStatus(prev, order.order_id, "preparing"),
        );
        return;
      }

      if (
        order.status === "preparing" ||
        updatingIdsRef.current.has(order.order_id)
      ) {
        return;
      }

      addUpdatingId(order.order_id);
      try {
        await ordersApi.markPreparing(order.order_id);
        if (!mountedRef.current || modeRef.current !== "live") return;
        setOrders((prev) =>
          updateKdsOrderStatus(prev, order.order_id, "preparing"),
        );
        setLastSyncedAt(new Date().toISOString());
        showToast({
          title: `${order.table_name} marked Preparing`,
          variant: "info",
        });
      } catch (err: unknown) {
        if (!mountedRef.current) return;
        if (
          err instanceof ApiClientError &&
          (err.status === 404 || err.status === 409)
        ) {
          showToast({
            title: `${order.table_name} ticket changed`,
            description:
              err.detail || "Refreshing kitchen queue to sync latest status.",
            variant: "warning",
          });
          void refreshQueue({ silent: true });
        } else {
          showToast({
            title: `Could not start ${order.table_name}`,
            description: formatErrorMessage(
              err,
              "Unable to mark order as preparing.",
            ),
            variant: "error",
          });
        }
      } finally {
        removeUpdatingId(order.order_id);
      }
    },
    [addUpdatingId, refreshQueue, removeUpdatingId, showToast],
  );

  const markReady = useCallback(
    async (order: KdsOrderDto) => {
      if (modeRef.current === "preview") {
        setOrders((prev) => removeKdsOrderById(prev, order.order_id));
        onOrderRemovedRef.current?.(order.order_id);
        setCompletedCount((prev) => prev + 1);
        showToast({
          title: `${order.table_name} order marked Ready`,
          description: "Waiter tablets notified cleanly.",
          variant: "success",
        });
        return;
      }

      if (updatingIdsRef.current.has(order.order_id)) {
        return;
      }

      addUpdatingId(order.order_id);
      try {
        await ordersApi.markReady(order.order_id);
        if (!mountedRef.current || modeRef.current !== "live") return;
        setOrders((prev) => removeKdsOrderById(prev, order.order_id));
        onOrderRemovedRef.current?.(order.order_id);
        setCompletedCount((prev) => prev + 1);
        setLastSyncedAt(new Date().toISOString());
        showToast({
          title: `${order.table_name} order marked Ready`,
          description: "Waiter tablets notified via live WebSocket.",
          variant: "success",
        });
      } catch (err: unknown) {
        if (!mountedRef.current) return;
        if (
          err instanceof ApiClientError &&
          (err.status === 404 || err.status === 409)
        ) {
          showToast({
            title: `${order.table_name} ticket changed`,
            description:
              err.detail || "Refreshing kitchen queue to sync latest status.",
            variant: "warning",
          });
          void refreshQueue({ silent: true });
        } else {
          showToast({
            title: `Could not mark ${order.table_name} Ready`,
            description: formatErrorMessage(
              err,
              "Unable to complete ticket right now.",
            ),
            variant: "error",
          });
        }
      } finally {
        removeUpdatingId(order.order_id);
      }
    },
    [addUpdatingId, refreshQueue, removeUpdatingId, showToast],
  );

  const enterPreviewMode = useCallback(() => {
    modeRef.current = "preview";
    setMode("preview");
    setError(null);
    setIsLoading(false);
    setIsRefreshing(false);
    setOrders(createPreviewKdsOrders());
    setLastSyncedAt(new Date().toISOString());
  }, []);

  const exitPreviewMode = useCallback(() => {
    modeRef.current = "live";
    hasLoadedRef.current = false;
    setError(null);
    setIsLoading(true);
    setOrders([]);
    setMode("live");
  }, []);

  const simulatePreviewOrder = useCallback((event: NewOrderEvent) => {
    const latencyMs = computeKdsDeliveryLatencyMs(event.created_at);
    setOrders((prev) => upsertNewOrderEventFifo(prev, event));
    setLastDeliveryLatencyMs(latencyMs);
    setLastSyncedAt(new Date().toISOString());
    onNewOrderRef.current?.(event, latencyMs);
  }, []);

  const resetPreviewQueue = useCallback(() => {
    setOrders(createPreviewKdsOrders());
    setLastSyncedAt(new Date().toISOString());
  }, []);

  return {
    mode,
    orders,
    isLoading,
    isRefreshing,
    error,
    lastSyncedAt,
    lastDeliveryLatencyMs,
    completedCount,
    updatingOrderIds,
    refreshQueue,
    startPreparing,
    markReady,
    enterPreviewMode,
    exitPreviewMode,
    simulatePreviewOrder,
    resetPreviewQueue,
  };
}
