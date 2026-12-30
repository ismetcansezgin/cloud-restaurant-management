import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { useToast } from "@/components/ui";
import { useAuth } from "@/context/AuthContext";
import { useRealtime } from "@/context/RealtimeContext";
import { ApiClientError } from "@/lib/apiClient";
import { billingApi, ordersApi, tablesApi } from "@/lib/apiEndpoints";
import {
  PREVIEW_TABLES,
  applyLiveNewOrderToTables,
  applyLiveOrderReadyToTables,
  applyLiveTableStatusEvent,
  applyTableBillPreview,
  clearTableReadyAlert,
  getBillPreviewFetchTargetIds,
  mergeTablesWithSnapshotAndBills,
  type TablePlanItem,
} from "@/lib/tablePlan";
import type {
  ActiveTableBillSummary,
  NewOrderEvent,
  OrderCancelledEvent,
  OrderReadyEvent,
  SnapshotOrderDto,
  TableBillPreviewResponse,
  TableStatus,
  TableStatusChangedEvent,
} from "@/types/api";

export type WaiterFloorPlanMode = "live" | "preview";

export interface WaiterReadyAlert {
  order_id: string;
  table_id: string;
  table_number: number;
  table_name: string;
  timestamp: string;
}

export interface UseWaiterFloorPlanResult {
  mode: WaiterFloorPlanMode;
  tables: TablePlanItem[];
  selectedTableId: string | null;
  selectedTable: TablePlanItem | null;
  selectedBillPreview: TableBillPreviewResponse | null;
  isBillPreviewLoading: boolean;
  readyAlerts: readonly WaiterReadyAlert[];
  isLoading: boolean;
  isRefreshing: boolean;
  updatingTableId: string | null;
  deliveringOrderId: string | null;
  cancellingOrderId: string | null;
  error: string | null;
  lastSyncedAt: string | null;
  setSelectedTableId: (tableId: string | null) => void;
  refreshFloorPlan: (options?: { silent?: boolean }) => Promise<void>;
  refreshSelectedBill: () => Promise<void>;
  updateTableStatus: (
    table: TablePlanItem,
    nextStatus: TableStatus,
  ) => Promise<void>;
  markOrderDelivered: (orderId: string, tableId: string) => Promise<void>;
  cancelOrder: (
    orderId: string,
    tableId: string,
    reason: string,
  ) => Promise<boolean>;
  dismissReadyAlert: (orderId: string, tableId?: string) => void;
  enterPreviewMode: () => void;
  exitPreviewMode: () => void;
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

function toReadyAlertsFromSnapshot(
  orders: readonly SnapshotOrderDto[],
): WaiterReadyAlert[] {
  return orders.map((order) => ({
    order_id: order.order_id,
    table_id: order.table_id,
    table_number: order.table_number,
    table_name: order.table_name,
    timestamp: order.created_at,
  }));
}

/**
 * Live Waiter Tablet Floor Plan controller (`FR-5`, `US-1`): fetches `/api/v1/tables`,
 * `/api/v1/orders/snapshot`, and per-table `/api/v1/bills/table/{table_id}` previews,
 * subscribes to multi-tab WebSocket updates, and resyncs automatically after reconnect.
 */
export function useWaiterFloorPlan(): UseWaiterFloorPlanResult {
  const { user, isAuthenticated } = useAuth();
  const realtime = useRealtime();
  const { showToast } = useToast();

  const [mode, setMode] = useState<WaiterFloorPlanMode>("live");
  const [tables, setTables] = useState<TablePlanItem[]>([]);
  const [selectedTableId, setSelectedTableId] = useState<string | null>(null);
  const [billPreviewsByTableId, setBillPreviewsByTableId] = useState<
    Record<string, TableBillPreviewResponse | null>
  >({});
  const [isBillPreviewLoading, setIsBillPreviewLoading] = useState(false);
  const [readyAlerts, setReadyAlerts] = useState<WaiterReadyAlert[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  const [isRefreshing, setIsRefreshing] = useState(false);
  const [updatingTableId, setUpdatingTableId] = useState<string | null>(null);
  const [deliveringOrderId, setDeliveringOrderId] = useState<string | null>(
    null,
  );
  const [cancellingOrderId, setCancellingOrderId] = useState<string | null>(
    null,
  );
  const [error, setError] = useState<string | null>(null);
  const [lastSyncedAt, setLastSyncedAt] = useState<string | null>(null);

  const mountedRef = useRef(true);
  const fetchSeqRef = useRef(0);
  const billPreviewsRef = useRef(billPreviewsByTableId);
  billPreviewsRef.current = billPreviewsByTableId;
  const modeRef = useRef(mode);
  modeRef.current = mode;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const canFetchActiveBills =
    user?.role === "manager" || user?.role === "cashier";

  const fetchSingleTablePreview = useCallback(async (tableId: string) => {
    try {
      const preview = await billingApi.getTablePreview(tableId);
      if (!mountedRef.current || modeRef.current !== "live") return null;
      setBillPreviewsByTableId((prev) => ({ ...prev, [tableId]: preview }));
      setTables((prev) => applyTableBillPreview(prev, preview));
      return preview;
    } catch {
      return null;
    }
  }, []);

  const refreshFloorPlan = useCallback(
    async (options: { silent?: boolean } = {}) => {
      if (!isAuthenticated || modeRef.current !== "live") {
        setIsLoading(false);
        setIsRefreshing(false);
        return;
      }

      const seq = ++fetchSeqRef.current;
      if (!options.silent) {
        setIsLoading((prev) => prev || tables.length === 0);
      }
      setIsRefreshing(true);

      try {
        const activeBillsPromise: Promise<ActiveTableBillSummary[] | null> =
          canFetchActiveBills
            ? billingApi
                .listActiveBills()
                .then((res) => res.tables)
                .catch(() => null)
            : Promise.resolve(null);

        const [tableList, snapshotRes, activeBills] = await Promise.all([
          tablesApi.list(),
          ordersApi.getSnapshot(["tables", "kds"]).catch(() => null),
          activeBillsPromise,
        ]);

        if (!mountedRef.current || seq !== fetchSeqRef.current) return;

        const merged = mergeTablesWithSnapshotAndBills(tableList.items, {
          snapshotTables: snapshotRes?.tables ?? null,
          activeBills,
          billPreviews: billPreviewsRef.current,
        });

        setTables(merged);
        if (snapshotRes) {
          setReadyAlerts(toReadyAlertsFromSnapshot(snapshotRes.ready_orders));
        }
        setSelectedTableId((prevId) => {
          if (prevId && merged.some((table) => table.id === prevId)) {
            return prevId;
          }
          return merged[0]?.id ?? null;
        });
        setError(null);
        setIsLoading(false);
        setIsRefreshing(false);
        setLastSyncedAt(snapshotRes?.synced_at ?? new Date().toISOString());

        const previewTargetIds = getBillPreviewFetchTargetIds(merged);
        if (previewTargetIds.length > 0) {
          const results = await Promise.allSettled(
            previewTargetIds.map((tableId) =>
              billingApi.getTablePreview(tableId),
            ),
          );
          if (!mountedRef.current || seq !== fetchSeqRef.current) return;

          const fetchedPreviews: Record<string, TableBillPreviewResponse> = {};
          for (const result of results) {
            if (result.status === "fulfilled") {
              fetchedPreviews[result.value.table_id] = result.value;
            }
          }

          if (Object.keys(fetchedPreviews).length > 0) {
            setBillPreviewsByTableId((prev) => ({
              ...prev,
              ...fetchedPreviews,
            }));
            setTables((prevTables) => {
              let nextTables = prevTables;
              for (const preview of Object.values(fetchedPreviews)) {
                nextTables = applyTableBillPreview(nextTables, preview);
              }
              return nextTables;
            });
          }
        }
      } catch (err: unknown) {
        if (!mountedRef.current || seq !== fetchSeqRef.current) return;
        setError(formatErrorMessage(err, "Unable to load dining tables."));
        setIsLoading(false);
        setIsRefreshing(false);
      }
    },
    [canFetchActiveBills, isAuthenticated, tables.length],
  );

  useEffect(() => {
    if (mode === "live") {
      void refreshFloorPlan();
    }
  }, [mode, refreshFloorPlan]);

  const prevReconnectCountRef = useRef(realtime.reconnectCount);
  useEffect(() => {
    if (
      mode === "live" &&
      realtime.reconnectCount > prevReconnectCountRef.current
    ) {
      void refreshFloorPlan({ silent: true });
    }
    prevReconnectCountRef.current = realtime.reconnectCount;
  }, [mode, realtime.reconnectCount, refreshFloorPlan]);

  useEffect(() => {
    if (mode !== "live" || !selectedTableId) {
      return;
    }

    let cancelled = false;
    setIsBillPreviewLoading(true);
    void billingApi
      .getTablePreview(selectedTableId)
      .then((preview) => {
        if (cancelled || !mountedRef.current || modeRef.current !== "live") {
          return;
        }
        setBillPreviewsByTableId((prev) => ({
          ...prev,
          [preview.table_id]: preview,
        }));
        setTables((prev) => applyTableBillPreview(prev, preview));
      })
      .catch(() => {
        // Ignore background bill preview failures when selected table changes quickly.
      })
      .finally(() => {
        if (!cancelled && mountedRef.current) {
          setIsBillPreviewLoading(false);
        }
      });

    return () => {
      cancelled = true;
    };
  }, [mode, selectedTableId]);

  useEffect(() => {
    if (mode !== "live") return;

    const unsubTableStatus = realtime.subscribe(
      "table_status_changed",
      (event: TableStatusChangedEvent) => {
        setTables((prev) => applyLiveTableStatusEvent(prev, event));
        setLastSyncedAt(event.timestamp);
        if (event.status === "empty") {
          setBillPreviewsByTableId((prev) => ({
            ...prev,
            [event.table_id]: null,
          }));
          setReadyAlerts((prev) =>
            prev.filter((alert) => alert.table_id !== event.table_id),
          );
        } else {
          void fetchSingleTablePreview(event.table_id);
        }
      },
    );

    const unsubNewOrder = realtime.subscribe(
      "new_order",
      (event: NewOrderEvent) => {
        setTables((prev) => applyLiveNewOrderToTables(prev, event));
        setLastSyncedAt(event.created_at);
        void fetchSingleTablePreview(event.table_id);
      },
    );

    const unsubOrderReady = realtime.subscribe(
      "order_ready",
      (event: OrderReadyEvent) => {
        setTables((prev) => applyLiveOrderReadyToTables(prev, event));
        setLastSyncedAt(event.timestamp);
        setReadyAlerts((prev) => {
          if (prev.some((item) => item.order_id === event.order_id)) {
            return prev;
          }
          return [
            {
              order_id: event.order_id,
              table_id: event.table_id,
              table_number: event.table_number,
              table_name: event.table_name,
              timestamp: event.timestamp,
            },
            ...prev,
          ];
        });
        void fetchSingleTablePreview(event.table_id);
      },
    );

    const unsubOrderCancelled = realtime.subscribe(
      "order_cancelled",
      (event: OrderCancelledEvent) => {
        setLastSyncedAt(event.timestamp);
        setReadyAlerts((prev) =>
          prev.filter((item) => item.order_id !== event.order_id),
        );
        void fetchSingleTablePreview(event.table_id);
        void refreshFloorPlan({ silent: true });
      },
    );

    return () => {
      unsubTableStatus();
      unsubNewOrder();
      unsubOrderReady();
      unsubOrderCancelled();
    };
  }, [fetchSingleTablePreview, mode, realtime, refreshFloorPlan]);

  const refreshSelectedBill = useCallback(async () => {
    if (mode !== "live" || !selectedTableId) return;
    setIsBillPreviewLoading(true);
    try {
      await fetchSingleTablePreview(selectedTableId);
    } finally {
      if (mountedRef.current) {
        setIsBillPreviewLoading(false);
      }
    }
  }, [fetchSingleTablePreview, mode, selectedTableId]);

  const updateTableStatus = useCallback(
    async (table: TablePlanItem, nextStatus: TableStatus) => {
      if (table.status === nextStatus) return;

      if (mode === "preview") {
        setTables((prev) =>
          applyLiveTableStatusEvent(prev, {
            event: "table_status_changed",
            tenant_id: "preview",
            table_id: table.id,
            table_number: table.table_number,
            status: nextStatus,
            timestamp: new Date().toISOString(),
          }),
        );
        setSelectedTableId(table.id);
        setLastSyncedAt(new Date().toISOString());
        return;
      }

      setUpdatingTableId(table.id);
      try {
        const updated = await tablesApi.update(table.id, {
          status: nextStatus,
        });
        if (!mountedRef.current) return;

        setTables((prev) =>
          applyLiveTableStatusEvent(prev, {
            event: "table_status_changed",
            tenant_id: user?.tenant_id ?? "",
            table_id: updated.id,
            table_number: updated.table_number,
            status: updated.status,
            timestamp: updated.updated_at,
          }),
        );
        setSelectedTableId(updated.id);
        setLastSyncedAt(updated.updated_at);
        if (updated.status === "empty") {
          setBillPreviewsByTableId((prev) => ({
            ...prev,
            [updated.id]: null,
          }));
          setReadyAlerts((prev) =>
            prev.filter((alert) => alert.table_id !== updated.id),
          );
        } else {
          void fetchSingleTablePreview(updated.id);
        }

        showToast({
          title: `${updated.name} updated`,
          description: `Status set to ${updated.status.replace("_", " ")}.`,
          variant: "success",
          durationMs: 3000,
        });
      } catch (err: unknown) {
        if (!mountedRef.current) return;
        showToast({
          title: `Failed to update ${table.name}`,
          description: formatErrorMessage(
            err,
            "Unable to change table status.",
          ),
          variant: "error",
          durationMs: 4500,
        });
      } finally {
        if (mountedRef.current) {
          setUpdatingTableId(null);
        }
      }
    },
    [fetchSingleTablePreview, mode, showToast, user?.tenant_id],
  );

  const dismissReadyAlert = useCallback(
    (orderId: string, tableId?: string) => {
      setReadyAlerts((prev) => {
        const next = prev.filter((item) => item.order_id !== orderId);
        if (
          tableId &&
          !next.some((item) => item.table_id === tableId)
        ) {
          setTables((prevTables) => clearTableReadyAlert(prevTables, tableId));
        }
        return next;
      });
    },
    [],
  );

  const markOrderDelivered = useCallback(
    async (orderId: string, tableId: string) => {
      if (mode === "preview") {
        dismissReadyAlert(orderId, tableId);
        return;
      }

      setDeliveringOrderId(orderId);
      try {
        const result = await ordersApi.markDelivered(orderId);
        if (!mountedRef.current) return;

        dismissReadyAlert(orderId, tableId);
        if (result.table_status) {
          setTables((prev) =>
            applyLiveTableStatusEvent(prev, {
              event: "table_status_changed",
              tenant_id: user?.tenant_id ?? "",
              table_id: tableId,
              table_number:
                prev.find((t) => t.id === tableId)?.table_number ?? 0,
              status: result.table_status!,
              timestamp: result.updated_at,
            }),
          );
        }
        void fetchSingleTablePreview(tableId);
        showToast({
          title: "Order marked delivered",
          description: "Table ready alert cleared.",
          variant: "success",
          durationMs: 3000,
        });
      } catch (err: unknown) {
        if (!mountedRef.current) return;
        showToast({
          title: "Unable to mark order delivered",
          description: formatErrorMessage(
            err,
            "Please retry or refresh the floor plan.",
          ),
          variant: "error",
          durationMs: 4500,
        });
      } finally {
        if (mountedRef.current) {
          setDeliveringOrderId(null);
        }
      }
    },
    [dismissReadyAlert, fetchSingleTablePreview, mode, showToast, user?.tenant_id],
  );

  const cancelOrder = useCallback(
    async (
      orderId: string,
      tableId: string,
      reason: string,
    ): Promise<boolean> => {
      const trimmedReason = reason.trim();
      if (!trimmedReason) {
        showToast({
          title: "Reason required",
          description: "Please enter a cancellation reason.",
          variant: "warning",
          durationMs: 3500,
        });
        return false;
      }

      if (mode === "preview") {
        dismissReadyAlert(orderId, tableId);
        showToast({
          title: "Order cancelled (preview)",
          description: trimmedReason,
          variant: "info",
          durationMs: 3000,
        });
        return true;
      }

      setCancellingOrderId(orderId);
      try {
        await ordersApi.cancel(orderId, { reason: trimmedReason });
        if (!mountedRef.current) return false;
        dismissReadyAlert(orderId, tableId);
        void fetchSingleTablePreview(tableId);
        void refreshFloorPlan({ silent: true });
        showToast({
          title: "Order cancelled",
          description: "Stock restored and kitchen notified.",
          variant: "success",
          durationMs: 3500,
        });
        return true;
      } catch (err: unknown) {
        if (!mountedRef.current) return false;
        showToast({
          title: "Unable to cancel order",
          description: formatErrorMessage(
            err,
            "Please verify the order status and try again.",
          ),
          variant: "error",
          durationMs: 4500,
        });
        return false;
      } finally {
        if (mountedRef.current) {
          setCancellingOrderId(null);
        }
      }
    },
    [dismissReadyAlert, fetchSingleTablePreview, mode, refreshFloorPlan, showToast],
  );

  const enterPreviewMode = useCallback(() => {
    setMode("preview");
    setError(null);
    setIsLoading(false);
    setIsRefreshing(false);
    setTables([...PREVIEW_TABLES]);
    setSelectedTableId(PREVIEW_TABLES[4]?.id ?? PREVIEW_TABLES[0]?.id ?? null);
    setBillPreviewsByTableId({});
    setReadyAlerts([]);
    setLastSyncedAt(new Date().toISOString());
  }, []);

  const exitPreviewMode = useCallback(() => {
    setMode("live");
    setTables([]);
    setBillPreviewsByTableId({});
    setReadyAlerts([]);
    setError(null);
    setIsLoading(true);
  }, []);

  const selectedTable = useMemo(
    () => tables.find((table) => table.id === selectedTableId) ?? null,
    [tables, selectedTableId],
  );

  const selectedBillPreview = selectedTableId
    ? (billPreviewsByTableId[selectedTableId] ?? null)
    : null;

  return {
    mode,
    tables,
    selectedTableId,
    selectedTable,
    selectedBillPreview,
    isBillPreviewLoading,
    readyAlerts,
    isLoading,
    isRefreshing,
    updatingTableId,
    deliveringOrderId,
    cancellingOrderId,
    error,
    lastSyncedAt,
    setSelectedTableId,
    refreshFloorPlan,
    refreshSelectedBill,
    updateTableStatus,
    markOrderDelivered,
    cancelOrder,
    dismissReadyAlert,
    enterPreviewMode,
    exitPreviewMode,
  };
}
