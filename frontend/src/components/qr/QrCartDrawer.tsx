import { useEffect } from "react";
import { EmptyState } from "@/components/ui";
import {
  QR_MAX_NOTE_LENGTH,
  computeQrCartSummary,
  formatCentsToDecimal,
  formatQrPrice,
  parsePriceToCents,
  type QrCartItem,
} from "@/lib/qrCart";

export interface QrCartDrawerProps {
  open: boolean;
  onClose: () => void;
  tableName: string;
  currency: string;
  items: readonly QrCartItem[];
  onUpdateQuantity: (menuItemId: string, nextQuantity: number) => void;
  onUpdateNotes: (menuItemId: string, notes: string) => void;
  onRemoveItem: (menuItemId: string) => void;
  onClearCart: () => void;
  onConfirmOrder: () => void;
  isSubmitting?: boolean;
  submitError?: string | null;
}

/**
 * Mobile-first bottom-sheet / slide-over Cart drawer for Customer QR ordering (`FR-4`, `NFR-12`).
 */
export function QrCartDrawer({
  open,
  onClose,
  tableName,
  currency,
  items,
  onUpdateQuantity,
  onUpdateNotes,
  onRemoveItem,
  onClearCart,
  onConfirmOrder,
  isSubmitting = false,
  submitError = null,
}: QrCartDrawerProps) {
  useEffect(() => {
    if (!open) return;

    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !isSubmitting) {
        onClose();
      }
    };

    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    window.addEventListener("keydown", handleKeyDown);

    return () => {
      document.body.style.overflow = previousOverflow;
      window.removeEventListener("keydown", handleKeyDown);
    };
  }, [open, isSubmitting, onClose]);

  if (!open) return null;

  const summary = computeQrCartSummary(items, currency);

  return (
    <div
      className="fixed inset-0 z-50 flex items-end justify-center bg-slate-950/60 backdrop-blur-sm sm:items-stretch sm:justify-end"
      onClick={() => {
        if (!isSubmitting) {
          onClose();
        }
      }}
      role="presentation"
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="qr-cart-drawer-title"
        onClick={(e) => e.stopPropagation()}
        className="max-h-drawer-safe flex w-full flex-col overflow-hidden rounded-t-2xl border border-line-subtle bg-surface-elevated shadow-2xl sm:h-full sm:max-h-none sm:max-w-md sm:rounded-none sm:rounded-l-2xl"
      >
        {/* Header */}
        <div className="flex items-center justify-between gap-3 border-b border-line-subtle px-4 py-3.5 sm:px-5">
          <div>
            <h2
              id="qr-cart-drawer-title"
              className="text-base font-bold text-ink-primary"
            >
              Your Order Cart
            </h2>
            <p className="text-xs text-ink-secondary">
              {tableName} · {summary.itemCount} item
              {summary.itemCount === 1 ? "" : "s"}
            </p>
          </div>

          <button
            type="button"
            onClick={onClose}
            disabled={isSubmitting}
            aria-label="Close cart drawer"
            className="rounded-lg border border-line-subtle bg-surface-muted px-2.5 py-1.5 text-xs font-semibold text-ink-secondary hover:text-ink-primary disabled:opacity-50"
          >
            Close
          </button>
        </div>

        {/* Cart Line Items */}
        <div className="overscroll-contain-y flex-1 overflow-y-auto px-4 py-4 sm:px-5">
          {items.length === 0 ? (
            <EmptyState
              title="Your cart is empty"
              description="Tap + Add next to any available dish on the menu to start your order."
            />
          ) : (
            <ul className="space-y-3" aria-label="Cart items">
              {items.map((item) => {
                const lineCents =
                  parsePriceToCents(item.price) * item.quantity;
                const lineTotal = formatCentsToDecimal(lineCents);

                return (
                  <li
                    key={item.menu_item_id}
                    className="rounded-xl border border-line-subtle bg-surface-base p-3.5"
                  >
                    <div className="flex items-start justify-between gap-2">
                      <div className="min-w-0 flex-1">
                        <p className="truncate text-sm font-semibold text-ink-primary">
                          {item.name}
                        </p>
                        <p className="mt-0.5 font-mono text-xs text-ink-secondary">
                          {formatQrPrice(item.price, summary.currency)} each
                        </p>
                      </div>

                      <div className="text-right">
                        <p className="font-mono text-sm font-bold text-ink-primary">
                          {formatQrPrice(lineTotal, summary.currency)}
                        </p>
                        <button
                          type="button"
                          onClick={() => onRemoveItem(item.menu_item_id)}
                          disabled={isSubmitting}
                          className="mt-1 text-[11px] font-semibold text-red-600 hover:underline dark:text-red-400 disabled:opacity-50"
                        >
                          Remove
                        </button>
                      </div>
                    </div>

                    <div className="mt-3 flex flex-wrap items-center justify-between gap-3">
                      <div className="inline-flex items-center rounded-lg border border-line-subtle bg-surface-elevated">
                        <button
                          type="button"
                          onClick={() =>
                            onUpdateQuantity(
                              item.menu_item_id,
                              item.quantity - 1,
                            )
                          }
                          disabled={isSubmitting}
                          aria-label={`Decrease quantity of ${item.name}`}
                          className="flex h-9 w-9 items-center justify-center text-base font-bold text-ink-primary hover:bg-surface-muted disabled:opacity-50"
                        >
                          −
                        </button>
                        <span className="min-w-[2.25rem] text-center font-mono text-xs font-bold text-ink-primary">
                          {item.quantity}
                        </span>
                        <button
                          type="button"
                          onClick={() =>
                            onUpdateQuantity(
                              item.menu_item_id,
                              item.quantity + 1,
                            )
                          }
                          disabled={isSubmitting}
                          aria-label={`Increase quantity of ${item.name}`}
                          className="flex h-9 w-9 items-center justify-center text-base font-bold text-ink-primary hover:bg-surface-muted disabled:opacity-50"
                        >
                          +
                        </button>
                      </div>

                      <div className="min-w-0 flex-1 sm:min-w-[160px]">
                        <label
                          htmlFor={`qr-note-${item.menu_item_id}`}
                          className="sr-only"
                        >
                          Kitchen note for {item.name}
                        </label>
                        <input
                          id={`qr-note-${item.menu_item_id}`}
                          type="text"
                          value={item.notes}
                          maxLength={QR_MAX_NOTE_LENGTH}
                          disabled={isSubmitting}
                          onChange={(e) =>
                            onUpdateNotes(item.menu_item_id, e.target.value)
                          }
                          placeholder="Kitchen note (e.g. No onions)"
                          className="w-full rounded-lg border border-line-subtle bg-surface-elevated px-2.5 py-2 text-xs text-ink-primary placeholder:text-ink-secondary focus:border-brand-primary focus:outline-none disabled:opacity-60"
                        />
                      </div>
                    </div>
                  </li>
                );
              })}
            </ul>
          )}
        </div>

        {/* Footer Summary & Submit */}
        <div className="border-t border-line-subtle bg-surface-elevated px-4 pt-4 pb-safe sm:px-5">
          {submitError && (
            <div
              role="alert"
              className="mb-3 rounded-lg border border-red-300 bg-red-50 px-3 py-2 text-xs font-medium text-red-900 dark:border-red-700/80 dark:bg-red-950/60 dark:text-red-200"
            >
              {submitError}
            </div>
          )}

          <div className="flex items-center justify-between text-sm">
            <span className="font-medium text-ink-secondary">
              Estimated Subtotal
            </span>
            <strong className="font-mono text-base font-bold text-ink-primary">
              {formatQrPrice(summary.subtotal, summary.currency)}
            </strong>
          </div>

          <div className="mt-3 flex items-center gap-2.5">
            <button
              type="button"
              onClick={onClearCart}
              disabled={items.length === 0 || isSubmitting}
              className="min-h-[44px] rounded-xl border border-line-subtle bg-surface-muted px-3.5 py-2.5 text-xs font-semibold text-ink-secondary hover:text-ink-primary disabled:opacity-50"
            >
              Clear
            </button>
            <button
              type="button"
              onClick={onConfirmOrder}
              disabled={items.length === 0 || isSubmitting}
              className="min-h-[44px] flex-1 rounded-xl bg-brand-primary px-4 py-2.5 text-sm font-bold text-brand-contrast transition-opacity hover:opacity-95 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {isSubmitting ? "Sending Order..." : "Confirm Order"}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
