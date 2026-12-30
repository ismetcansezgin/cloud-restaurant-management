import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useParams } from "react-router-dom";
import {
  CashierActiveBillsList,
  CashierCheckPanel,
  CashierHistoryTable,
  PrintableCheckModal,
} from "@/components/cashier";
import { KdsAudioControls, KdsTicketCard } from "@/components/kds";
import {
  ManagerMenuStockTab,
  ManagerRevenueAuditTab,
  ManagerTablesQrTab,
  PrintableQrModal,
} from "@/components/manager";
import { QrMobileMenuLayout } from "@/components/qr";
import {
  Badge,
  EmptyState,
  ErrorState,
  LoadingState,
  useToast,
} from "@/components/ui";
import {
  TableDetailPanel,
  TablePlanGrid,
  WaiterOrderDrawer,
} from "@/components/waiter";
import { useAuth } from "@/context/AuthContext";
import { useRealtime } from "@/context/RealtimeContext";
import { useCashierBilling } from "@/hooks/useCashierBilling";
import { useKdsQueue } from "@/hooks/useKdsQueue";
import { useManagerDashboard } from "@/hooks/useManagerDashboard";
import { useQrOrdering } from "@/hooks/useQrOrdering";
import { useWaiterFloorPlan } from "@/hooks/useWaiterFloorPlan";
import { useWaiterOrderDrawer } from "@/hooks/useWaiterOrderDrawer";
import { formatCashierMoney } from "@/lib/cashierBilling";
import { ENV } from "@/lib/env";
import {
  createKdsAudioAlert,
  type KdsAudioAlertController,
  type KdsAudioState,
} from "@/lib/kdsAudioAlert";
import {
  computeKdsSummary,
  filterKdsOrders,
  type KdsSourceFilter,
} from "@/lib/kdsTicket";
import type { ManagerTabId } from "@/lib/managerDashboard";
import { QR_ORDER_CONFIRMED_MESSAGE } from "@/lib/qrCart";
import { PREVIEW_TABLES } from "@/lib/tablePlan";
import { formatTableReadyBannerText } from "@/lib/waiterOrder";
import type { NewOrderEvent } from "@/types/api";

interface PortalShellCardProps {
  title: string;
  route: string;
  roles: string;
  requirements: string;
  description: string;
  showSession?: boolean;
  children?: React.ReactNode;
}

function PortalShellCard({
  title,
  route,
  roles,
  requirements,
  description,
  showSession = true,
  children,
}: PortalShellCardProps) {
  const { user } = useAuth();
  const currentUser = showSession ? user : null;

  return (
    <section className="rounded-xl border border-line-subtle bg-surface-elevated p-6 shadow-sm">
      <div className="flex flex-wrap items-start justify-between gap-4 border-b border-line-subtle pb-4">
        <div>
          <p className="text-xs font-semibold uppercase tracking-wider text-brand-primary">
            {route}
          </p>
          <h1 className="mt-1 text-2xl font-bold tracking-tight">{title}</h1>
          <p className="mt-1 text-sm text-ink-secondary">{description}</p>
        </div>
        <div className="flex flex-wrap items-center gap-2 sm:justify-end">
          <Badge variant="neutral" size="sm">
            Roles: {roles}
          </Badge>
          <Badge variant="brand" size="sm">
            {requirements}
          </Badge>
        </div>
      </div>

      {currentUser && (
        <div className="mt-4 rounded-lg border border-line-subtle bg-surface-muted px-4 py-2.5 text-xs text-ink-secondary">
          Signed in as{" "}
          <strong className="text-ink-primary">{currentUser.full_name}</strong>{" "}
          ({currentUser.role}) — {currentUser.tenant_name}
        </div>
      )}

      <div className="mt-5">{children}</div>
    </section>
  );
}

