import { useEffect, useMemo, useRef, useState } from "react";
import { Badge, EmptyState, ErrorState, LoadingState } from "@/components/ui";
import {
  LOW_STOCK_THRESHOLD,
  MANAGER_MENU_CATEGORY_ALL,
  computeManagerMenuSummary,
  extractMenuCategories,
  filterManagerMenuItems,
  formatManagerMoney,
  type ManagerStockFilter,
} from "@/lib/managerDashboard";
import type {
  CreateMenuItemRequest,
  MenuItemDto,
  UpdateMenuItemRequest,
} from "@/types/api";

export interface ManagerMenuStockTabProps {
  items: readonly MenuItemDto[];
  isLoading: boolean;
  error: string | null;
  updatingIds: ReadonlySet<string>;
  onRetry: () => void;
  onCreateItem: (payload: CreateMenuItemRequest) => Promise<boolean>;
  onUpdateItem: (
    itemId: string,
    payload: UpdateMenuItemRequest,
  ) => Promise<boolean>;
  onToggleAvailability: (item: MenuItemDto) => Promise<void>;
  onUpdateStock: (
    item: MenuItemDto,
    stockQty: number,
    reason?: string,
  ) => Promise<boolean>;
}

/**
 * Tab 1 — Menu & Stock management (`FR-7`, `FR-6`, `US-5`).
 * Supports adding/editing/toggling items and instant stock adjustments.
 */
