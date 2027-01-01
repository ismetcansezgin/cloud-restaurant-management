import { useMemo, useState } from "react";
import { TableStatusBadge } from "@/components/TableStatusBadge";
import {
  Badge,
  EmptyState,
  ErrorState,
  TableGridSkeleton,
} from "@/components/ui";
import {
  TABLE_STATUS_META,
  TABLE_STATUS_ORDER,
  computeTableStatusSummary,
  filterTables,
  formatTableCurrency,
  sortTablesByNumber,
  type TablePlanItem,
  type TableStatusFilter,
} from "@/lib/tablePlan";
import type { TableStatus } from "@/types/api";

export interface TablePlanGridProps {
  tables: readonly TablePlanItem[];
  selectedTableId?: string | null;
  updatingTableId?: string | null;
  isLoading?: boolean;
  error?: string | null;
  onRetry?: () => void;
  onSelectTable?: (table: TablePlanItem) => void;
  onQuickStatusChange?: (table: TablePlanItem, nextStatus: TableStatus) => void;
  onTakeOrder?: (table: TablePlanItem) => void;
  statusFilter?: TableStatusFilter;
  onStatusFilterChange?: (filter: TableStatusFilter) => void;
  searchQuery?: string;
  onSearchQueryChange?: (query: string) => void;
  showToolbar?: boolean;
  skeletonCount?: number;
  emptyTitle?: string;
  emptyDescription?: string;
  className?: string;
}

/**
 * Waiter Tablet color-coded Table Plan visual grid (Green Empty, Blue Occupied, Yellow Awaiting Order).
 */
