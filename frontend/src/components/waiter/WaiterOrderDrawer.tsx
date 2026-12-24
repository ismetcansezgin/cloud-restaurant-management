import { useEffect, useMemo, useState } from "react";
import { TableStatusBadge } from "@/components/TableStatusBadge";
import { Badge, EmptyState, ErrorState } from "@/components/ui";
import { formatTableCurrency, type TablePlanItem } from "@/lib/tablePlan";
import {
  WAITER_CATEGORY_ALL,
  WAITER_SOLD_OUT_MESSAGE,
  extractWaiterMenuCategories,
  filterWaiterMenuItems,
  isWaiterMenuItemSoldOut,
  type WaiterCartSession,
  type WaiterCartSummary,
} from "@/lib/waiterOrder";
import type { MenuItemDto } from "@/types/api";

export interface WaiterOrderDrawerProps {
  table: TablePlanItem | null;
  isOpen: boolean;
  menuItems: readonly MenuItemDto[];
  isMenuLoading: boolean;
  menuError: string | null;
  cartSession: WaiterCartSession | null;
  cartSummary: WaiterCartSummary | null;
  soldOutConflicts: readonly MenuItemDto[];
  cartFeedback: string | null;
  isSubmitting: boolean;
  submitError: string | null;
  isPreviewMode?: boolean;
  onClose: () => void;
  onRefreshMenu: () => void;
  onAddMenuItem: (item: MenuItemDto) => void;
  onUpdateQuantity: (menuItemId: string, nextQuantity: number) => void;
  onUpdateNotes: (menuItemId: string, notes: string) => void;
  onRemoveItem: (menuItemId: string) => void;
  onClearCart: () => void;
  onSubmitOrder: () => void;
}

/**
 * Waiter Tablet Order Entry Drawer (`FR-1`, `FR-6`, `NFR-7`, `NFR-8`):
 * fast category/search item picker, disabled sold-out items, kitchen notes,
 * persistent cart `Idempotency-Key`, and double-tap-safe submission.
 */