export function WaiterView() {
  const realtime = useRealtime();
  const {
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
  } = useWaiterFloorPlan();

  const orderDrawer = useWaiterOrderDrawer({
    mode,
    onOrderSubmitted: (order) => {
      setSelectedTableId(order.table_id);
      if (mode === "preview") {
        const matched = tables.find((t) => t.id === order.table_id);
        if (matched && matched.status !== "awaiting_order") {
          void updateTableStatus(matched, "awaiting_order");
        }
      } else {
        void refreshFloorPlan({ silent: true });
        void refreshSelectedBill();
      }
    },
  });

  const syncedTimeLabel = lastSyncedAt
    ? new Date(lastSyncedAt).toLocaleTimeString([], {
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
      })
    : null;

  return (
    <PortalShellCard
      title="Waiter Tablet Floor Plan"
      route="/waiter"
      roles="waiter, manager"
      requirements="US-1, FR-1, FR-5, FR-6, NFR-7, NFR-8"
      description="Live color-coded table grid (Green Empty, Blue Occupied, Yellow Awaiting Order) with idempotent order entry and live stock/ready sync."
    >
      <div className="space-y-4">
        <div
          data-testid="waiter-sync-toolbar"
          className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-line-subtle bg-surface-muted/70 px-4 py-3 text-xs"
        >
          <div className="flex flex-wrap items-center gap-2 text-ink-secondary">
            <Badge
              variant={mode === "live" ? "info" : "warning"}
              size="sm"
              dot
            >
              {mode === "live" ? "Live API + WS" : "Offline Preview"}
            </Badge>
            <Badge
              variant={realtime.isConnected ? "success" : "neutral"}
              size="sm"
            >
              WS: {realtime.status}
            </Badge>
            {syncedTimeLabel && (
              <span>Synced: {syncedTimeLabel}</span>
            )}
            <span className="sr-only" data-preview-seed-count={PREVIEW_TABLES.length}>
              {PREVIEW_TABLES.length}
            </span>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {selectedTable && (
              <button
                type="button"
                onClick={() => orderDrawer.openDrawer(selectedTable)}
                className="rounded-md bg-brand-primary px-3 py-1.5 text-xs font-semibold text-brand-contrast hover:opacity-95"
              >
                New Order · T{selectedTable.table_number}
              </button>
            )}
            {mode === "live" ? (
              <>
                <button
                  type="button"
                  onClick={() => void refreshFloorPlan()}
                  disabled={isRefreshing || isLoading}
                  className="rounded-md border border-line-subtle bg-surface-elevated px-2.5 py-1.5 text-xs font-semibold text-ink-primary hover:bg-surface-muted disabled:opacity-60"
                >
                  {isRefreshing ? "Syncing..." : "Refresh Floor Plan"}
                </button>
                {error && (
                  <button
                    type="button"
                    onClick={enterPreviewMode}
                    className="rounded-md border border-line-subtle bg-surface-elevated px-2.5 py-1.5 text-xs font-semibold text-ink-primary hover:bg-surface-muted"
                  >
                    Load Offline Preview
                  </button>
                )}
              </>
            ) : (
              <button
                type="button"
                onClick={exitPreviewMode}
                className="rounded-md bg-brand-primary px-3 py-1.5 text-xs font-semibold text-brand-contrast hover:opacity-95"
              >
                Back to Live API
              </button>
            )}
          </div>
        </div>

        {orderDrawer.lastConfirmation && (
          <div
            role="status"
            data-testid="waiter-order-confirmation"
            className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-blue-300 bg-blue-50 px-4 py-2.5 text-xs text-blue-950 dark:border-blue-700 dark:bg-blue-950/60 dark:text-blue-100"
          >
            <div className="flex flex-wrap items-center gap-2">
              <Badge variant="info" size="sm" dot>
                Sent
              </Badge>
              <span className="font-semibold">
                {orderDrawer.lastConfirmation.message}
              </span>
              <span className="opacity-85">
                · Table {orderDrawer.lastConfirmation.tableNumber} (
                {orderDrawer.lastConfirmation.tableName})
              </span>
            </div>
            <button
              type="button"
              onClick={orderDrawer.dismissConfirmation}
              className="rounded-md px-2 py-1 text-xs font-semibold opacity-80 hover:opacity-100"
            >
              Dismiss
            </button>
          </div>
        )}

        {readyAlerts.length > 0 && (
          <div className="space-y-2" aria-live="polite">
            {readyAlerts.map((alert) => (
              <div
                key={alert.order_id}
                role="status"
                data-testid="waiter-ready-banner"
                className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-emerald-300 bg-emerald-50 px-4 py-2.5 text-xs text-emerald-950 dark:border-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-100"
              >
                <div className="flex flex-wrap items-center gap-2">
                  <Badge variant="success" size="sm" dot>
                    Ready
                  </Badge>
                  <span className="font-semibold">
                    {formatTableReadyBannerText(alert.table_number)}
                  </span>
                  <span className="opacity-80">({alert.table_name})</span>
                </div>
                <div className="flex flex-wrap items-center gap-1.5">
                  <button
                    type="button"
                    onClick={() => setSelectedTableId(alert.table_id)}
                    className="rounded-md border border-emerald-400/60 bg-white/80 px-2.5 py-1 text-xs font-semibold text-emerald-900 hover:bg-white dark:bg-slate-900/70 dark:text-emerald-100"
                  >
                    Inspect Table
                  </button>
                  <button
                    type="button"
                    disabled={deliveringOrderId === alert.order_id}
                    onClick={() =>
                      void markOrderDelivered(alert.order_id, alert.table_id)
                    }
                    className="rounded-md bg-emerald-600 px-2.5 py-1 text-xs font-semibold text-white hover:bg-emerald-700 disabled:opacity-60"
                  >
                    {deliveringOrderId === alert.order_id
                      ? "Delivering..."
                      : "Mark Delivered"}
                  </button>
                  <button
                    type="button"
                    onClick={() =>
                      dismissReadyAlert(alert.order_id, alert.table_id)
                    }
                    className="rounded-md px-2 py-1 text-xs font-semibold opacity-80 hover:opacity-100"
                  >
                    Dismiss
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}

        <div className="space-y-5">
          <TablePlanGrid
            tables={tables}
            selectedTableId={selectedTableId}
            updatingTableId={updatingTableId}
            isLoading={mode === "live" && isLoading}
            error={mode === "live" ? error : null}
            onRetry={() => void refreshFloorPlan()}
            onSelectTable={(table) => setSelectedTableId(table.id)}
            onQuickStatusChange={(table, nextStatus) => {
              void updateTableStatus(table, nextStatus);
            }}
            onTakeOrder={(table) => {
              setSelectedTableId(table.id);
              orderDrawer.openDrawer(table);
            }}
          />

          <TableDetailPanel
            table={selectedTable}
            billPreview={selectedBillPreview}
            isBillLoading={isBillPreviewLoading}
            isUpdatingStatus={updatingTableId === selectedTable?.id}
            deliveringOrderId={deliveringOrderId}
            cancellingOrderId={cancellingOrderId}
            isPreviewMode={mode === "preview"}
            onChangeStatus={(table, nextStatus) => {
              void updateTableStatus(table, nextStatus);
            }}
            onRefreshBill={() => void refreshSelectedBill()}
            onMarkDelivered={(orderId, tableId) => {
              void markOrderDelivered(orderId, tableId);
            }}
            onCancelOrder={(orderId, tableId, reason) =>
              cancelOrder(orderId, tableId, reason)
            }
            onOpenOrderDrawer={(table) => orderDrawer.openDrawer(table)}
          />
        </div>

        <WaiterOrderDrawer
          table={orderDrawer.drawerTable}
          isOpen={orderDrawer.isOpen}
          menuItems={orderDrawer.menuItems}
          isMenuLoading={orderDrawer.isMenuLoading}
          menuError={orderDrawer.menuError}
          cartSession={orderDrawer.cartSession}
          cartSummary={orderDrawer.cartSummary}
          soldOutConflicts={orderDrawer.soldOutConflicts}
          cartFeedback={orderDrawer.cartFeedback}
          isSubmitting={orderDrawer.isSubmitting}
          submitError={orderDrawer.submitError}
          isPreviewMode={mode === "preview"}
          onClose={orderDrawer.closeDrawer}
          onRefreshMenu={() => void orderDrawer.refreshMenu()}
          onAddMenuItem={orderDrawer.addMenuItem}
          onUpdateQuantity={orderDrawer.updateItemQuantity}
          onUpdateNotes={orderDrawer.updateItemNotes}
          onRemoveItem={orderDrawer.removeItem}
          onClearCart={orderDrawer.clearCart}
          onSubmitOrder={() => void orderDrawer.submitOrder()}
        />
      </div>
    </PortalShellCard>
  );
}

export function KdsView() {
  const { user } = useAuth();
  const realtime = useRealtime();
  const { showToast } = useToast();

  const audioRef = useRef<KdsAudioAlertController | null>(null);
  if (!audioRef.current) {
    audioRef.current = createKdsAudioAlert();
  }

  const [nowMs, setNowMs] = useState(() => Date.now());
  const [sourceFilter, setSourceFilter] = useState<KdsSourceFilter>("all");
  const [muted, setMuted] = useState(
    () => audioRef.current?.isMuted() ?? false,
  );
  const [audioState, setAudioState] = useState<KdsAudioState>(
    () => audioRef.current?.getAudioState() ?? "unsupported",
  );
  const [pulsingOrderIds, setPulsingOrderIds] = useState<string[]>([]);
  const simCounterRef = useRef(0);
  const pulseTimersRef = useRef<number[]>([]);

  useEffect(() => {
    const intervalId = window.setInterval(() => {
      setNowMs(Date.now());
    }, 1_000);

    return () => {
      window.clearInterval(intervalId);
      for (const timerId of pulseTimersRef.current) {
        window.clearTimeout(timerId);
      }
      pulseTimersRef.current = [];
      void audioRef.current?.dispose();
    };
  }, []);

  const triggerNewOrderAlert = useCallback(async (event: NewOrderEvent) => {
    const orderId = event.order_id;
    setNowMs(Date.now());
    setPulsingOrderIds((prev) =>
      prev.includes(orderId) ? prev : [...prev, orderId],
    );
    const timerId = window.setTimeout(() => {
      setPulsingOrderIds((prev) => prev.filter((id) => id !== orderId));
    }, 6_000);
    pulseTimersRef.current.push(timerId);

    const controller = audioRef.current;
    if (controller) {
      await controller.playChime("new_order");
      setAudioState(controller.getAudioState());
    }
  }, []);

  const handleOrderRemoved = useCallback((orderId: string) => {
    setPulsingOrderIds((prev) => prev.filter((id) => id !== orderId));
  }, []);

  const {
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
  } = useKdsQueue({
    onNewOrder: (event) => {
      void triggerNewOrderAlert(event);
    },
    onOrderRemoved: handleOrderRemoved,
  });

  const filteredOrders = useMemo(
    () => filterKdsOrders(orders, { sourceFilter }),
    [orders, sourceFilter],
  );
  const summary = useMemo(
    () => computeKdsSummary(orders, nowMs),
    [orders, nowMs],
  );

  const syncedTimeLabel = lastSyncedAt
    ? new Date(lastSyncedAt).toLocaleTimeString([], {
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
      })
    : null;

  const handleToggleMute = () => {
    const controller = audioRef.current;
    if (!controller) return;
    const nextMuted = controller.toggleMute();
    setMuted(nextMuted);
    setAudioState(controller.getAudioState());
  };

  const handleUnlockAudio = async () => {
    const controller = audioRef.current;
    if (!controller) return;
    const nextState = await controller.unlock();
    setAudioState(nextState);
    if (nextState === "unlocked") {
      await controller.playChime("new_order");
      showToast({
        title: "Kitchen sound alerts enabled",
        description: "New tickets will chime via Web Audio API.",
        variant: "success",
      });
    }
  };

  const handleTestChime = async () => {
    const controller = audioRef.current;
    if (!controller) return;
    const result = await controller.playChime("new_order");
    setAudioState(controller.getAudioState());
    if (result.played) {
      showToast({
        title: "Test chime played",
        variant: "info",
      });
    } else if (result.reason === "muted") {
      showToast({
        title: "Alerts are currently muted",
        description: "Click Unmute Alerts to hear kitchen chimes.",
        variant: "warning",
      });
    }
  };

  const handleSimulateNewOrder = () => {
    simCounterRef.current += 1;
    const seq = simCounterRef.current;
    const timestamp = new Date().toISOString();
    const orderId = `00000000-0000-4000-8000-99000000${String(seq).padStart(4, "0")}`;
    const event: NewOrderEvent = {
      event: "new_order",
      tenant_id: user?.tenant_id ?? "00000000-0000-4000-8000-000000000001",
      order_id: orderId,
      table_id: `00000000-0000-4000-8000-00000000010${(seq % 9) + 1}`,
      table_number: (seq % 12) + 1,
      table_name: `Table ${(seq % 12) + 1}`,
      source: seq % 2 === 0 ? "waiter" : "qr",
      status: "pending",
      items: [
        {
          menu_item_id: "00000000-0000-4000-8000-000000000201",
          name: "Adana Kebap",
          quantity: 1 + (seq % 3),
          notes: seq % 2 === 1 ? "Extra spicy" : null,
        },
      ],
      created_at: timestamp,
    };

    simulatePreviewOrder(event);
  };

  const handleResetQueue = () => {
    resetPreviewQueue();
    setPulsingOrderIds([]);
    setNowMs(Date.now());
  };

  const sourceFilterOptions: {
    id: KdsSourceFilter;
    label: string;
    count: number;
  }[] = [
    { id: "all", label: "All", count: summary.total },
    { id: "waiter", label: "Waiter", count: summary.waiterCount },
    { id: "qr", label: "QR", count: summary.qrCount },
  ];

  return (
    <PortalShellCard
      title="Kitchen Display System (KDS)"
      route="/kds"
      roles="chef, manager"
      requirements="US-2, FR-3, NFR-1"
      description="Live FIFO kitchen ticket queue with elapsed timers, source badges, and Web Audio chime alerts."
    >
      <div className="space-y-4">
        <KdsAudioControls
          muted={muted}
          audioState={audioState}
          onToggleMute={handleToggleMute}
          onUnlockAudio={() => void handleUnlockAudio()}
          onTestChime={() => void handleTestChime()}
        />

        <div
          data-testid="kds-sync-toolbar"
          className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-line-subtle bg-surface-muted/50 px-4 py-3 text-xs"
        >
          <div className="flex flex-wrap items-center gap-2 text-ink-secondary">
            <Badge
              variant={mode === "live" ? "info" : "warning"}
              size="sm"
              dot
            >
              {mode === "live" ? "Live API + WS" : "Offline Preview"}
            </Badge>
            <Badge
              variant={realtime.isConnected ? "success" : "neutral"}
              size="sm"
            >
              WS: {realtime.status}
            </Badge>
            {syncedTimeLabel && <span>Synced: {syncedTimeLabel}</span>}
            {lastDeliveryLatencyMs !== null && (
              <Badge
                variant={lastDeliveryLatencyMs < 1_000 ? "success" : "warning"}
                size="sm"
              >
                Last Alert: {lastDeliveryLatencyMs}ms
              </Badge>
            )}
            {completedCount > 0 && (
              <Badge variant="success" size="sm">
                Completed: {completedCount}
              </Badge>
            )}
            <Badge variant="brand" size="sm">
              Active: {summary.total}
            </Badge>
            <Badge variant="neutral" size="sm">
              Pending: {summary.pending}
            </Badge>
            <Badge variant="warning" size="sm">
              Preparing: {summary.preparing}
            </Badge>
            <Badge variant="danger" size="sm">
              Urgent (&ge;20m): {summary.urgentCount}
            </Badge>
            <span className="hidden text-[11px] text-ink-secondary md:inline">
              WS: <code className="font-mono text-ink-primary">{ENV.wsUrl}</code>
            </span>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <div
              role="group"
              aria-label="Filter tickets by order source"
              className="flex flex-wrap items-center gap-1 rounded-lg border border-line-subtle bg-surface-elevated p-0.5"
            >
              {sourceFilterOptions.map((opt) => {
                const isActive = sourceFilter === opt.id;
                return (
                  <button
                    key={opt.id}
                    type="button"
                    aria-pressed={isActive}
                    onClick={() => setSourceFilter(opt.id)}
                    className={`rounded-md px-2.5 py-1 text-xs font-semibold transition-colors ${
                      isActive
                        ? "bg-brand-primary text-brand-contrast"
                        : "text-ink-secondary hover:bg-surface-muted hover:text-ink-primary"
                    }`}
                  >
                    {opt.label} ({opt.count})
                  </button>
                );
              })}
            </div>

            {mode === "live" ? (
              <>
                <button
                  type="button"
                  onClick={() => void refreshQueue()}
                  disabled={isRefreshing || isLoading}
                  className="rounded-lg border border-line-subtle bg-surface-elevated px-3 py-1.5 text-xs font-semibold text-ink-primary hover:bg-surface-muted disabled:opacity-60"
                >
                  {isRefreshing ? "Syncing..." : "Refresh Queue"}
                </button>
                {error && (
                  <button
                    type="button"
                    onClick={enterPreviewMode}
                    className="rounded-lg border border-line-subtle bg-surface-elevated px-3 py-1.5 text-xs font-semibold text-ink-primary hover:bg-surface-muted"
                  >
                    Load Offline Preview
                  </button>
                )}
              </>
            ) : (
              <>
                <button
                  type="button"
                  onClick={handleSimulateNewOrder}
                  className="rounded-lg bg-brand-primary px-3 py-1.5 text-xs font-bold text-brand-contrast hover:opacity-95"
                >
                  Simulate New Order
                </button>
                <button
                  type="button"
                  onClick={handleResetQueue}
                  className="rounded-lg border border-line-subtle bg-surface-elevated px-3 py-1.5 text-xs font-semibold text-ink-primary hover:bg-surface-muted"
                >
                  Reset Queue
                </button>
                <button
                  type="button"
                  onClick={exitPreviewMode}
                  className="rounded-lg border border-line-subtle bg-surface-elevated px-3 py-1.5 text-xs font-semibold text-ink-primary hover:bg-surface-muted"
                >
                  Back to Live API
                </button>
              </>
            )}
          </div>
        </div>

        {isLoading && orders.length === 0 ? (
          <LoadingState label="Loading kitchen queue from /api/v1/orders/kds..." />
        ) : error && orders.length === 0 ? (
          <div className="space-y-3">
            <ErrorState
              title="Could not load kitchen queue"
              message={error}
              onRetry={() => void refreshQueue()}
            />
            <div className="flex justify-center">
              <button
                type="button"
                onClick={enterPreviewMode}
                className="rounded-lg border border-line-subtle bg-surface-elevated px-3 py-1.5 text-xs font-semibold text-ink-primary hover:bg-surface-muted"
              >
                Load Offline Preview
              </button>
            </div>
          </div>
        ) : filteredOrders.length === 0 ? (
          sourceFilter !== "all" && orders.length > 0 ? (
            <EmptyState
              title={`No ${sourceFilter === "qr" ? "QR" : "Waiter"} tickets in queue`}
              description="There are active tickets from another source waiting in the kitchen queue."
              action={
                <button
                  type="button"
                  onClick={() => setSourceFilter("all")}
                  className="rounded-lg border border-line-subtle bg-surface-elevated px-3 py-1.5 text-xs font-semibold text-ink-primary hover:bg-surface-muted"
                >
                  Show All Sources
                </button>
              }
            />
          ) : (
            <EmptyState
              title="All caught up — no active kitchen tickets"
              description="New Waiter or Customer QR orders appear here automatically in FIFO order."
              action={
                mode === "live" ? (
                  <button
                    type="button"
                    onClick={() => void refreshQueue()}
                    disabled={isRefreshing}
                    className="rounded-lg border border-line-subtle bg-surface-elevated px-3 py-1.5 text-xs font-semibold text-ink-primary hover:bg-surface-muted disabled:opacity-60"
                  >
                    Refresh Queue
                  </button>
                ) : (
                  <button
                    type="button"
                    onClick={handleResetQueue}
                    className="rounded-lg border border-line-subtle bg-surface-elevated px-3 py-1.5 text-xs font-semibold text-ink-primary hover:bg-surface-muted"
                  >
                    Load Preview Tickets
                  </button>
                )
              }
            />
          )
        ) : (
          <div
            data-testid="kds-ticket-grid"
            className="grid gap-4 md:grid-cols-2 xl:grid-cols-3"
          >
            {filteredOrders.map((order) => {
              const fifoIndex = orders.findIndex(
                (item) => item.order_id === order.order_id,
              );
              return (
                <KdsTicketCard
                  key={order.order_id}
                  order={order}
                  queuePosition={fifoIndex >= 0 ? fifoIndex + 1 : 1}
                  nowMs={nowMs}
                  isNewPulse={pulsingOrderIds.includes(order.order_id)}
                  isUpdating={updatingOrderIds.has(order.order_id)}
                  onStartPreparing={(o) => void startPreparing(o)}
                  onMarkReady={(o) => void markReady(o)}
                />
              );
            })}
          </div>
        )}
      </div>
    </PortalShellCard>
  );
}

export function QrOrderView() {
  const { token } = useParams<{ token: string }>();
  const {
    mode,
    menu,
    cart,
    trackedOrders,
    isLoadingMenu,
    isRefreshingMenu,
    friendlyError,
    isSubmittingOrder,
    submitError,
    confirmationMessage,
    isPollingStatus,
    isRefreshingStatus,
    refreshMenu,
    refreshOrderStatuses,
    addItem,
    updateQuantity,
    updateNotes,
    removeItem,
    clearCart,
    confirmOrder,
    dismissConfirmation,
  } = useQrOrdering({ token });

  const resolvedConfirmation = confirmationMessage
    ? confirmationMessage || QR_ORDER_CONFIRMED_MESSAGE
    : null;

  return (
    <QrMobileMenuLayout
      menu={menu}
      cart={cart}
      isLoading={isLoadingMenu}
      friendlyError={friendlyError}
      onRetry={() => void refreshMenu()}
      onRefreshMenu={mode === "live" ? () => void refreshMenu() : undefined}
      isRefreshingMenu={isRefreshingMenu}
      tokenLabel={mode === "preview" ? "demo-token" : null}
      isDemoMode={mode === "preview"}
      confirmationMessage={resolvedConfirmation}
      onDismissConfirmation={dismissConfirmation}
      trackedOrders={trackedOrders}
      isPollingStatus={isPollingStatus}
      isRefreshingStatus={isRefreshingStatus}
      onRefreshOrderStatus={() => void refreshOrderStatuses()}
      onAddItem={addItem}
      onUpdateQuantity={updateQuantity}
      onUpdateNotes={updateNotes}
      onRemoveItem={removeItem}
      onClearCart={clearCart}
      onConfirmOrder={() => void confirmOrder()}
      isSubmittingOrder={isSubmittingOrder}
      submitError={submitError}
    />
  );
}

export function CashierView() {
  const realtime = useRealtime();
  const {
    mode,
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
  } = useCashierBilling();

  const syncedTimeLabel = lastSyncedAt
    ? new Date(lastSyncedAt).toLocaleTimeString([], {
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
      })
    : null;

  return (
    <PortalShellCard
      title="Cashier Billing & Checkout"
      route="/cashier"
      roles="cashier, manager (close: cashier only)"
      requirements="US-4, FR-2, NFR-8, NFR-11, Scenario 2"
      description="Open table checks, itemized digital bill breakdown with tax, unready-order guard, atomic Close Bill workflow, and printable receipts."
    >
      <div className="space-y-5">
        {/* Live Sync & Summary Toolbar */}
        <div
          data-testid="cashier-sync-toolbar"
          className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-line-subtle bg-surface-muted/60 px-4 py-3 text-xs print:hidden"
        >
          <div className="flex flex-wrap items-center gap-2 text-ink-secondary">
            <Badge
              variant={mode === "live" ? "info" : "warning"}
              size="sm"
              dot
            >
              {mode === "live" ? "Live API + WS" : "Offline Preview"}
            </Badge>
            <Badge
              variant={realtime.isConnected ? "success" : "neutral"}
              size="sm"
            >
              WS: {realtime.status}
            </Badge>
            {syncedTimeLabel && <span>Synced: {syncedTimeLabel}</span>}
            <Badge variant="brand" size="sm">
              Open: {summary.activeTableCount}
            </Badge>
            <Badge variant="success" size="sm">
              Ready: {summary.readyToCloseCount}
            </Badge>
            <Badge variant="warning" size="sm">
              Blocked: {summary.blockedCount}
            </Badge>
            <Badge variant="neutral" size="sm">
              Open Total:{" "}
              {formatCashierMoney(summary.totalOpenAmount, summary.currency)}
            </Badge>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {mode === "live" ? (
              <>
                <button
                  type="button"
                  onClick={() => void refreshAll()}
                  disabled={isRefreshing || isLoading}
                  className="rounded-lg border border-line-subtle bg-surface-elevated px-3 py-1.5 text-xs font-semibold text-ink-primary hover:bg-surface-muted disabled:opacity-60"
                >
                  {isRefreshing ? "Syncing..." : "Refresh Bills"}
                </button>
                {error && (
                  <button
                    type="button"
                    onClick={enterPreviewMode}
                    className="rounded-lg border border-line-subtle bg-surface-elevated px-3 py-1.5 text-xs font-semibold text-ink-primary hover:bg-surface-muted"
                  >
                    Load Offline Preview
                  </button>
                )}
              </>
            ) : (
              <button
                type="button"
                onClick={exitPreviewMode}
                className="rounded-lg bg-brand-primary px-3 py-1.5 text-xs font-semibold text-brand-contrast hover:opacity-95"
              >
                Back to Live API
              </button>
            )}
          </div>
        </div>

        {/* Last Closed Bill Confirmation Banner */}
        {lastClosedBill && (
          <div
            role="status"
            data-testid="cashier-closed-banner"
            className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-emerald-300 bg-emerald-50 px-4 py-3 text-xs text-emerald-950 dark:border-emerald-700/80 dark:bg-emerald-950/60 dark:text-emerald-100 print:hidden"
          >
            <div className="flex flex-wrap items-center gap-2">
              <Badge variant="success" size="sm" dot>
                Bill Closed
              </Badge>
              <span className="font-bold">
                {lastClosedBill.table_name} settled (
                {formatCashierMoney(
                  lastClosedBill.grand_total,
                  lastClosedBill.currency,
                )}{" "}
                via {lastClosedBill.payment_method.toUpperCase()})
              </span>
              <span className="opacity-85">
                · Table reset to Empty (Green) on waiter tablets.
              </span>
            </div>
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={() => void openHistoryReceipt(lastClosedBill.bill_id)}
                className="rounded-md border border-emerald-400/70 bg-white/80 px-2.5 py-1 text-xs font-semibold text-emerald-900 hover:bg-white dark:bg-slate-900/70 dark:text-emerald-100"
              >
                View Receipt
              </button>
              <button
                type="button"
                onClick={dismissLastClosed}
                className="rounded-md px-2 py-1 text-xs font-semibold opacity-80 hover:opacity-100"
              >
                Dismiss
              </button>
            </div>
          </div>
        )}

        {/* Active Bills + Digital Check Panel */}
        {isLoading && filteredBills.length === 0 ? (
          <LoadingState label="Loading open table bills from /api/v1/bills/active..." />
        ) : error && summary.activeTableCount === 0 ? (
          <div className="space-y-3">
            <ErrorState
              title="Could not load open table bills"
              message={error}
              onRetry={() => void refreshAll()}
            />
            <div className="flex justify-center">
              <button
                type="button"
                onClick={enterPreviewMode}
                className="rounded-lg border border-line-subtle bg-surface-elevated px-3 py-1.5 text-xs font-semibold text-ink-primary hover:bg-surface-muted"
              >
                Load Offline Preview
              </button>
            </div>
          </div>
        ) : (
          <div className="grid gap-5 lg:grid-cols-[minmax(0,340px)_1fr] print:hidden">
            <CashierActiveBillsList
              bills={filteredBills}
              summary={summary}
              filter={filter}
              selectedTableId={selectedTableId}
              onFilterChange={setFilter}
              onSelectTable={setSelectedTableId}
            />

            <CashierCheckPanel
              preview={selectedPreview}
              isLoading={isPreviewLoading}
              paymentMethod={paymentMethod}
              canCloseRole={canCloseRole}
              isClosingBill={isClosingBill}
              unreadyAlert={unreadyAlert}
              onPaymentMethodChange={setPaymentMethod}
              onCloseBill={() => void closeSelectedBill()}
              onOpenPrintPreview={openPreviewReceipt}
              onRefreshPreview={() => void refreshSelectedPreview()}
            />
          </div>
        )}

        {/* Recently Closed Bill History */}
        <div className="print:hidden">
          <CashierHistoryTable
            history={history}
            isReceiptLoading={isReceiptLoading}
            onViewReceipt={(billId) => void openHistoryReceipt(billId)}
          />
        </div>

        {/* Printable Check / Closed Receipt Modal */}
        <PrintableCheckModal
          bill={printableBill}
          onClose={closePrintableModal}
        />
      </div>
    </PortalShellCard>
  );
}

export function ManagerView() {
  const { user } = useAuth();
  const realtime = useRealtime();
  const manager = useManagerDashboard();

  const syncedTimeLabel = manager.lastSyncedAt
    ? new Date(manager.lastSyncedAt).toLocaleTimeString([], {
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
      })
    : null;

  const activeError =
    manager.activeTab === "menu"
      ? manager.menuError
      : manager.activeTab === "tables"
        ? manager.tablesError
        : manager.reportError || manager.auditError;

  const tabs: { id: ManagerTabId; label: string }[] = [
    { id: "menu", label: "Menu & Stock" },
    { id: "tables", label: "Tables & QR Codes" },
    { id: "reports", label: "Revenue & Audit" },
  ];

  return (
    <PortalShellCard
      title="Restaurant Manager Portal"
      route="/manager"
      roles="manager"
      requirements="US-5, FR-7, FR-9, NFR-11"
      description="Menu & live stock management, printable/rotatable table QR codes, date-range revenue reports, and compliance audit logs."
    >
      <div className="space-y-5">
        {/* Sync Toolbar */}
        <div
          data-testid="manager-sync-toolbar"
          className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-line-subtle bg-surface-muted/60 px-4 py-3 text-xs print:hidden"
        >
          <div className="flex flex-wrap items-center gap-2 text-ink-secondary">
            <Badge
              variant={manager.mode === "live" ? "info" : "warning"}
              size="sm"
              dot
            >
              {manager.mode === "live" ? "Live API + WS" : "Offline Preview"}
            </Badge>
            <Badge
              variant={realtime.isConnected ? "success" : "neutral"}
              size="sm"
            >
              WS: {realtime.status}
            </Badge>
            {syncedTimeLabel && <span>Synced: {syncedTimeLabel}</span>}
            {manager.lastStockEventAt && (
              <Badge variant="success" size="sm" dot>
                Live Stock Synced
              </Badge>
            )}
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {manager.mode === "live" ? (
              <>
                <button
                  type="button"
                  onClick={() => void manager.refreshActiveTab()}
                  className="rounded-lg border border-line-subtle bg-surface-elevated px-3 py-1.5 text-xs font-semibold text-ink-primary hover:bg-surface-muted"
                >
                  Refresh Tab
                </button>
                {activeError && (
                  <button
                    type="button"
                    onClick={manager.enterPreviewMode}
                    className="rounded-lg border border-line-subtle bg-surface-elevated px-3 py-1.5 text-xs font-semibold text-ink-primary hover:bg-surface-muted"
                  >
                    Load Offline Preview
                  </button>
                )}
              </>
            ) : (
              <button
                type="button"
                onClick={manager.exitPreviewMode}
                className="rounded-lg bg-brand-primary px-3 py-1.5 text-xs font-semibold text-brand-contrast hover:opacity-95"
              >
                Back to Live API
              </button>
            )}
          </div>
        </div>

        {/* 3-Tab Navigation */}
        <div
          role="tablist"
          aria-label="Manager dashboard sections"
          data-testid="manager-tabs"
          className="flex flex-wrap gap-1.5 rounded-xl border border-line-subtle bg-surface-muted/50 p-1.5 print:hidden"
        >
          {tabs.map((tab) => {
            const active = manager.activeTab === tab.id;
            return (
              <button
                key={tab.id}
                type="button"
                role="tab"
                data-tab={tab.id}
                aria-selected={active}
                onClick={() => manager.setActiveTab(tab.id)}
                className={`rounded-lg px-4 py-2 text-xs font-bold transition-colors sm:text-sm ${
                  active
                    ? "bg-brand-primary text-brand-contrast shadow-sm"
                    : "text-ink-secondary hover:bg-surface-elevated hover:text-ink-primary"
                }`}
              >
                {tab.label}
              </button>
            );
          })}
        </div>

        {/* Active Tab Content */}
        <div className="print:hidden">
          {manager.activeTab === "menu" ? (
            <ManagerMenuStockTab
              items={manager.menuItems}
              isLoading={manager.isMenuLoading}
              error={manager.menuError}
              updatingIds={manager.updatingMenuIds}
              onRetry={() => void manager.refreshMenu()}
              onCreateItem={manager.createMenuItem}
              onUpdateItem={manager.updateMenuItem}
              onToggleAvailability={manager.toggleMenuAvailability}
              onUpdateStock={manager.updateMenuStock}
            />
          ) : manager.activeTab === "tables" ? (
            <ManagerTablesQrTab
              tables={manager.tables}
              isLoading={manager.isTablesLoading}
              error={manager.tablesError}
              isQrLoading={manager.isQrLoading}
              onRetry={() => void manager.refreshTables()}
              onCreateTable={manager.createTable}
              onUpdateTable={manager.updateTable}
              onOpenQr={manager.openTableQr}
            />
          ) : (
            <ManagerRevenueAuditTab
              reportFrom={manager.reportFrom}
              reportTo={manager.reportTo}
              dateRangeError={manager.dateRangeError}
              revenueReport={manager.revenueReport}
              isReportLoading={manager.isReportLoading}
              reportError={manager.reportError}
              auditActionFilter={manager.auditActionFilter}
              auditLogs={manager.auditLogs}
              auditTotal={manager.auditTotal}
              isAuditLoading={manager.isAuditLoading}
              isExportingCsv={manager.isExportingCsv}
              auditError={manager.auditError}
              onFromChange={manager.setReportFrom}
              onToChange={manager.setReportTo}
              onActionFilterChange={manager.setAuditActionFilter}
              onApplyDatePreset={manager.applyDatePreset}
              onApplyFilters={manager.refreshReportsAndAudit}
              onExportCsv={manager.exportAuditCsv}
            />
          )}
        </div>

        {/* Printable / Downloadable Table QR Modal */}
        <PrintableQrModal
          qrToken={manager.activeQrToken}
          restaurantName={user?.tenant_name ?? "Cloud Restaurant"}
          isRotating={manager.isQrRotating}
          onClose={manager.closeQrModal}
          onRotate={manager.rotateActiveTableQr}
        />
      </div>
    </PortalShellCard>
  );
}