export function TablePlanGrid({
  tables,
  selectedTableId = null,
  updatingTableId = null,
  isLoading = false,
  error = null,
  onRetry,
  onSelectTable,
  onQuickStatusChange,
  onTakeOrder,
  statusFilter: controlledStatusFilter,
  onStatusFilterChange,
  searchQuery: controlledSearchQuery,
  onSearchQueryChange,
  showToolbar = true,
  skeletonCount = 12,
  emptyTitle = "No tables match the current filter",
  emptyDescription = "Try clearing the status filter or search term to view all floor plan tables.",
  className = "",
}: TablePlanGridProps) {
  const [uncontrolledFilter, setUncontrolledFilter] =
    useState<TableStatusFilter>("all");
  const [uncontrolledSearch, setUncontrolledSearch] = useState("");

  const activeFilter = controlledStatusFilter ?? uncontrolledFilter;
  const activeSearch = controlledSearchQuery ?? uncontrolledSearch;

  const setFilter = (nextFilter: TableStatusFilter) => {
    if (controlledStatusFilter === undefined) {
      setUncontrolledFilter(nextFilter);
    }
    onStatusFilterChange?.(nextFilter);
  };

  const setSearch = (nextSearch: string) => {
    if (controlledSearchQuery === undefined) {
      setUncontrolledSearch(nextSearch);
    }
    onSearchQueryChange?.(nextSearch);
  };

  const summary = useMemo(() => computeTableStatusSummary(tables), [tables]);

  const visibleTables = useMemo(
    () =>
      sortTablesByNumber(
        filterTables(tables, {
          statusFilter: activeFilter,
          search: activeSearch,
        }),
      ),
    [tables, activeFilter, activeSearch],
  );

  const hasActiveFilters =
    activeFilter !== "all" || activeSearch.trim().length > 0;

  return (
    <div className={`space-y-4 ${className}`}>
      {showToolbar && (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-line-subtle bg-surface-muted/60 p-3">
          <div
            role="group"
            aria-label="Filter tables by status"
            className="flex flex-wrap items-center gap-2"
          >
            <button
              type="button"
              onClick={() => setFilter("all")}
              aria-pressed={activeFilter === "all"}
              className={`inline-flex items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-semibold transition-colors ${
                activeFilter === "all"
                  ? "border-brand-primary bg-brand-primary text-brand-contrast"
                  : "border-line-subtle bg-surface-elevated text-ink-secondary hover:text-ink-primary"
              }`}
            >
              <span>All Tables</span>
              <span className="font-mono opacity-80">({summary.total})</span>
            </button>

            {(
              ["empty", "occupied", "awaiting_order"] as const satisfies readonly TableStatus[]
            ).map((status) => {
              const meta = TABLE_STATUS_META[status];
              const isActive = activeFilter === status;
              return (
                <button
                  key={status}
                  type="button"
                  onClick={() => setFilter(isActive ? "all" : status)}
                  aria-pressed={isActive}
                  className={`inline-flex items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-semibold transition-colors ${
                    isActive
                      ? "border-brand-primary bg-brand-primary text-brand-contrast"
                      : "border-line-subtle bg-surface-elevated text-ink-secondary hover:text-ink-primary"
                  }`}
                >
                  <span
                    aria-hidden="true"
                    className={`h-2 w-2 rounded-full ${meta.dotClass}`}
                  />
                  <span>{meta.label}</span>
                  <span className="font-mono opacity-80">
                    ({summary[status]})
                  </span>
                </button>
              );
            })}
          </div>

          <div className="flex w-full items-center gap-2 sm:w-auto">
            <label htmlFor="table-plan-search" className="sr-only">
              Search tables
            </label>
            <input
              id="table-plan-search"
              type="search"
              value={activeSearch}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="Search table # or name..."
              className="w-full rounded-lg border border-line-subtle bg-surface-base px-3 py-1.5 text-xs text-ink-primary placeholder:text-ink-secondary focus:border-brand-primary focus:outline-none sm:w-56"
            />
          </div>
        </div>
      )}

      {isLoading ? (
        <TableGridSkeleton count={skeletonCount} />
      ) : error ? (
        <ErrorState
          title="Unable to load floor plan"
          message={error}
          onRetry={onRetry}
        />
      ) : visibleTables.length === 0 ? (
        <EmptyState
          title={
            tables.length === 0 ? "No tables configured yet" : emptyTitle
          }
          description={
            tables.length === 0
              ? "Ask a manager to add restaurant tables before taking orders."
              : emptyDescription
          }
          action={
            hasActiveFilters ? (
              <button
                type="button"
                onClick={() => {
                  setFilter("all");
                  setSearch("");
                }}
                className="rounded-lg border border-line-subtle bg-surface-elevated px-3 py-1.5 text-xs font-semibold text-ink-primary hover:bg-surface-muted"
              >
                Reset filters
              </button>
            ) : undefined
          }
        />
      ) : (
        <div
          role="list"
          aria-label="Restaurant floor plan tables"
          className="grid grid-cols-2 gap-4 sm:grid-cols-3 lg:grid-cols-4"
        >
          {visibleTables.map((table) => {
            const meta = TABLE_STATUS_META[table.status];
            const isSelected = selectedTableId === table.id;
            const isUpdating = updatingTableId === table.id;
            const showSeatAction =
              Boolean(onQuickStatusChange) && table.status === "empty";
            const showOrderAction = Boolean(onTakeOrder);

            return (
              <div
                key={table.id}
                role="listitem"
                data-table-id={table.id}
                data-table-number={table.table_number}
                data-table-status={table.status}
                className={`group flex flex-col overflow-hidden rounded-2xl border shadow-card transition-all duration-150 hover:shadow-card-hover ${
                  meta.cardClass
                } ${
                  isSelected
                    ? "ring-2 ring-brand-primary ring-offset-2 ring-offset-surface-base"
                    : ""
                }`}
              >
                <div
                  aria-hidden="true"
                  className={`h-1.5 w-full ${meta.accentBarClass}`}
                />

                <button
                  type="button"
                  onClick={() => onSelectTable?.(table)}
                  aria-pressed={isSelected}
                  className="flex flex-1 flex-col justify-between p-3 text-left focus:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-brand-primary sm:p-4"
                >
                  <div className="flex w-full items-start justify-between gap-2">
                    <div className="flex min-w-0 items-center gap-2">
                      <span
                        className={`inline-flex h-8 min-w-[2rem] shrink-0 items-center justify-center rounded-lg px-2 font-mono text-xs font-bold ${meta.numberBadgeClass}`}
                      >
                        T{table.table_number}
                      </span>
                      <div className="min-w-0">
                        <p className="break-words text-sm font-bold leading-tight text-ink-primary">
                          {table.name}
                        </p>
                        <p className="text-[11px] font-medium opacity-80">
                          {table.capacity} seats
                        </p>
                      </div>
                    </div>

                    {table.hasReadyAlert && (
                      <Badge variant="success" dot size="sm">
                        Ready
                      </Badge>
                    )}
                  </div>

                  <div className="mt-4 flex w-full flex-wrap items-center justify-between gap-2">
                    <TableStatusBadge status={table.status} />

                    {table.billSummary ? (
                      <span className="font-mono text-xs font-bold text-ink-primary">
                        {formatTableCurrency(
                          table.billSummary.grand_total,
                          table.billSummary.currency,
                        )}
                      </span>
                    ) : (
                      <span className="text-[11px] opacity-75">
                        {meta.description}
                      </span>
                    )}
                  </div>

                  {table.billSummary?.open_order_count !== undefined && (
                    <div className="mt-2 flex w-full items-center justify-between text-[11px] opacity-80">
                      <span>
                        {table.billSummary.open_order_count} open order
                        {table.billSummary.open_order_count === 1 ? "" : "s"}
                      </span>
                      {table.billSummary.unready_order_count ? (
                        <span className="font-semibold">
                          {table.billSummary.unready_order_count} in kitchen
                        </span>
                      ) : (
                        <span>Kitchen clear</span>
                      )}
                    </div>
                  )}
                </button>

                {(showSeatAction || showOrderAction) && (
                  <div className="flex flex-wrap items-center gap-1.5 border-t border-current/15 bg-surface-elevated/75 px-3 py-2">
                    {showSeatAction && (
                      <button
                        type="button"
                        disabled={isUpdating}
                        onClick={() => onQuickStatusChange?.(table, "occupied")}
                        className="min-h-[38px] flex-1 rounded-md border border-current/25 bg-white/80 px-2 py-1 text-xs font-semibold text-ink-primary transition-colors hover:bg-white disabled:cursor-not-allowed disabled:opacity-60 dark:bg-slate-900/80 dark:hover:bg-slate-900"
                      >
                        {isUpdating ? "Updating..." : "Seat Guests"}
                      </button>
                    )}
                    {showOrderAction && (
                      <button
                        type="button"
                        onClick={() => onTakeOrder?.(table)}
                        className="min-h-[38px] flex-1 rounded-md bg-brand-primary px-2 py-1 text-xs font-semibold text-brand-contrast transition-opacity hover:opacity-95"
                      >
                        {table.status === "empty" ? "Take Order" : "Add Order"}
                      </button>
                    )}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}

      {TABLE_STATUS_ORDER.length > 0 && showToolbar && !isLoading && !error && (
        <p className="text-[11px] text-ink-secondary">
          Color key: Green = Empty · Blue = Occupied · Yellow = Awaiting Order
        </p>
      )}
    </div>
  );
}
