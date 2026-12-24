import { Badge } from "@/components/ui";
import {
  formatQrPrice,
  getQrOrderStatusMeta,
  type QrTrackedOrder,
} from "@/lib/qrCart";

export interface QrOrderStatusPanelProps {
  orders: readonly QrTrackedOrder[];
  isPolling?: boolean;
  isRefreshing?: boolean;
  onRefresh?: () => void;
  className?: string;
}

const PROGRESS_STEPS = ["Sent", "Preparing", "Ready", "Served"] as const;

function formatUpdatedTime(iso: string): string {
  const parsed = Date.parse(iso);
  if (!Number.isFinite(parsed)) {
    return "";
  }
  return new Date(parsed).toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

/**
 * Customer-facing live order progress panel (`FR-4`, `US-3`, `NFR-12`).
 * Renders a compact 4-step tracker with itemized breakdown and auto-polling indicator.
 */
export function QrOrderStatusPanel({
  orders,
  isPolling = false,
  isRefreshing = false,
  onRefresh,
  className = "",
}: QrOrderStatusPanelProps) {
  if (orders.length === 0) {
    return null;
  }

  return (
    <section
      data-testid="qr-order-status-panel"
      aria-label="Your live orders"
      className={`min-w-0 space-y-3 rounded-2xl border border-line-subtle bg-surface-elevated p-4 shadow-sm ${className}`}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <h2 className="text-sm font-bold text-ink-primary">
            Your Live Orders
          </h2>
          <Badge variant="brand" size="sm">
            {orders.length}
          </Badge>
          {isPolling && (
            <Badge variant="info" size="sm" dot>
              Auto-updating
            </Badge>
          )}
        </div>

        {onRefresh && (
          <button
            type="button"
            onClick={onRefresh}
            disabled={isRefreshing}
            className="rounded-lg border border-line-subtle bg-surface-muted px-2.5 py-1 text-xs font-semibold text-ink-primary hover:bg-surface-base disabled:opacity-60"
          >
            {isRefreshing ? "Updating..." : "Refresh Status"}
          </button>
        )}
      </div>

      <div className="space-y-3">
        {orders.map((order) => {
          const meta = getQrOrderStatusMeta(order.status);
          const shortId = order.order_id.slice(-6).toUpperCase();
          const updatedLabel = formatUpdatedTime(order.updated_at);

          return (
            <article
              key={order.order_id}
              data-testid="qr-tracked-order"
              data-order-id={order.order_id}
              data-order-status={order.status}
              className="min-w-0 rounded-xl border border-line-subtle bg-surface-base p-3.5"
            >
              <div className="flex flex-wrap items-start justify-between gap-2">
                <div className="min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-mono text-xs font-bold text-ink-primary">
                      #{shortId}
                    </span>
                    <Badge variant={meta.badgeVariant} size="sm" dot>
                      {meta.label}
                    </Badge>
                  </div>
                  <p className="mt-1 break-words text-xs text-ink-secondary">
                    {meta.description}
                  </p>
                </div>

                {updatedLabel && (
                  <span className="shrink-0 font-mono text-[11px] text-ink-secondary">
                    {updatedLabel}
                  </span>
                )}
              </div>

              {order.status === "cancelled" ? (
                <div className="mt-3 rounded-lg border border-red-300 bg-red-50 px-3 py-2 text-xs font-medium text-red-900 dark:border-red-700/80 dark:bg-red-950/50 dark:text-red-200">
                  This order was cancelled. Please ask your waiter if you have
                  any questions.
                </div>
              ) : (
                <ol
                  aria-label="Order progress"
                  className="mt-3 grid grid-cols-4 gap-1.5"
                >
                  {PROGRESS_STEPS.map((stepLabel, idx) => {
                    const completed = meta.stepIndex >= idx;
                    const isCurrent = meta.stepIndex === idx;
                    return (
                      <li key={stepLabel} className="min-w-0">
                        <div
                          className={`h-1.5 w-full rounded-full ${
                            completed ? "bg-brand-primary" : "bg-surface-muted"
                          }`}
                        />
                        <p
                          className={`mt-1 truncate text-[10px] font-semibold ${
                            isCurrent
                              ? "text-brand-primary"
                              : completed
                                ? "text-ink-primary"
                                : "text-ink-secondary"
                          }`}
                        >
                          {stepLabel}
                        </p>
                      </li>
                    );
                  })}
                </ol>
              )}

              <ul className="mt-3 space-y-1 border-t border-line-subtle pt-2.5 text-xs">
                {order.items.map((item, idx) => (
                  <li
                    key={`${order.order_id}-${item.menu_item_id}-${idx}`}
                    className="flex items-start justify-between gap-2"
                  >
                    <div className="min-w-0 flex-1">
                      <p className="break-words text-ink-primary">
                        <span className="font-mono font-bold">
                          {item.quantity}x
                        </span>{" "}
                        {item.name}
                      </p>
                      {item.notes && (
                        <p className="break-words text-[11px] text-ink-secondary">
                          Note: {item.notes}
                        </p>
                      )}
                    </div>
                    <span className="shrink-0 font-mono text-ink-secondary">
                      {formatQrPrice(item.line_total, order.currency)}
                    </span>
                  </li>
                ))}
              </ul>

              <div className="mt-2 flex items-center justify-between border-t border-line-subtle pt-2 text-xs">
                <span className="font-medium text-ink-secondary">Total</span>
                <span className="font-mono font-bold text-ink-primary">
                  {formatQrPrice(order.subtotal, order.currency)}
                </span>
              </div>
            </article>
          );
        })}
      </div>
    </section>
  );
}
