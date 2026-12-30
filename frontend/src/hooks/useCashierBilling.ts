import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useToast } from "@/components/ui";
import { useAuth } from "@/context/AuthContext";
import { useRealtime } from "@/context/RealtimeContext";
import { ApiClientError } from "@/lib/apiClient";
import { billingApi } from "@/lib/apiEndpoints";
import {
  CASHIER_READ_ONLY_ROLE_MESSAGE,
  PREVIEW_ACTIVE_BILLS,
  PREVIEW_BILL_HISTORY,
  PREVIEW_BILL_PREVIEWS,
  buildPreviewClosedBill,
  canUserCloseBill,
  closedBillToHistoryItem,
  computeCashierSummary,
  extractUnreadyOrdersPayload,
  filterActiveBills,
  formatBlockingOrdersWarning,
  type CashierBillFilter,
  type CashierSummary,
  type UnreadyOrdersAlert,
} from "@/lib/cashierBilling";
import type {
  ActiveTableBillSummary,
  BillHistoryItem,
  ClosedBillResponse,
  PaymentMethod,
  TableBillPreviewResponse,
} from "@/types/api";

export type CashierPortalMode = "live" | "preview";

export interface UseCashierBillingResult {
  mode: CashierPortalMode;
  activeBills: ActiveTableBillSummary[];
  filteredBills: ActiveTableBillSummary[];
  summary: CashierSummary;
  filter: CashierBillFilter;
  selectedTableId: string | null;
  selectedPreview: TableBillPreviewResponse | null;
  history: BillHistoryItem[];
  paymentMethod: PaymentMethod;
  canCloseRole: boolean;
  isLoading: boolean;
  isRefreshing: boolean;
  isPreviewLoading: boolean;
  isClosingBill: boolean;
  isReceiptLoading: boolean;
  error: string | null;
  unreadyAlert: UnreadyOrdersAlert | null;
  printableBill: ClosedBillResponse | null;
  lastClosedBill: ClosedBillResponse | null;
  lastSyncedAt: string | null;
  setFilter: (filter: CashierBillFilter) => void;
  setSelectedTableId: (tableId: string | null) => void;
  setPaymentMethod: (method: PaymentMethod) => void;
  refreshAll: (options?: { silent?: boolean }) => Promise<void>;
  refreshSelectedPreview: (options?: { silent?: boolean }) => Promise<void>;
  closeSelectedBill: () => Promise<void>;
  openPreviewReceipt: () => void;
  openHistoryReceipt: (billId: string) => Promise<void>;
  closePrintableModal: () => void;
  dismissLastClosed: () => void;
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

/**
 * Live Cashier Billing controller (`FR-2`, `US-4`, `NFR-8`, `NFR-11`, Scenario 2):
 * manages open checks, itemized previews, unready-order blocking alerts (Alt Flow A),
 * atomic `POST /api/v1/bills/close`, closed receipt history, and WebSocket sync.
 */
export function useCashierBilling(): UseCashierBillingResult {
  const { user, isAuthenticated } = useAuth();
  const realtime = useRealtime();
  const { showToast } = useToast();

  const canCloseRole = canUserCloseBill(user?.role);

  const [mode, setMode] = useState<CashierPortalMode>("live");
  const [activeBills, setActiveBills] = useState<ActiveTableBillSummary[]>([]);
  const [filter, setFilter] = useState<CashierBillFilter>("all");
  const [selectedTableId, setSelectedTableIdState] = useState<string | null>(
    null,
  );
  const [selectedPreview, setSelectedPreview] =
    useState<TableBillPreviewResponse | null>(null);
  const [history, setHistory] = useState<BillHistoryItem[]>([]);
  const [paymentMethod, setPaymentMethod] = useState<PaymentMethod>("cash");

  const [isLoading, setIsLoading] = useState(true);
  const [isRefreshing, setIsRefreshing] = useState(false);
  const [isPreviewLoading, setIsPreviewLoading] = useState(false);
  const [isClosingBill, setIsClosingBill] = useState(false);
  const [isReceiptLoading, setIsReceiptLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [unreadyAlert, setUnreadyAlert] = useState<UnreadyOrdersAlert | null>(
    null,
  );
  const [printableBill, setPrintableBill] = useState<ClosedBillResponse | null>(
    null,
  );
  const [lastClosedBill, setLastClosedBill] =
    useState<ClosedBillResponse | null>(null);
  const [lastSyncedAt, setLastSyncedAt] = useState<string | null>(null);

  const mountedRef = useRef(true);
  const hasLoadedRef = useRef(false);
  const fetchSeqRef = useRef(0);
  const previewSeqRef = useRef(0);
  const modeRef = useRef<CashierPortalMode>(mode);
  modeRef.current = mode;
  const selectedTableIdRef = useRef<string | null>(selectedTableId);
  selectedTableIdRef.current = selectedTableId;
  const previewClosedMapRef = useRef<Map<string, ClosedBillResponse>>(
    new Map(),
  );

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const summary = useMemo(
    () => computeCashierSummary(activeBills),
    [activeBills],
  );
  const filteredBills = useMemo(
    () => filterActiveBills(activeBills, filter),
    [activeBills, filter],
  );

  const setSelectedTableId = useCallback((tableId: string | null) => {
    const changed = tableId !== selectedTableIdRef.current;
    setSelectedTableIdState(tableId);
    selectedTableIdRef.current = tableId;
    setUnreadyAlert(null);
    if (changed) {
      setSelectedPreview(null);
      if (tableId && modeRef.current === "live") {
        setIsPreviewLoading(true);
      }
    }
  }, []);

  const fetchPreviewForTable = useCallback(
    async (tableId: string, options: { silent?: boolean } = {}) => {
      if (modeRef.current === "preview") {
        const preview = PREVIEW_BILL_PREVIEWS[tableId] ?? null;
        setSelectedPreview(preview);
        setUnreadyAlert(
          preview && !preview.can_close
            ? {
                detail: formatBlockingOrdersWarning(preview.blocking_orders),
                blockingOrders: preview.blocking_orders,
              }
            : null,
        );
        setIsPreviewLoading(false);
        return;
      }

      if (!isAuthenticated) {
        return;
      }

      const seq = ++previewSeqRef.current;
      if (!options.silent) {
        setIsPreviewLoading(true);
      }

      try {
        const preview = await billingApi.getTablePreview(tableId);
        if (
          !mountedRef.current ||
          seq !== previewSeqRef.current ||
          selectedTableIdRef.current !== tableId ||
          modeRef.current !== "live"
        ) {
          return;
        }
        setSelectedPreview(preview);
        setUnreadyAlert(
          !preview.can_close
            ? {
                detail: formatBlockingOrdersWarning(preview.blocking_orders),
                blockingOrders: preview.blocking_orders,
              }
            : null,
        );
      } catch (err: unknown) {
        if (
          !mountedRef.current ||
          seq !== previewSeqRef.current ||
          selectedTableIdRef.current !== tableId
        ) {
          return;
        }
        if (err instanceof ApiClientError && err.status === 404) {
          setSelectedPreview(null);
          setUnreadyAlert(null);
        } else {
          showToast({
            title: "Could not load check preview",
            description: formatErrorMessage(
              err,
              "Unable to fetch itemized bill details.",
            ),
            variant: "error",
          });
        }
      } finally {
        if (mountedRef.current && seq === previewSeqRef.current) {
          setIsPreviewLoading(false);
        }
      }
    },
    [isAuthenticated, showToast],
  );

  const refreshAll = useCallback(
    async (options: { silent?: boolean } = {}) => {
      if (!isAuthenticated || modeRef.current !== "live") {
        setIsLoading(false);
        setIsRefreshing(false);
        return;
      }

      const seq = ++fetchSeqRef.current;
      if (!options.silent && !hasLoadedRef.current) {
        setIsLoading(true);
      }
      setIsRefreshing(true);

      try {
        const [activeRes, historyRes] = await Promise.all([
          billingApi.listActiveBills(),
          billingApi.listHistory({ limit: 20 }).catch(() => null),
        ]);

        if (
          !mountedRef.current ||
          seq !== fetchSeqRef.current ||
          modeRef.current !== "live"
        ) {
          return;
        }

        const nextBills = filterActiveBills(activeRes.tables, "all");
        hasLoadedRef.current = true;
        setActiveBills(nextBills);
        if (historyRes) {
          setHistory(historyRes.items);
        }
        setError(null);
        setLastSyncedAt(new Date().toISOString());

        const prevSelected = selectedTableIdRef.current;
        const nextSelected =
          prevSelected && nextBills.some((b) => b.table_id === prevSelected)
            ? prevSelected
            : (nextBills[0]?.table_id ?? null);

        setSelectedTableIdState(nextSelected);
        selectedTableIdRef.current = nextSelected;
        setIsLoading(false);
        setIsRefreshing(false);

        if (nextSelected) {
          await fetchPreviewForTable(nextSelected, { silent: options.silent });
        } else {
          setSelectedPreview(null);
          setUnreadyAlert(null);
        }
      } catch (err: unknown) {
        if (
          !mountedRef.current ||
          seq !== fetchSeqRef.current ||
          modeRef.current !== "live"
        ) {
          return;
        }
        setError(formatErrorMessage(err, "Unable to load open table bills."));
        setIsLoading(false);
        setIsRefreshing(false);
      }
    },
    [fetchPreviewForTable, isAuthenticated],
  );

  const refreshSelectedPreview = useCallback(
    async (options: { silent?: boolean } = {}) => {
      const tableId = selectedTableIdRef.current;
      if (!tableId) return;
      await fetchPreviewForTable(tableId, options);
    },
    [fetchPreviewForTable],
  );

  // Initial load in live mode.
  useEffect(() => {
    if (mode === "live") {
      void refreshAll();
    }
  }, [mode, refreshAll]);

  // Fetch preview whenever selected table changes.
  useEffect(() => {
    if (!selectedTableId) {
      setSelectedPreview(null);
      setUnreadyAlert(null);
      return;
    }
    void fetchPreviewForTable(selectedTableId);
  }, [selectedTableId, fetchPreviewForTable]);

  // Reconnect resync.
  const prevReconnectCountRef = useRef(realtime.reconnectCount);
  useEffect(() => {
    if (
      mode === "live" &&
      realtime.reconnectCount > prevReconnectCountRef.current
    ) {
      void refreshAll({ silent: true });
    }
    prevReconnectCountRef.current = realtime.reconnectCount;
  }, [mode, realtime.reconnectCount, refreshAll]);

  // Live WebSocket updates across Waiter, KDS, QR, and multi-tab Cashier.
  useEffect(() => {
    if (mode !== "live") {
      return;
    }

    const triggerSilentRefresh = () => {
      void refreshAll({ silent: true });
    };

    const unsubNew = realtime.subscribe("new_order", triggerSilentRefresh);
    const unsubReady = realtime.subscribe("order_ready", triggerSilentRefresh);
    const unsubCancel = realtime.subscribe(
      "order_cancelled",
      triggerSilentRefresh,
    );
    const unsubTable = realtime.subscribe(
      "table_status_changed",
      triggerSilentRefresh,
    );

    return () => {
      unsubNew();
      unsubReady();
      unsubCancel();
      unsubTable();
    };
  }, [mode, realtime, refreshAll]);

  const closeSelectedBill = useCallback(async () => {
    const preview = selectedPreview;
    if (
      !preview ||
      isClosingBill ||
      isPreviewLoading ||
      preview.table_id !== selectedTableIdRef.current
    ) {
      return;
    }

    if (!canCloseRole) {
      showToast({
        title: "Read-only access",
        description: CASHIER_READ_ONLY_ROLE_MESSAGE,
        variant: "warning",
      });
      return;
    }

    if (!preview.can_close || preview.blocking_orders.length > 0) {
      const alert: UnreadyOrdersAlert = {
        detail: formatBlockingOrdersWarning(preview.blocking_orders),
        blockingOrders: preview.blocking_orders,
      };
      setUnreadyAlert(alert);
      showToast({
        title: "Cannot close bill yet",
        description: alert.detail,
        variant: "warning",
      });
      return;
    }

    if (modeRef.current === "preview") {
      const closed = buildPreviewClosedBill(
        preview,
        paymentMethod,
        user?.id ?? "preview-cashier",
      );
      previewClosedMapRef.current.set(closed.bill_id, closed);
      setActiveBills((prev) => {
        const next = prev.filter((item) => item.table_id !== preview.table_id);
        const nextId = next[0]?.table_id ?? null;
        setSelectedTableIdState(nextId);
        selectedTableIdRef.current = nextId;
        return next;
      });
      setHistory((prev) => [closedBillToHistoryItem(closed), ...prev]);
      setLastClosedBill(closed);
      setPrintableBill(closed);
      setUnreadyAlert(null);
      setLastSyncedAt(new Date().toISOString());
      showToast({
        title: `${closed.table_name} bill closed`,
        description: `Payment: ${closed.payment_method.toUpperCase()} — Table reset to Empty.`,
        variant: "success",
      });
      return;
    }

    setIsClosingBill(true);
    try {
      const closed = await billingApi.closeBill({
        table_id: preview.table_id,
        payment_method: paymentMethod,
      });
      if (!mountedRef.current) return;

      setActiveBills((prev) => {
        const next = prev.filter((item) => item.table_id !== closed.table_id);
        const nextId = next[0]?.table_id ?? null;
        setSelectedTableIdState(nextId);
        selectedTableIdRef.current = nextId;
        return next;
      });
      setHistory((prev) => [
        closedBillToHistoryItem(closed),
        ...prev.filter((item) => item.bill_id !== closed.bill_id),
      ]);
      setLastClosedBill(closed);
      setPrintableBill(closed);
      setUnreadyAlert(null);
      setLastSyncedAt(new Date().toISOString());
      showToast({
        title: `${closed.table_name} bill closed`,
        description: `${closed.grand_total} ${closed.currency} (${closed.payment_method.toUpperCase()}) — Table reset to Empty.`,
        variant: "success",
      });
      void refreshAll({ silent: true });
    } catch (err: unknown) {
      if (!mountedRef.current) return;
      if (err instanceof ApiClientError && err.status === 409) {
        const parsed = extractUnreadyOrdersPayload(err.payload);
        if (parsed && parsed.blockingOrders.length > 0) {
          setUnreadyAlert(parsed);
          setSelectedPreview((prev) =>
            prev
              ? {
                  ...prev,
                  can_close: false,
                  blocking_orders: parsed.blockingOrders,
                }
              : prev,
          );
          showToast({
            title: "Bill blocked by unready orders",
            description: parsed.detail,
            variant: "warning",
          });
        } else {
          showToast({
            title: "Unable to close bill",
            description: err.detail || "No open unpaid orders on this table.",
            variant: "warning",
          });
          void refreshAll({ silent: true });
        }
        return;
      }

      if (err instanceof ApiClientError && err.status === 403) {
        showToast({
          title: "Permission denied",
          description: CASHIER_READ_ONLY_ROLE_MESSAGE,
          variant: "error",
        });
        return;
      }

      showToast({
        title: "Failed to close bill",
        description: formatErrorMessage(
          err,
          "Could not complete checkout. Please retry.",
        ),
        variant: "error",
      });
    } finally {
      if (mountedRef.current) {
        setIsClosingBill(false);
      }
    }
  }, [
    canCloseRole,
    isClosingBill,
    paymentMethod,
    refreshAll,
    selectedPreview,
    showToast,
    user?.id,
  ]);

  const openPreviewReceipt = useCallback(() => {
    if (!selectedPreview) return;
    const draft = buildPreviewClosedBill(
      selectedPreview,
      paymentMethod,
      user?.id ?? "preview",
    );
    setPrintableBill({ ...draft, bill_id: "PRE-CHECK-PREVIEW" });
  }, [paymentMethod, selectedPreview, user?.id]);

  const openHistoryReceipt = useCallback(
    async (billId: string) => {
      if (modeRef.current === "preview") {
        const local = previewClosedMapRef.current.get(billId);
        if (local) {
          setPrintableBill(local);
        } else {
          const hist = history.find((item) => item.bill_id === billId);
          if (hist) {
            setPrintableBill({
              bill_id: hist.bill_id,
              tenant_id: "00000000-0000-4000-8000-000000000001",
              table_id: `preview-table-${hist.table_number}`,
              table_number: hist.table_number,
              table_name: hist.table_name,
              cashier_user_id: hist.cashier_user_id,
              payment_method: hist.payment_method,
              items: [
                {
                  menu_item_id: "preview-item",
                  name: "Sample Closed Check Item",
                  quantity: 1,
                  unit_price: hist.subtotal,
                  line_total: hist.subtotal,
                },
              ],
              subtotal: hist.subtotal,
              tax_rate: "0.1000",
              tax_amount: hist.tax_amount,
              grand_total: hist.grand_total,
              currency: hist.currency,
              closed_order_ids: [],
              closed_at: hist.closed_at,
            });
          }
        }
        return;
      }

      setIsReceiptLoading(true);
      try {
        const bill = await billingApi.getClosedBill(billId);
        if (!mountedRef.current) return;
        setPrintableBill(bill);
      } catch (err: unknown) {
        if (!mountedRef.current) return;
        showToast({
          title: "Could not load receipt",
          description: formatErrorMessage(
            err,
            "Unable to fetch closed bill receipt.",
          ),
          variant: "error",
        });
      } finally {
        if (mountedRef.current) {
          setIsReceiptLoading(false);
        }
      }
    },
    [history, showToast],
  );

  const closePrintableModal = useCallback(() => {
    setPrintableBill(null);
  }, []);

  const dismissLastClosed = useCallback(() => {
    setLastClosedBill(null);
  }, []);

  const enterPreviewMode = useCallback(() => {
    modeRef.current = "preview";
    setMode("preview");
    setError(null);
    setIsLoading(false);
    setIsRefreshing(false);
    const bills = [...PREVIEW_ACTIVE_BILLS];
    setActiveBills(bills);
    setHistory([...PREVIEW_BILL_HISTORY]);
    const firstId = bills[0]?.table_id ?? null;
    setSelectedTableIdState(firstId);
    selectedTableIdRef.current = firstId;
    setSelectedPreview(firstId ? (PREVIEW_BILL_PREVIEWS[firstId] ?? null) : null);
    setUnreadyAlert(null);
    setLastSyncedAt(new Date().toISOString());
  }, []);

  const exitPreviewMode = useCallback(() => {
    modeRef.current = "live";
    hasLoadedRef.current = false;
    setError(null);
    setIsLoading(true);
    setActiveBills([]);
    setSelectedTableIdState(null);
    selectedTableIdRef.current = null;
    setSelectedPreview(null);
    setUnreadyAlert(null);
    setMode("live");
  }, []);

  return {
    mode,
    activeBills,
    filteredBills,
    summary,
    filter,
    selectedTableId,
    selectedPreview,
    history,
    paymentMethod,
    canCloseRole,
    isLoading,
    isRefreshing,
    isPreviewLoading,
    isClosingBill,
    isReceiptLoading,
    error,
    unreadyAlert,
    printableBill,
    lastClosedBill,
    lastSyncedAt,
    setFilter,
    setSelectedTableId,
    setPaymentMethod,
    refreshAll,
    refreshSelectedPreview,
    closeSelectedBill,
    openPreviewReceipt,
    openHistoryReceipt,
    closePrintableModal,
    dismissLastClosed,
    enterPreviewMode,
    exitPreviewMode,
  };
}
