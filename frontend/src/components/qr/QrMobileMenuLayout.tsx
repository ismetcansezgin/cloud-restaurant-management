import { useEffect, useMemo, useState } from "react";
import {
  Badge,
  EmptyState,
  ErrorState,
  LoadingState,
} from "@/components/ui";
import {
  QR_CATEGORY_ALL,
  QR_SOLD_OUT_MESSAGE,
  computeQrCartSummary,
  extractQrMenuCategories,
  filterQrMenuItems,
  formatQrPrice,
  type QrCartItem,
  type QrFriendlyError,
  type QrTrackedOrder,
} from "@/lib/qrCart";
import type { QrMenuItemDto, QrMenuResponse } from "@/types/api";
import { QrCartDrawer } from "./QrCartDrawer";
import { QrInvalidTokenView } from "./QrInvalidTokenView";
import { QrOrderStatusPanel } from "./QrOrderStatusPanel";

export interface QrMobileMenuLayoutProps {
  menu: QrMenuResponse | null;
  cart: readonly QrCartItem[];
  isLoading?: boolean;
  error?: string | null;
  friendlyError?: QrFriendlyError | null;
  onRetry?: () => void;
  onRefreshMenu?: () => void;
  isRefreshingMenu?: boolean;
  onAddItem: (item: QrMenuItemDto) => void;
  onUpdateQuantity: (menuItemId: string, nextQuantity: number) => void;
  onUpdateNotes: (menuItemId: string, notes: string) => void;
  onRemoveItem: (menuItemId: string) => void;
  onClearCart: () => void;
  onConfirmOrder: () => void;
  isSubmittingOrder?: boolean;
  submitError?: string | null;
  confirmationMessage?: string | null;
  onDismissConfirmation?: () => void;
  trackedOrders?: readonly QrTrackedOrder[];
  isPollingStatus?: boolean;
  isRefreshingStatus?: boolean;
  onRefreshOrderStatus?: () => void;
  isDemoMode?: boolean;
  tokenLabel?: string | null;
  className?: string;
}

/**
 * Mobile-first Customer QR menu layout paired with a responsive Cart drawer (`FR-4`, `NFR-12`).
 */