export function WaiterOrderDrawer({
  table,
  isOpen,
  menuItems,
  isMenuLoading,
  menuError,
  cartSession,
  cartSummary,
  soldOutConflicts,
  cartFeedback,
  isSubmitting,
  submitError,
  isPreviewMode = false,
  onClose,
  onRefreshMenu,
  onAddMenuItem,
  onUpdateQuantity,
  onUpdateNotes,
  onRemoveItem,
  onClearCart,
  onSubmitOrder,
}: WaiterOrderDrawerProps) {
  const [selectedCategory, setSelectedCategory] = useState(WAITER_CATEGORY_ALL);
  const [searchQuery, setSearchQuery] = useState("");

  useEffect(() => {
    if (!isOpen) return;
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !isSubmitting) {
        onClose();
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => {
      document.body.style.overflow = previousOverflow;
      window.removeEventListener("keydown", handleKeyDown);
    };
  }, [isOpen, isSubmitting, onClose]);

  const categories = useMemo(
    () => extractWaiterMenuCategories(menuItems),
    [menuItems],
  );

  const visibleMenu = useMemo(
    () =>
      filterWaiterMenuItems(menuItems, {
        category: selectedCategory,
        search: searchQuery,
      }),
    [menuItems, selectedCategory, searchQuery],
  );

  if (!isOpen || !table || !cartSession || !cartSummary) {
    return null;
  }

  const lineQuantityMap = new Map<string, number>();
  for (const line of cartSession.items) {
    lineQuantityMap.set(line.menu_item_id, line.quantity);
  }

  const conflictIds = new Set(soldOutConflicts.map((item) => item.id));
  const canConfirm =
    cartSession.items.length > 0 &&
    soldOutConflicts.length === 0 &&
    !isSubmitting;

  return (
    <div
      className="fixed inset-0 z-40 flex justify-end bg-slate-950/60 backdrop-blur-sm"
      role="presentation"
      onClick={(event) => {
        if (event.target === event.currentTarget && !isSubmitting) {
          onClose();
        }
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="waiter-order-drawer-title"
        data-testid="waiter-order-drawer"
        data-table-id={table.id}
        data-idempotency-key={cartSession.idempotencyKey}
        className="h-dvh-safe flex w-full max-w-3xl flex-col bg-surface-elevated text-ink-primary shadow-2xl"
      >
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-line-subtle px-5 py-4 pt-safe">
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <p className="text-xs font-semibold uppercase tracking-wider text-brand-primary">
                Waiter Order Entry · FR-1
              </p>
              <TableStatusBadge status={table.status} />
              {isPreviewMode && (
                <Badge variant="warning" size="sm">
                  Offline Preview
                </Badge>
              )}
            </div>
            <h2
              id="waiter-order-drawer-title"
              className="mt-1 truncate text-lg font-bold tracking-tight"
            >
              Table {table.table_number} — {table.name}
            </h2>
          </div>

          <div className="flex items-center gap-2">
            {!isPreviewMode && (
              <button
                type="button"
                onClick={onRefreshMenu}
                disabled={isMenuLoading}
                className="rounded-lg border border-line-subtle bg-surface-muted px-3 py-1.5 text-xs font-semibold text-ink-primary hover:opacity-90 disabled:opacity-60"
              >
                {isMenuLoading ? "Syncing..." : "Refresh Menu"}
              </button>
            )}
            <button
              type="button"
              onClick={onClose}
              disabled={isSubmitting}
              aria-label="Close order drawer"
              className="rounded-lg border border-line-subtle bg-surface-muted px-3 py-1.5 text-xs font-semibold text-ink-primary hover:opacity-90 disabled:opacity-60"
            >
              Close
            </button>
          </div>
        </div>

        <div className="overscroll-contain-y grid flex-1 overflow-y-auto md:grid-cols-[minmax(0,1.15fr)_minmax(0,0.85fr)]">
          <div className="flex flex-col border-b border-line-subtle p-4 md:border-b-0 md:border-r">
            <div className="space-y-3">
              <div className="flex items-center gap-2">
                <label htmlFor="waiter-menu-search" className="sr-only">
                  Search menu items
                </label>
                <input
                  id="waiter-menu-search"
                  type="search"
                  value={searchQuery}
                  onChange={(e) => setSearchQuery(e.target.value)}
                  placeholder="Search dish or category..."
                  className="w-full rounded-lg border border-line-subtle bg-surface-base px-3 py-2 text-xs text-ink-primary placeholder:text-ink-secondary focus:border-brand-primary focus:outline-none"
                />
              </div>

              <div
                role="tablist"
                aria-label="Menu categories"
                className="flex flex-wrap items-center gap-1.5"
              >
                {categories.map((category) => {
                  const isActive = category === selectedCategory;
                  return (
                    <button
                      key={category}
                      type="button"
                      role="tab"
                      aria-selected={isActive}
                      onClick={() => setSelectedCategory(category)}
                      className={`min-h-[34px] rounded-full border px-3 py-1 text-xs font-semibold transition-colors ${
                        isActive
                          ? "border-brand-primary bg-brand-primary text-brand-contrast"
                          : "border-line-subtle bg-surface-muted text-ink-secondary hover:text-ink-primary"
                      }`}
                    >
                      {category}
                    </button>
                  );
                })}
              </div>
            </div>

            {cartFeedback && (
              <div
                role="alert"
                className="mt-3 rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-xs font-semibold text-amber-950 dark:border-amber-700 dark:bg-amber-950/60 dark:text-amber-100"
              >
                {cartFeedback}
              </div>
            )}

            <div className="mt-4 flex-1">
              {isMenuLoading && menuItems.length === 0 ? (
                <p className="py-8 text-center text-xs text-ink-secondary">
                  Loading live tenant menu &amp; stock levels...
                </p>
              ) : menuError ? (
                <ErrorState
                  title="Unable to load menu"
                  message={menuError}
                  onRetry={onRefreshMenu}
                />
              ) : visibleMenu.length === 0 ? (
                <EmptyState
                  title="No dishes match your filter"
                  description="Clear the category filter or search query to browse all menu items."
                />
              ) : (
                <div className="grid gap-2.5 sm:grid-cols-2">
                  {visibleMenu.map((item) => {
                    const soldOut = isWaiterMenuItemSoldOut(item);
                    const inCartQty = lineQuantityMap.get(item.id) ?? 0;

                    return (
                      <div
                        key={item.id}
                        data-menu-item-id={item.id}
                        data-sold-out={soldOut ? "true" : "false"}
                        className={`flex flex-col justify-between rounded-xl border p-3 transition-colors ${
                          soldOut
                            ? "border-line-subtle bg-surface-muted/60 opacity-75"
                            : "border-line-subtle bg-surface-base"
                        }`}
                      >
                        <div>
                          <div className="flex items-start justify-between gap-2">
                            <p className="text-sm font-bold leading-snug text-ink-primary">
                              {item.name}
                            </p>
                            <span className="shrink-0 font-mono text-xs font-bold text-ink-primary">
                              {formatTableCurrency(item.price, item.currency)}
                            </span>
                          </div>
                          {item.description && (
                            <p className="mt-1 line-clamp-2 text-[11px] text-ink-secondary">
                              {item.description}
                            </p>
                          )}
                        </div>

                        <div className="mt-3 flex items-center justify-between gap-2">
                          {soldOut ? (
                            <span className="text-[11px] font-semibold text-red-700 dark:text-red-300">
                              {WAITER_SOLD_OUT_MESSAGE}
                            </span>
                          ) : (
                            <span className="text-[11px] text-ink-secondary">
                              Stock: {item.stock_qty}
                              {inCartQty > 0 ? ` · In cart: ${inCartQty}` : ""}
                            </span>
                          )}

                          <button
                            type="button"
                            disabled={soldOut}
                            onClick={() => onAddMenuItem(item)}
                            className={`min-h-[36px] shrink-0 rounded-lg px-3 py-1.5 text-xs font-semibold transition-colors ${
                              soldOut
                                ? "cursor-not-allowed border border-line-subtle bg-surface-muted text-ink-secondary"
                                : "bg-brand-primary text-brand-contrast hover:opacity-95"
                            }`}
                          >
                            {soldOut ? "Sold Out" : "Add"}
                          </button>
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          </div>

          <div className="flex flex-col justify-between bg-surface-muted/40 p-4">
            <div className="space-y-3">
              <div className="flex items-center justify-between gap-2">
                <div>
                  <h3 className="text-sm font-bold text-ink-primary">
                    Table Order Cart
                  </h3>
                  <p className="text-[11px] text-ink-secondary">
                    {cartSummary.itemCount} unit(s) · {cartSummary.lineCount}{" "}
                    line(s)
                  </p>
                </div>

                {cartSession.items.length > 0 && (
                  <button
                    type="button"
                    disabled={isSubmitting}
                    onClick={onClearCart}
                    className="rounded-md border border-line-subtle bg-surface-elevated px-2.5 py-1 text-xs font-semibold text-ink-secondary hover:text-ink-primary disabled:opacity-60"
                  >
                    Clear
                  </button>
                )}
              </div>

              {soldOutConflicts.length > 0 && (
                <div
                  role="alert"
                  className="rounded-lg border border-red-300 bg-red-50 px-3 py-2 text-xs font-semibold text-red-900 dark:border-red-700 dark:bg-red-950/60 dark:text-red-100"
                >
                  {WAITER_SOLD_OUT_MESSAGE}:{" "}
                  {soldOutConflicts.map((c) => c.name).join(", ")}. Adjust or
                  remove before sending.
                </div>
              )}

              {submitError && (
                <div
                  role="alert"
                  className="rounded-lg border border-red-300 bg-red-50 px-3 py-2 text-xs font-semibold text-red-900 dark:border-red-700 dark:bg-red-950/60 dark:text-red-100"
                >
                  {submitError}
                </div>
              )}

              {cartSession.items.length === 0 ? (
                <EmptyState
                  title="Cart is empty"
                  description="Tap Add next to available dishes to assemble the table order."
                />
              ) : (
                <ul className="max-h-80 space-y-2.5 overflow-y-auto pr-1">
                  {cartSession.items.map((line) => {
                    const hasConflict = conflictIds.has(line.menu_item_id);
                    return (
                      <li
                        key={line.menu_item_id}
                        className={`rounded-xl border bg-surface-elevated p-3 text-xs ${
                          hasConflict
                            ? "border-red-400 dark:border-red-700"
                            : "border-line-subtle"
                        }`}
                      >
                        <div className="flex items-start justify-between gap-2">
                          <div className="min-w-0">
                            <p className="truncate font-bold text-ink-primary">
                              {line.name}
                            </p>
                            <p className="font-mono text-[11px] text-ink-secondary">
                              {formatTableCurrency(
                                line.price,
                                cartSummary.currency,
                              )}{" "}
                              each
                            </p>
                          </div>
                          <button
                            type="button"
                            disabled={isSubmitting}
                            onClick={() => onRemoveItem(line.menu_item_id)}
                            aria-label={`Remove ${line.name}`}
                            className="rounded px-1.5 py-0.5 text-[11px] font-semibold text-ink-secondary hover:bg-surface-muted hover:text-ink-primary"
                          >
                            Remove
                          </button>
                        </div>

                        <div className="mt-2.5 flex items-center justify-between gap-2">
                          <div className="inline-flex items-center gap-1 rounded-lg border border-line-subtle bg-surface-muted p-0.5">
                            <button
                              type="button"
                              disabled={isSubmitting}
                              onClick={() =>
                                onUpdateQuantity(
                                  line.menu_item_id,
                                  line.quantity - 1,
                                )
                              }
                              aria-label={`Decrease ${line.name}`}
                              className="h-9 w-9 rounded-md text-sm font-bold hover:bg-surface-elevated"
                            >
                              -
                            </button>
                            <span className="w-7 text-center font-mono text-xs font-bold">
                              {line.quantity}
                            </span>
                            <button
                              type="button"
                              disabled={isSubmitting}
                              onClick={() =>
                                onUpdateQuantity(
                                  line.menu_item_id,
                                  line.quantity + 1,
                                )
                              }
                              aria-label={`Increase ${line.name}`}
                              className="h-9 w-9 rounded-md text-sm font-bold hover:bg-surface-elevated"
                            >
                              +
                            </button>
                          </div>
                        </div>

                        <div className="mt-2">
                          <label
                            htmlFor={`note-${line.menu_item_id}`}
                            className="sr-only"
                          >
                            Kitchen notes for {line.name}
                          </label>
                          <input
                            id={`note-${line.menu_item_id}`}
                            type="text"
                            maxLength={250}
                            disabled={isSubmitting}
                            value={line.notes}
                            onChange={(e) =>
                              onUpdateNotes(line.menu_item_id, e.target.value)
                            }
                            placeholder="Kitchen note (e.g. no onion, extra spicy)..."
                            className="w-full rounded-md border border-line-subtle bg-surface-base px-2.5 py-1.5 text-[11px] text-ink-primary placeholder:text-ink-secondary focus:border-brand-primary focus:outline-none"
                          />
                        </div>
                      </li>
                    );
                  })}
                </ul>
              )}
            </div>

            <div className="mt-4 space-y-3 border-t border-line-subtle pt-4 pb-safe">
              <div className="flex items-center justify-between text-sm font-bold">
                <span>Subtotal</span>
                <span className="font-mono">
                  {formatTableCurrency(
                    cartSummary.subtotal,
                    cartSummary.currency,
                  )}
                </span>
              </div>

              <button
                type="button"
                disabled={!canConfirm}
                onClick={onSubmitOrder}
                className="min-h-[44px] w-full rounded-xl bg-brand-primary px-4 py-2.5 text-sm font-bold text-brand-contrast transition-opacity hover:opacity-95 disabled:cursor-not-allowed disabled:opacity-50"
              >
                {isSubmitting ? "Sending to kitchen..." : "Confirm Order"}
              </button>

              <p className="truncate font-mono text-[10px] text-ink-secondary">
                Idempotency-Key: {cartSession.idempotencyKey}
              </p>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}
