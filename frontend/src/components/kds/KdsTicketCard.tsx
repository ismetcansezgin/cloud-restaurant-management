import { Badge } from "@/components/ui";
import {
  computeElapsedSeconds,
  countOrderItemUnits,
  formatElapsedTimer,
  getKdsUrgencyLevel,
  getOrderSourceMeta,
  type KdsUrgencyLevel,
} from "@/lib/kdsTicket";
import type { KdsOrderDto } from "@/types/api";

export interface KdsTicketCardProps {
  order: KdsOrderDto;
  queuePosition?: number;
  nowMs?: number;
  isNewPulse?: boolean;
  isUpdating?: boolean;
  onStartPreparing?: (order: KdsOrderDto) => void;
  onMarkReady?: (order: KdsOrderDto) => void;
  className?: string;
}

const URGENCY_STYLES: Record<
  KdsUrgencyLevel,
  { card: string; bar: string; timer: string }
> = {
  normal: {
    card: "border-line-subtle bg-surface-elevated",
    bar: "bg-brand-primary",
    timer: "border-line-subtle bg-surface-muted text-ink-primary",
  },
  warning: {
    card: "border-amber-300 bg-amber-50/40 dark:border-amber-700/80 dark:bg-amber-950/20",
    bar: "bg-amber-500",
    timer:
      "border-amber-300 bg-amber-100 text-amber-950 dark:border-amber-700 dark:bg-amber-950/80 dark:text-amber-100",
  },
  urgent: {
    card: "border-red-400 bg-red-50/50 dark:border-red-700/90 dark:bg-red-950/25",
    bar: "bg-red-500",
    timer:
      "border-red-400 bg-red-100 text-red-950 dark:border-red-700 dark:bg-red-950/80 dark:text-red-100",
  },
};

/**
 * Kitchen Display System (KDS) FIFO order ticket card (`FR-3`, `US-2`, `NFR-1`).
 */
export function KdsTicketCard({
  order,
  queuePosition,
  nowMs = Date.now(),
  isNewPulse = false,
  isUpdating = false,
  onStartPreparing,
  onMarkReady,
  className = "",
}: KdsTicketCardProps) {
  const elapsedSeconds = computeElapsedSeconds(order.created_at, nowMs);
  const urgency = getKdsUrgencyLevel(elapsedSeconds);
  const styles = URGENCY_STYLES[urgency];
  const sourceMeta = getOrderSourceMeta(order.source);
  const totalUnits = countOrderItemUnits(order);
  const shortOrderId = order.order_id.slice(-8);

  return (
    <article
      data-order-id={order.order_id}
      data-order-status={order.status}
      data-order-source={order.source}
      data-urgency={urgency}
      className={`flex flex-col overflow-hidden rounded-2xl border shadow-card transition-all duration-150 ${
        styles.card
      } ${
        isNewPulse
          ? "animate-pulse ring-2 ring-brand-primary ring-offset-2 ring-offset-surface-base"
          : ""
      } ${className}`}
    >
      <div aria-hidden="true" className={`h-1.5 w-full ${styles.bar}`} />

      {/* Ticket Header */}
      <header className="flex flex-wrap items-start justify-between gap-2 border-b border-line-subtle px-4 py-3">
        <div className="space-y-1.5">
          <div className="flex flex-wrap items-center gap-2">
            {queuePosition !== undefined && (
              <span className="font-mono text-xs font-bold text-ink-secondary">
                #{queuePosition}
              </span>
            )}
            <span className="inline-flex items-center rounded-md bg-brand-primary px-2 py-0.5 font-mono text-xs font-bold text-brand-contrast">
              T{order.table_number}
            </span>
            <h2 className="text-sm font-bold text-ink-primary">
              {order.table_name}
            </h2>
          </div>

          <div className="flex flex-wrap items-center gap-1.5">
            <Badge variant={sourceMeta.badgeVariant} size="sm">
              {sourceMeta.label}
            </Badge>
            <Badge
              dot
              variant={order.status === "preparing" ? "warning" : "neutral"}
              size="sm"
            >
              {order.status === "preparing" ? "Preparing" : "Pending"}
            </Badge>
            {isNewPulse && (
              <Badge variant="success" size="sm">
                New
              </Badge>
            )}
          </div>
        </div>

        <div
          aria-label="Elapsed kitchen time"
          className={`rounded-lg border px-2.5 py-1 text-right font-mono text-sm font-bold tabular-nums ${styles.timer}`}
        >
          {formatElapsedTimer(elapsedSeconds)}
        </div>
      </header>

      {/* Ordered Dish Lines */}
      <ul className="flex-1 space-y-2.5 px-4 py-3.5" aria-label="Ticket items">
        {order.items.map((item, idx) => (
          <li
            key={`${item.menu_item_id}-${idx}`}
            className="rounded-lg border border-line-subtle bg-surface-base/70 px-3 py-2"
          >
            <div className="flex items-baseline gap-2.5">
              <span className="inline-flex min-w-[2rem] justify-center rounded bg-surface-muted px-1.5 py-0.5 font-mono text-xs font-extrabold text-brand-primary">
                {item.quantity}x
              </span>
              <span className="min-w-0 break-words text-sm font-semibold text-ink-primary">
                {item.name}
              </span>
            </div>

            {item.notes && item.notes.trim().length > 0 && (
              <p className="mt-1.5 break-words rounded border border-amber-300/80 bg-amber-50 px-2.5 py-1 text-xs font-medium text-amber-950 dark:border-amber-700/60 dark:bg-amber-950/50 dark:text-amber-100">
                Note: {item.notes}
              </p>
            )}
          </li>
        ))}
      </ul>

      {/* Ticket Footer & Chef Actions */}
      <footer className="flex flex-wrap items-center justify-between gap-2 border-t border-line-subtle bg-surface-muted/60 px-4 py-3">
        <div className="text-[11px] text-ink-secondary">
          <span className="font-semibold text-ink-primary">
            {totalUnits} unit{totalUnits === 1 ? "" : "s"}
          </span>{" "}
          · <code className="font-mono">{shortOrderId}</code>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {order.status === "pending" && onStartPreparing && (
            <button
              type="button"
              disabled={isUpdating}
              onClick={() => onStartPreparing(order)}
              className="min-h-[40px] rounded-lg border border-line-subtle bg-surface-elevated px-3 py-1.5 text-xs font-semibold text-ink-primary hover:bg-surface-muted disabled:cursor-not-allowed disabled:opacity-50"
            >
              Start Preparing
            </button>
          )}

          {onMarkReady && (
            <button
              type="button"
              disabled={isUpdating}
              onClick={() => onMarkReady(order)}
              className="min-h-[40px] rounded-lg bg-emerald-600 px-3.5 py-1.5 text-xs font-bold text-white shadow-sm hover:bg-emerald-700 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {isUpdating ? "Updating..." : "Mark Ready"}
            </button>
          )}
        </div>
      </footer>
    </article>
  );
}