export function QrMobileMenuLayout({
  menu,
  cart,
  isLoading = false,
  error = null,
  friendlyError = null,
  onRetry,
  onRefreshMenu,
  isRefreshingMenu = false,
  onAddItem,
  onUpdateQuantity,
  onUpdateNotes,
  onRemoveItem,
  onClearCart,
  onConfirmOrder,
  isSubmittingOrder = false,
  submitError = null,
  confirmationMessage = null,
  onDismissConfirmation,
  trackedOrders = [],
  isPollingStatus = false,
  isRefreshingStatus = false,
  onRefreshOrderStatus,
  isDemoMode = false,
  tokenLabel = null,
  className = "",
}: QrMobileMenuLayoutProps) {
  const [selectedCategory, setSelectedCategory] =
    useState<string>(QR_CATEGORY_ALL);
  const [searchQuery, setSearchQuery] = useState("");
  const [hideSoldOut, setHideSoldOut] = useState(false);
  const [isDrawerOpen, setIsDrawerOpen] = useState(false);

  useEffect(() => {
    if (confirmationMessage) {
      setIsDrawerOpen(false);
    }
  }, [confirmationMessage]);

  const categories = useMemo(
    () => (menu ? extractQrMenuCategories(menu.items) : [QR_CATEGORY_ALL]),
    [menu],
  );

  const visibleItems = useMemo(() => {
    if (!menu) return [];
    return filterQrMenuItems(menu.items, {
      category: selectedCategory,
      search: searchQuery,
      hideSoldOut,
    });
  }, [menu, selectedCategory, searchQuery, hideSoldOut]);

  const cartQtyById = useMemo(() => {
    const map = new Map<string, number>();
    for (const line of cart) {
      map.set(line.menu_item_id, line.quantity);
    }
    return map;
  }, [cart]);

  if (isLoading) {
    return <LoadingState label="Loading table menu..." className={className} />;
  }

  if (friendlyError) {
    return (
      <QrInvalidTokenView
        error={friendlyError}
        onRetry={onRetry}
        className={className}
      />
    );
  }

  if (error) {
    return (
      <ErrorState
        title="Unable to load table menu"
        message={error}
        onRetry={onRetry}
        className={className}
      />
    );
  }

  if (!menu) {
    return (
      <EmptyState
        title="Menu unavailable"
        description="Please ask your waiter for a fresh table QR code."
        className={className}
      />
    );
  }

  const cartSummary = computeQrCartSummary(cart, menu.currency);

  return (
    <div className={`min-w-0 overflow-x-clip space-y-4 pb-28 ${className}`}>
      {/* Restaurant & Table Header Card */}
      <section className="rounded-2xl border border-line-subtle bg-surface-elevated p-4 shadow-sm sm:p-5">
        <div className="flex flex-wrap items-start justify-between gap-2">
          <div className="min-w-0">
            <p className="text-[11px] font-semibold uppercase tracking-wider text-brand-primary">
              Customer QR Self-Ordering
            </p>
            <h1 className="mt-0.5 break-words text-xl font-bold tracking-tight text-ink-primary">
              {menu.tenant_name}
            </h1>
            <p className="mt-0.5 break-words text-xs text-ink-secondary">
              {menu.table_name} (Table #{menu.table_number}) · Currency:{" "}
              {menu.currency}
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-1.5">
            <Badge variant="brand" size="sm">
              Zero-Login QR Menu
            </Badge>
            {isDemoMode && (
              <Badge variant="warning" size="sm">
                Demo Preview
              </Badge>
            )}
            {tokenLabel && (
              <span className="max-w-[160px] truncate rounded-full border border-line-subtle bg-surface-muted px-2 py-0.5 text-[11px] font-semibold text-ink-secondary">
                Token: {tokenLabel}
              </span>
            )}
            {onRefreshMenu && (
              <button
                type="button"
                onClick={onRefreshMenu}
                disabled={isRefreshingMenu}
                className="rounded-lg border border-line-subtle bg-surface-muted px-2.5 py-1 text-[11px] font-semibold text-ink-primary hover:bg-surface-base disabled:opacity-60"
              >
                {isRefreshingMenu ? "Refreshing..." : "Refresh Menu"}
              </button>
            )}
          </div>
        </div>
      </section>

      {/* Order Confirmation Banner */}
      {confirmationMessage && (
        <div
          role="status"
          className="flex items-start justify-between gap-3 rounded-xl border border-emerald-300 bg-emerald-50 px-4 py-3 text-xs font-medium text-emerald-950 dark:border-emerald-700/80 dark:bg-emerald-950/60 dark:text-emerald-100"
        >
          <div>
            <p className="font-bold">{confirmationMessage}</p>
            <p className="mt-0.5 opacity-85">
              Kitchen Display System and waiter table monitors have been
              updated.
            </p>
          </div>
          {onDismissConfirmation && (
            <button
              type="button"
              onClick={onDismissConfirmation}
              className="rounded px-2 py-0.5 text-xs font-semibold hover:bg-emerald-200/50 dark:hover:bg-emerald-800/50"
              aria-label="Dismiss order confirmation"
            >
              Dismiss
            </button>
          )}
        </div>
      )}

      {/* Live Customer Order Status Tracker */}
      <QrOrderStatusPanel
        orders={trackedOrders}
        isPolling={isPollingStatus}
        isRefreshing={isRefreshingStatus}
        onRefresh={onRefreshOrderStatus}
      />

      {/* Search & Category Filter Bar */}
      <section className="sticky top-[61px] z-10 space-y-2.5 rounded-2xl border border-line-subtle bg-surface-elevated/95 p-3 shadow-sm backdrop-blur">
        <div className="flex flex-wrap items-center gap-2">
          <label htmlFor="qr-menu-search" className="sr-only">
            Search menu items
          </label>
          <input
            id="qr-menu-search"
            type="search"
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            placeholder="Search dishes, drinks..."
            className="min-w-0 flex-1 rounded-xl border border-line-subtle bg-surface-base px-3 py-2 text-xs text-ink-primary placeholder:text-ink-secondary focus:border-brand-primary focus:outline-none"
          />
          <button
            type="button"
            onClick={() => setHideSoldOut((prev) => !prev)}
            aria-pressed={hideSoldOut}
            className={`rounded-xl border px-3 py-2 text-xs font-semibold transition-colors ${
              hideSoldOut
                ? "border-brand-primary bg-brand-primary text-brand-contrast"
                : "border-line-subtle bg-surface-muted text-ink-secondary hover:text-ink-primary"
            }`}
          >
            {hideSoldOut ? "Hiding sold out" : "Hide sold out"}
          </button>
        </div>

        <div
          role="tablist"
          aria-label="Menu categories"
          className="scrollbar-thin-x flex gap-1.5 overflow-x-auto pb-1"
        >
          {categories.map((category) => {
            const active = selectedCategory === category;
            return (
              <button
                key={category}
                type="button"
                role="tab"
                aria-selected={active}
                onClick={() => setSelectedCategory(category)}
                className={`shrink-0 rounded-full border px-3 py-1.5 text-xs font-semibold transition-colors ${
                  active
                    ? "border-brand-primary bg-brand-primary text-brand-contrast"
                    : "border-line-subtle bg-surface-muted text-ink-secondary hover:text-ink-primary"
                }`}
              >
                {category}
              </button>
            );
          })}
        </div>
      </section>

      {/* Menu Items List */}
      {visibleItems.length === 0 ? (
        <EmptyState
          title="No dishes match your filter"
          description="Try selecting All categories or clearing the search box."
          action={
            <button
              type="button"
              onClick={() => {
                setSelectedCategory(QR_CATEGORY_ALL);
                setSearchQuery("");
                setHideSoldOut(false);
              }}
              className="rounded-lg border border-line-subtle bg-surface-elevated px-3 py-1.5 text-xs font-semibold text-ink-primary hover:bg-surface-muted"
            >
              Show all items
            </button>
          }
        />
      ) : (
        <div className="space-y-3" role="list" aria-label="Menu items">
          {visibleItems.map((item) => {
            const inCartQty = cartQtyById.get(item.id) ?? 0;

            return (
              <article
                key={item.id}
                role="listitem"
                data-menu-item-id={item.id}
                data-sold-out={String(item.is_sold_out)}
                className={`rounded-2xl border p-4 shadow-sm transition-opacity ${
                  item.is_sold_out
                    ? "border-line-subtle bg-surface-muted/70 opacity-85"
                    : "border-line-subtle bg-surface-elevated"
                }`}
              >
                <div className="flex items-start justify-between gap-3">
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <h2 className="break-words text-sm font-bold text-ink-primary sm:text-base">
                        {item.name}
                      </h2>
                      <Badge variant="neutral" size="sm">
                        {item.category}
                      </Badge>
                      {item.is_sold_out && (
                        <Badge variant="danger" size="sm">
                          Sold Out
                        </Badge>
                      )}
                    </div>

                    {item.description && (
                      <p className="mt-1 break-words text-xs leading-relaxed text-ink-secondary">
                        {item.description}
                      </p>
                    )}

                    <p className="mt-2 font-mono text-sm font-bold text-ink-primary">
                      {formatQrPrice(item.price, menu.currency)}
                    </p>

                    {item.is_sold_out && (
                      <p className="mt-1 text-xs font-medium text-red-700 dark:text-red-300">
                        {QR_SOLD_OUT_MESSAGE}
                      </p>
                    )}
                  </div>

                  <div className="shrink-0 self-center">
                    {item.is_sold_out ? (
                      <button
                        type="button"
                        disabled
                        className="min-h-[36px] cursor-not-allowed rounded-xl border border-line-subtle bg-surface-muted px-3 py-1.5 text-xs font-semibold text-ink-secondary opacity-70"
                      >
                        Sold Out
                      </button>
                    ) : inCartQty > 0 ? (
                      <div className="inline-flex items-center rounded-xl border border-brand-primary/40 bg-surface-muted">
                        <button
                          type="button"
                          onClick={() =>
                            onUpdateQuantity(item.id, inCartQty - 1)
                          }
                          aria-label={`Decrease quantity of ${item.name}`}
                          className="flex min-h-[36px] min-w-[36px] items-center justify-center text-sm font-bold text-ink-primary hover:bg-surface-elevated"
                        >
                          −
                        </button>
                        <span className="min-w-[1.75rem] text-center font-mono text-xs font-bold text-ink-primary">
                          {inCartQty}
                        </span>
                        <button
                          type="button"
                          onClick={() => onAddItem(item)}
                          aria-label={`Add one more ${item.name}`}
                          className="flex min-h-[36px] min-w-[36px] items-center justify-center text-sm font-bold text-ink-primary hover:bg-surface-elevated"
                        >
                          +
                        </button>
                      </div>
                    ) : (
                      <button
                        type="button"
                        onClick={() => onAddItem(item)}
                        className="min-h-[36px] rounded-xl bg-brand-primary px-3.5 py-2 text-xs font-bold text-brand-contrast hover:opacity-95"
                      >
                        + Add
                      </button>
                    )}
                  </div>
                </div>
              </article>
            );
          })}
        </div>
      )}

      {/* Sticky Bottom Cart Summary Bar */}
      <div className="fixed inset-x-0 bottom-0 z-30 border-t border-line-subtle bg-surface-elevated/95 px-4 pt-3 pb-safe shadow-lg backdrop-blur">
        <div className="mx-auto flex max-w-2xl items-center justify-between gap-3">
          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <Badge variant="brand" size="sm">
                {cartSummary.itemCount} item
                {cartSummary.itemCount === 1 ? "" : "s"}
              </Badge>
              <span className="font-mono text-sm font-bold text-ink-primary">
                {formatQrPrice(cartSummary.subtotal, cartSummary.currency)}
              </span>
            </div>
            <p className="mt-0.5 truncate text-[11px] text-ink-secondary">
              {cartSummary.itemCount === 0
                ? "Select dishes above to build your order"
                : `${menu.table_name} · Tap View Cart to add kitchen notes`}
            </p>
          </div>

          <button
            type="button"
            onClick={() => setIsDrawerOpen(true)}
            className="min-h-[44px] shrink-0 rounded-xl bg-brand-primary px-4 py-2.5 text-xs font-bold text-brand-contrast shadow-sm hover:opacity-95 sm:text-sm"
          >
            View Cart
          </button>
        </div>
      </div>

      <QrCartDrawer
        open={isDrawerOpen}
        onClose={() => setIsDrawerOpen(false)}
        tableName={menu.table_name}
        currency={menu.currency}
        items={cart}
        onUpdateQuantity={onUpdateQuantity}
        onUpdateNotes={onUpdateNotes}
        onRemoveItem={onRemoveItem}
        onClearCart={onClearCart}
        onConfirmOrder={onConfirmOrder}
        isSubmitting={isSubmittingOrder}
        submitError={submitError}
      />
    </div>
  );
}
