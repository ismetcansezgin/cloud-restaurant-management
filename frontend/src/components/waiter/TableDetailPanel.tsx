import { useState } from "react";
import { TableStatusBadge } from "@/components/TableStatusBadge";
import { Badge, EmptyState } from "@/components/ui";
import {
  TABLE_STATUS_META,
  formatTableCurrency,
  type TablePlanItem,
} from "@/lib/tablePlan";
import type { TableBillPreviewResponse, TableStatus } from "@/types/api";

export interface TableDetailPanelProps {
  table: TablePlanItem | null;
  billPreview: TableBillPreviewResponse | null;
  isBillLoading?: boolean;
  isUpdatingStatus?: boolean;
  deliveringOrderId?: string | null;
  cancellingOrderId?: string | null;
  isPreviewMode?: boolean;
  onChangeStatus?: (table: TablePlanItem, nextStatus: TableStatus) => void;
  onRefreshBill?: () => void;
  onMarkDelivered?: (orderId: string, tableId: string) => void;
  onCancelOrder?: (
    orderId: string,
    tableId: string,
    reason: string,
  ) => Promise<boolean> | void;
  onOpenOrderDrawer?: (table: TablePlanItem) => void;
}

const STATUS_ACTIONS: readonly { status: TableStatus; label: string }[] = [
  { status: "empty", label: "Empty" },
  { status: "occupied", label: "Occupied" },
  { status: "awaiting_order", label: "Awaiting Order" },
] as const;

/**
 * Waiter Tablet side/bottom detail inspector displaying selected table state transitions,
 * active bill line items, and Ready-to-deliver order confirmations.
 */