export function ManagerMenuStockTab({
  items,
  isLoading,
  error,
  updatingIds,
  onRetry,
  onCreateItem,
  onUpdateItem,
  onToggleAvailability,
  onUpdateStock,
}: ManagerMenuStockTabProps) {
  const [category, setCategory] = useState(MANAGER_MENU_CATEGORY_ALL);
  const [search, setSearch] = useState("");
  const [stockFilter, setStockFilter] = useState<ManagerStockFilter>("all");
  const [isFormOpen, setIsFormOpen] = useState(false);
  const [editingItem, setEditingItem] = useState<MenuItemDto | null>(null);
  const [isSavingForm, setIsSavingForm] = useState(false);

  // Add / edit form state.
  const [formName, setFormName] = useState("");
  const [formCategory, setFormCategory] = useState("");
  const [formDescription, setFormDescription] = useState("");
  const [formPrice, setFormPrice] = useState("");
  const [formStockQty, setFormStockQty] = useState("10");
  const [formAvailable, setFormAvailable] = useState(true);
  const [formError, setFormError] = useState<string | null>(null);

  // Inline stock input drafts keyed by item ID.
  const [stockDrafts, setStockDrafts] = useState<Record<string, string>>({});
  const prevServerStockRef = useRef<Record<string, number>>({});
  const prevUpdatingIdsRef = useRef<Set<string>>(new Set());

  useEffect(() => {
    const prevServerStock = prevServerStockRef.current;
    const prevUpdatingIds = prevUpdatingIdsRef.current;
    setStockDrafts((prev) => {
      const next: Record<string, string> = {};
      for (const item of items) {
        const isUpdating = updatingIds.has(item.id);
        const justFinishedSaving = prevUpdatingIds.has(item.id) && !isUpdating;
        const prevDraft = prev[item.id];
        const prevQty = prevServerStock[item.id];
        const hasUnsavedDraft =
          prevDraft !== undefined &&
          prevQty !== undefined &&
          prevDraft !== String(prevQty) &&
          item.stock_qty === prevQty &&
          !justFinishedSaving;
        next[item.id] =
          prevDraft !== undefined && (isUpdating || hasUnsavedDraft)
            ? prevDraft
            : String(item.stock_qty);
      }
      return next;
    });
    const nextServerStock: Record<string, number> = {};
    for (const item of items) {
      nextServerStock[item.id] = item.stock_qty;
    }
    prevServerStockRef.current = nextServerStock;
    prevUpdatingIdsRef.current = new Set(updatingIds);
  }, [items, updatingIds]);

  const categories = useMemo(() => extractMenuCategories(items), [items]);
  const summary = useMemo(() => computeManagerMenuSummary(items), [items]);
  const visibleItems = useMemo(
    () =>
      filterManagerMenuItems(items, {
        category,
        search,
        stockFilter,
      }),
    [items, category, search, stockFilter],
  );

  const openCreateForm = () => {
    setEditingItem(null);
    setFormName("");
    setFormCategory("");
    setFormDescription("");
    setFormPrice("");
    setFormStockQty("10");
    setFormAvailable(true);
    setFormError(null);
    setIsFormOpen(true);
  };

  const openEditForm = (item: MenuItemDto) => {
    setEditingItem(item);
    setFormName(item.name);
    setFormCategory(item.category);
    setFormDescription(item.description ?? "");
    setFormPrice(item.price);
    setFormStockQty(String(item.stock_qty));
    setFormAvailable(item.is_available);
    setFormError(null);
    setIsFormOpen(true);
  };

  const closeForm = () => {
    setIsFormOpen(false);
    setEditingItem(null);
    setFormError(null);
  };

  const handleSubmitForm = async (event: React.FormEvent) => {
    event.preventDefault();
    const trimmedName = formName.trim();
    const trimmedCat = formCategory.trim();
    const priceNum = Number.parseFloat(formPrice);
    const stockNum = Number.parseInt(formStockQty, 10);

    if (!trimmedName || !trimmedCat) {
      setFormError("Item name and category are required.");
      return;
    }
    if (!Number.isFinite(priceNum) || priceNum <= 0) {
      setFormError("Price must be a positive number.");
      return;
    }
    if (!editingItem && (!Number.isFinite(stockNum) || stockNum < 0)) {
      setFormError("Stock quantity must be 0 or greater.");
      return;
    }

    setFormError(null);
    setIsSavingForm(true);
    try {
      const ok = editingItem
        ? await onUpdateItem(editingItem.id, {
            name: trimmedName,
            category: trimmedCat,
            description: formDescription.trim() || null,
            price: priceNum.toFixed(2),
            is_available: formAvailable,
          })
        : await onCreateItem({
            name: trimmedName,
            category: trimmedCat,
            description: formDescription.trim() || null,
            price: priceNum.toFixed(2),
            stock_qty: stockNum,
            is_available: formAvailable,
          });
      if (ok) {
        closeForm();
      }
    } finally {
      setIsSavingForm(false);
    }
  };

  const handleStockSave = async (item: MenuItemDto, explicitQty?: number) => {
    const raw =
      explicitQty !== undefined
        ? String(explicitQty)
        : (stockDrafts[item.id] ?? String(item.stock_qty));
    const parsed = Number.parseInt(raw, 10);
    if (!Number.isFinite(parsed) || parsed < 0) return;
    await onUpdateStock(item, parsed);
  };

  if (isLoading && items.length === 0) {
    return <LoadingState label="Loading menu and stock catalog..." />;
  }

  if (error && items.length === 0) {
    return (
      <ErrorState
        title="Could not load menu catalog"
        message={error}
        onRetry={onRetry}
      />
    );
  }

  return (
    <div className="space-y-4">
      {/* KPI Summary & Add Trigger */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-2">
          <Badge variant="brand" size="sm">
            Total: {summary.total}
          </Badge>
          <Badge variant="success" size="sm">
            Available: {summary.available}
          </Badge>
          <Badge variant="warning" size="sm">
            Low Stock (&le;{LOW_STOCK_THRESHOLD}): {summary.lowStock}
          </Badge>
          <Badge variant="danger" size="sm">
            Sold Out: {summary.soldOut}
          </Badge>
        </div>

        <button
          type="button"
          onClick={openCreateForm}
          className="rounded-lg bg-brand-primary px-3.5 py-2 text-xs font-bold text-brand-contrast hover:opacity-95"
        >
          + Add Menu Item
        </button>
      </div>

      {/* Add / Edit Inline Form */}
      {isFormOpen && (
        <form
          data-testid="manager-menu-form"
          onSubmit={(e) => void handleSubmitForm(e)}
          className="space-y-3 rounded-xl border border-brand-primary/40 bg-surface-muted/60 p-4"
        >
          <div className="flex items-center justify-between gap-2">
            <h3 className="text-sm font-bold text-ink-primary">
              {editingItem ? `Edit: ${editingItem.name}` : "New Menu Item"}
            </h3>
            <button
              type="button"
              onClick={closeForm}
              className="rounded-md px-2 py-1 text-xs font-semibold text-ink-secondary hover:text-ink-primary"
            >
              Cancel
            </button>
          </div>

          {formError && (
            <p className="text-xs font-semibold text-red-700 dark:text-red-300">
              {formError}
            </p>
          )}

          <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
            <label className="space-y-1 text-xs">
              <span className="font-semibold text-ink-secondary">Name *</span>
              <input
                type="text"
                value={formName}
                onChange={(e) => setFormName(e.target.value)}
                placeholder="e.g. Lahmacun"
                className="w-full rounded-lg border border-line-subtle bg-surface-elevated px-3 py-2 text-xs text-ink-primary focus:border-brand-primary focus:outline-none"
              />
            </label>
            <label className="space-y-1 text-xs">
              <span className="font-semibold text-ink-secondary">
                Category *
              </span>
              <input
                type="text"
                value={formCategory}
                onChange={(e) => setFormCategory(e.target.value)}
                placeholder="e.g. Main Course"
                className="w-full rounded-lg border border-line-subtle bg-surface-elevated px-3 py-2 text-xs text-ink-primary focus:border-brand-primary focus:outline-none"
              />
            </label>
            <label className="space-y-1 text-xs">
              <span className="font-semibold text-ink-secondary">Price *</span>
              <input
                type="number"
                step="0.01"
                min="0.01"
                value={formPrice}
                onChange={(e) => setFormPrice(e.target.value)}
                placeholder="120.00"
                className="w-full rounded-lg border border-line-subtle bg-surface-elevated px-3 py-2 font-mono text-xs text-ink-primary focus:border-brand-primary focus:outline-none"
              />
            </label>
            {!editingItem && (
              <label className="space-y-1 text-xs">
                <span className="font-semibold text-ink-secondary">
                  Initial Stock *
                </span>
                <input
                  type="number"
                  min="0"
                  value={formStockQty}
                  onChange={(e) => setFormStockQty(e.target.value)}
                  className="w-full rounded-lg border border-line-subtle bg-surface-elevated px-3 py-2 font-mono text-xs text-ink-primary focus:border-brand-primary focus:outline-none"
                />
              </label>
            )}
          </div>

          <label className="block space-y-1 text-xs">
            <span className="font-semibold text-ink-secondary">
              Description
            </span>
            <input
              type="text"
              value={formDescription}
              onChange={(e) => setFormDescription(e.target.value)}
              placeholder="Short guest-facing description..."
              className="w-full rounded-lg border border-line-subtle bg-surface-elevated px-3 py-2 text-xs text-ink-primary focus:border-brand-primary focus:outline-none"
            />
          </label>

          <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
            <label className="inline-flex items-center gap-2 text-xs font-medium text-ink-primary">
              <input
                type="checkbox"
                checked={formAvailable}
                onChange={(e) => setFormAvailable(e.target.checked)}
                className="h-4 w-4 rounded border-line-subtle"
              />
              Available for ordering
            </label>

            <button
              type="submit"
              disabled={isSavingForm}
              className="rounded-lg bg-emerald-600 px-4 py-2 text-xs font-bold text-white hover:bg-emerald-700 disabled:opacity-60"
            >
              {isSavingForm
                ? "Saving..."
                : editingItem
                  ? "Save Changes"
                  : "Create Item"}
            </button>
          </div>
        </form>
      )}

      {/* Search & Filters */}
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-line-subtle bg-surface-muted/40 p-3">
        <div className="flex flex-wrap items-center gap-1.5">
          {categories.map((cat) => {
            const active = category === cat;
            return (
              <button
                key={cat}
                type="button"
                onClick={() => setCategory(cat)}
                className={`rounded-full border px-2.5 py-1 text-xs font-semibold transition-colors ${
                  active
                    ? "border-brand-primary bg-brand-primary text-brand-contrast"
                    : "border-line-subtle bg-surface-elevated text-ink-secondary hover:text-ink-primary"
                }`}
              >
                {cat}
              </button>
            );
          })}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <input
            type="search"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Search menu..."
            aria-label="Search menu items"
            className="w-44 rounded-lg border border-line-subtle bg-surface-elevated px-2.5 py-1.5 text-xs text-ink-primary focus:border-brand-primary focus:outline-none"
          />
          <select
            value={stockFilter}
            aria-label="Filter by stock level"
            onChange={(e) =>
              setStockFilter(e.target.value as ManagerStockFilter)
            }
            className="rounded-lg border border-line-subtle bg-surface-elevated px-2.5 py-1.5 text-xs text-ink-primary focus:border-brand-primary focus:outline-none"
          >
            <option value="all">All Stock</option>
            <option value="in_stock">In Stock</option>
            <option value="low_stock">Low Stock</option>
            <option value="sold_out">Sold Out</option>
          </select>
        </div>
      </div>

      {/* Menu Items List */}
      {visibleItems.length === 0 ? (
        <EmptyState
          title="No menu items match your filter"
          description="Try clearing your search query or add a new menu item above."
        />
      ) : (
        <div
          data-testid="manager-menu-list"
          className="grid gap-3 md:grid-cols-2"
        >
          {visibleItems.map((item) => {
            const busy = updatingIds.has(item.id);
            const draft = stockDrafts[item.id] ?? String(item.stock_qty);
            const isLow =
              !item.is_sold_out && item.stock_qty <= LOW_STOCK_THRESHOLD;

            return (
              <article
                key={item.id}
                data-menu-item-id={item.id}
                data-stock-qty={item.stock_qty}
                className="flex flex-col justify-between gap-3 rounded-xl border border-line-subtle bg-surface-base p-4"
              >
                <div className="space-y-1.5">
                  <div className="flex flex-wrap items-start justify-between gap-2">
                    <div className="min-w-0">
                      <h3 className="break-words text-sm font-bold text-ink-primary">
                        {item.name}
                      </h3>
                      <p className="text-[11px] text-ink-secondary">
                        {item.category}
                      </p>
                    </div>
                    <span className="shrink-0 font-mono text-sm font-bold text-ink-primary">
                      {formatManagerMoney(item.price, item.currency)}
                    </span>
                  </div>

                  {item.description && (
                    <p className="text-xs text-ink-secondary">
                      {item.description}
                    </p>
                  )}

                  <div className="flex flex-wrap items-center gap-1.5 pt-0.5">
                    {item.is_available ? (
                      <Badge variant="success" size="sm">
                        Enabled
                      </Badge>
                    ) : (
                      <Badge variant="neutral" size="sm">
                        Disabled
                      </Badge>
                    )}
                    {item.is_sold_out ? (
                      <Badge variant="danger" size="sm" dot>
                        Sold Out
                      </Badge>
                    ) : isLow ? (
                      <Badge variant="warning" size="sm" dot>
                        Low Stock ({item.stock_qty})
                      </Badge>
                    ) : (
                      <Badge variant="info" size="sm">
                        Stock: {item.stock_qty}
                      </Badge>
                    )}
                  </div>
                </div>

                {/* Instant Stock Editor & Actions */}
                <div className="flex flex-wrap items-center justify-between gap-2 border-t border-line-subtle pt-3">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <input
                      type="number"
                      min="0"
                      disabled={busy}
                      aria-label={`Stock quantity for ${item.name}`}
                      value={draft}
                      onChange={(e) =>
                        setStockDrafts((prev) => ({
                          ...prev,
                          [item.id]: e.target.value,
                        }))
                      }
                      className="w-16 rounded-md border border-line-subtle bg-surface-elevated px-2 py-1 font-mono text-xs text-ink-primary focus:border-brand-primary focus:outline-none disabled:opacity-60"
                    />
                    <button
                      type="button"
                      disabled={busy}
                      onClick={() => void handleStockSave(item)}
                      className="rounded-md bg-brand-primary px-2.5 py-1 text-[11px] font-bold text-brand-contrast hover:opacity-95 disabled:opacity-60"
                    >
                      Save Stock
                    </button>
                    <button
                      type="button"
                      disabled={busy}
                      onClick={() =>
                        void handleStockSave(item, item.stock_qty + 5)
                      }
                      className="rounded-md border border-line-subtle bg-surface-elevated px-2 py-1 text-[11px] font-semibold text-ink-primary hover:bg-surface-muted disabled:opacity-60"
                    >
                      +5
                    </button>
                    <button
                      type="button"
                      disabled={busy || item.stock_qty === 0}
                      onClick={() => void handleStockSave(item, 0)}
                      className="rounded-md border border-line-subtle bg-surface-elevated px-2 py-1 text-[11px] font-semibold text-red-700 hover:bg-red-50 disabled:opacity-50 dark:text-red-300 dark:hover:bg-red-950/40"
                    >
                      0
                    </button>
                  </div>

                  <div className="flex items-center gap-1.5">
                    <button
                      type="button"
                      disabled={busy}
                      onClick={() => openEditForm(item)}
                      className="rounded-md border border-line-subtle bg-surface-elevated px-2.5 py-1 text-[11px] font-semibold text-ink-primary hover:bg-surface-muted disabled:opacity-60"
                    >
                      Edit
                    </button>
                    <button
                      type="button"
                      disabled={busy}
                      onClick={() => void onToggleAvailability(item)}
                      className="rounded-md border border-line-subtle bg-surface-elevated px-2.5 py-1 text-[11px] font-semibold text-ink-secondary hover:text-ink-primary disabled:opacity-60"
                    >
                      {item.is_available ? "Disable" : "Enable"}
                    </button>
                  </div>
                </div>
              </article>
            );
          })}
        </div>
      )}
    </div>
  );
}