export function TableDetailPanel({
  table,
  billPreview,
  isBillLoading = false,
  isUpdatingStatus = false,
  deliveringOrderId = null,
  cancellingOrderId = null,
  isPreviewMode = false,
  onChangeStatus,
  onRefreshBill,
  onMarkDelivered,
  onCancelOrder,
  onOpenOrderDrawer,
}: TableDetailPanelProps) {
  const [cancellingDraftId, setCancellingDraftId] = useState<string | null>(
    null,
  );
  const [cancelReason, setCancelReason] = useState("");
  if (!table) {
    return (
      <aside
        data-testid="waiter-table-detail"
        className="rounded-xl border border-line-subtle bg-surface-elevated p-4 shadow-sm"
      >
        <EmptyState
          title="No table selected"
          description="Tap any table card in the floor plan to inspect its active bill or update its status."
        />
      </aside>
    );
  }

  const readyOrders =
    billPreview?.orders.filter((order) => order.status === "ready") ?? [];
  const cancellableOrders =
    billPreview?.orders.filter(
      (order) => order.status === "pending" || order.status === "preparing",
    ) ?? [];
  const summaryTotal =
    billPreview && billPreview.orders.length > 0
      ? formatTableCurrency(billPreview.grand_total, billPreview.currency)
      : table.billSummary
        ? formatTableCurrency(
            table.billSummary.grand_total,
            table.billSummary.currency,
          )
        : null;

  return (
    <aside
      data-testid="waiter-table-detail"
      data-selected-table-id={table.id}
      className="flex flex-col gap-4 rounded-xl border border-line-subtle bg-surface-elevated p-4 shadow-sm"
    >
      <div className="flex items-start justify-between gap-3 border-b border-line-subtle pb-3">
        <div>
          <p className="text-[11px] font-semibold uppercase tracking-wider text-ink-secondary">
            Table #{table.table_number} · {table.capacity} seats
          </p>
          <h2 className="mt-0.5 text-lg font-bold leading-tight text-ink-primary">
            {table.name}
          </h2>
        </div>
        <TableStatusBadge status={table.status} />
      </div>

      {onOpenOrderDrawer && (
        <button
          type="button"
          onClick={() => onOpenOrderDrawer(table)}
          className="min-h-[42px] w-full rounded-lg bg-brand-primary px-3 py-2 text-xs font-bold text-brand-contrast transition-opacity hover:opacity-95"
        >
          {table.status === "empty"
            ? "New Table Order"
            : "Add Items to Table Order"}
        </button>
      )}

      <div>
        <p className="text-xs font-semibold text-ink-secondary">
          Quick Status Transition
        </p>
        <div className="mt-2 grid grid-cols-1 gap-1.5 sm:grid-cols-3">
          {STATUS_ACTIONS.map((action) => {
            const isCurrent = table.status === action.status;
            const meta = TABLE_STATUS_META[action.status];
            return (
              <button
                key={action.status}
                type="button"
                disabled={isCurrent || isUpdatingStatus || !onChangeStatus}
                onClick={() => onChangeStatus?.(table, action.status)}
                aria-pressed={isCurrent}
                className={`min-h-[42px] rounded-lg border px-2 py-1.5 text-xs font-semibold transition-colors disabled:cursor-not-allowed ${
                  isCurrent
                    ? "border-brand-primary bg-brand-primary text-brand-contrast"
                    : "border-line-subtle bg-surface-muted text-ink-primary hover:bg-surface-base disabled:opacity-60"
                }`}
              >
                <span className="inline-flex items-center gap-1">
                  <span
                    aria-hidden="true"
                    className={`h-1.5 w-1.5 rounded-full ${
                      isCurrent ? "bg-current" : meta.dotClass
                    }`}
                  />
                  <span>{action.label}</span>
                </span>
              </button>
            );
          })}
        </div>
        {isUpdatingStatus && (
          <p className="mt-1.5 text-[11px] font-medium text-ink-secondary">
            Syncing status update across staff tablets...
          </p>
        )}
      </div>

      {readyOrders.length > 0 && (
        <div className="space-y-2 rounded-lg border border-emerald-300 bg-emerald-50 p-3 dark:border-emerald-700 dark:bg-emerald-950/50">
          <div className="flex items-center justify-between gap-2">
            <p className="text-xs font-bold text-emerald-900 dark:text-emerald-100">
              Ready to Serve ({readyOrders.length})
            </p>
            <Badge variant="success" size="sm" dot>
              Kitchen Ready
            </Badge>
          </div>
          {readyOrders.map((order) => (
            <div
              key={order.order_id}
              className="flex items-center justify-between gap-2 rounded-md border border-emerald-200 bg-white/80 px-2.5 py-2 text-xs dark:border-emerald-800 dark:bg-slate-900/70"
            >
              <div>
                <p className="font-semibold text-ink-primary">
                  Order · {order.source.toUpperCase()}
                </p>
                <p className="font-mono text-[10px] text-ink-secondary">
                  {order.order_id.slice(0, 8)}
                </p>
              </div>
              {onMarkDelivered && (
                <button
                  type="button"
                  disabled={deliveringOrderId === order.order_id}
                  onClick={() => onMarkDelivered(order.order_id, table.id)}
                  className="min-h-[34px] rounded-md bg-emerald-600 px-2.5 py-1 text-xs font-semibold text-white hover:bg-emerald-700 disabled:opacity-60"
                >
                  {deliveringOrderId === order.order_id
                    ? "Delivering..."
                    : "Mark Delivered"}
                </button>
              )}
            </div>
          ))}
        </div>
      )}

      {cancellableOrders.length > 0 && onCancelOrder && (
        <div className="space-y-2 rounded-lg border border-line-subtle bg-surface-muted/60 p-3">
          <p className="text-xs font-bold text-ink-primary">
            Active Kitchen Orders ({cancellableOrders.length})
          </p>
          {cancellableOrders.map((order) => {
            const isDrafting = cancellingDraftId === order.order_id;
            const isCancelling = cancellingOrderId === order.order_id;
            return (
              <div
                key={order.order_id}
                className="space-y-2 rounded-md border border-line-subtle bg-surface-elevated px-2.5 py-2 text-xs"
              >
                <div className="flex items-center justify-between gap-2">
                  <div>
                    <p className="font-semibold text-ink-primary">
                      #{order.order_id.slice(0, 8)} · {order.source.toUpperCase()}
                    </p>
                    <p className="text-[11px] capitalize text-ink-secondary">
                      {order.status}
                    </p>
                  </div>
                  {!isDrafting && (
                    <button
                      type="button"
                      data-testid="waiter-cancel-order-btn"
                      disabled={isCancelling}
                      onClick={() => {
                        setCancellingDraftId(order.order_id);
                        setCancelReason("");
                      }}
                      className="min-h-[32px] rounded-md border border-rose-300 bg-rose-50 px-2.5 py-1 text-xs font-semibold text-rose-700 hover:bg-rose-100 disabled:opacity-60 dark:border-rose-800 dark:bg-rose-950/60 dark:text-rose-200"
                    >
                      Cancel Order
                    </button>
                  )}
                </div>
                {isDrafting && (
                  <div className="space-y-2 border-t border-line-subtle pt-2">
                    <input
                      type="text"
                      value={cancelReason}
                      onChange={(e) => setCancelReason(e.target.value)}
                      placeholder="Cancellation reason..."
                      maxLength={250}
                      className="w-full rounded-md border border-line-subtle bg-surface-base px-2.5 py-1.5 text-xs text-ink-primary"
                    />
                    <div className="flex items-center gap-1.5">
                      <button
                        type="button"
                        disabled={isCancelling || !cancelReason.trim()}
                        onClick={async () => {
                          const ok = await onCancelOrder(
                            order.order_id,
                            table.id,
                            cancelReason,
                          );
                          if (ok !== false) {
                            setCancellingDraftId(null);
                            setCancelReason("");
                          }
                        }}
                        className="rounded-md bg-rose-600 px-2.5 py-1 text-xs font-semibold text-white hover:bg-rose-700 disabled:opacity-60"
                      >
                        {isCancelling ? "Cancelling..." : "Confirm Cancel"}
                      </button>
                      <button
                        type="button"
                        disabled={isCancelling}
                        onClick={() => {
                          setCancellingDraftId(null);
                          setCancelReason("");
                        }}
                        className="rounded-md border border-line-subtle bg-surface-muted px-2.5 py-1 text-xs font-semibold text-ink-primary hover:bg-surface-base"
                      >
                        Keep Order
                      </button>
                    </div>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}

      <div className="border-t border-line-subtle pt-3">
        <div className="flex items-center justify-between gap-2">
          <div>
            <p className="text-xs font-semibold text-ink-primary">
              Active Bill Preview
            </p>
            <p className="text-[11px] text-ink-secondary">
              {isPreviewMode
                ? "Offline preview summary"
                : "Live check from billing-reports-service"}
            </p>
          </div>

          {!isPreviewMode && onRefreshBill && (
            <button
              type="button"
              onClick={onRefreshBill}
              disabled={isBillLoading}
              className="rounded-md border border-line-subtle bg-surface-muted px-2.5 py-1 text-[11px] font-semibold text-ink-primary hover:opacity-90 disabled:opacity-60"
            >
              {isBillLoading ? "Syncing..." : "Refresh Bill"}
            </button>
          )}
        </div>

        {isBillLoading && !billPreview ? (
          <p className="mt-3 text-xs text-ink-secondary">
            Loading active bill items...
          </p>
        ) : billPreview && billPreview.orders.length > 0 ? (
          <div className="mt-3 space-y-2.5">
            <div className="flex flex-wrap items-center gap-1.5">
              <Badge variant="neutral" size="sm">
                {billPreview.orders.length} open order
                {billPreview.orders.length === 1 ? "" : "s"}
              </Badge>
              {billPreview.blocking_orders.length > 0 ? (
                <Badge variant="warning" size="sm">
                  {billPreview.blocking_orders.length} in kitchen
                </Badge>
              ) : (
                <Badge variant="success" size="sm">
                  Ready to close
                </Badge>
              )}
            </div>

            <ul className="max-h-48 divide-y divide-line-subtle overflow-y-auto rounded-lg border border-line-subtle bg-surface-muted/50 px-3">
              {billPreview.items.map((item) => (
                <li
                  key={`${item.menu_item_id}-${item.unit_price}`}
                  className="flex items-center justify-between gap-2 py-2 text-xs"
                >
                  <span className="min-w-0 truncate text-ink-primary">
                    <strong className="font-mono">{item.quantity}x</strong>{" "}
                    {item.name}
                  </span>
                  <span className="shrink-0 font-mono font-semibold text-ink-primary">
                    {formatTableCurrency(
                      item.line_total,
                      billPreview.currency,
                    )}
                  </span>
                </li>
              ))}
            </ul>

            <div className="space-y-1 rounded-lg border border-line-subtle bg-surface-muted px-3 py-2.5 text-xs">
              <div className="flex justify-between text-ink-secondary">
                <span>Subtotal</span>
                <span className="font-mono">
                  {formatTableCurrency(
                    billPreview.subtotal,
                    billPreview.currency,
                  )}
                </span>
              </div>
              <div className="flex justify-between text-ink-secondary">
                <span>Tax</span>
                <span className="font-mono">
                  {formatTableCurrency(
                    billPreview.tax_amount,
                    billPreview.currency,
                  )}
                </span>
              </div>
              <div className="flex justify-between border-t border-line-subtle pt-1.5 text-sm font-bold text-ink-primary">
                <span>Total</span>
                <span className="font-mono">{summaryTotal}</span>
              </div>
            </div>
          </div>
        ) : summaryTotal ? (
          <div className="mt-3 rounded-lg border border-line-subtle bg-surface-muted px-3 py-2.5 text-xs">
            <div className="flex items-center justify-between">
              <span className="text-ink-secondary">Estimated Total</span>
              <span className="font-mono text-sm font-bold text-ink-primary">
                {summaryTotal}
              </span>
            </div>
            {table.billSummary?.open_order_count !== undefined && (
              <p className="mt-1 text-[11px] text-ink-secondary">
                {table.billSummary.open_order_count} open order(s)
                {table.billSummary.unready_order_count
                  ? ` · ${table.billSummary.unready_order_count} in kitchen`
                  : " · Kitchen clear"}
              </p>
            )}
          </div>
        ) : (
          <p className="mt-3 rounded-lg border border-line-subtle bg-surface-muted/60 px-3 py-2.5 text-xs text-ink-secondary">
            No open orders on this table yet.
          </p>
        )}
      </div>
    </aside>
  );
}
