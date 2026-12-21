import { TableStatusBadge } from "@/components/TableStatusBadge";
import { Badge, EmptyState } from "@/components/ui";
import {
  formatCashierMoney,
  type CashierBillFilter,
  type CashierSummary,
} from "@/lib/cashierBilling";
import type { ActiveTableBillSummary } from "@/types/api";

export interface CashierActiveBillsListProps {
  bills: readonly ActiveTableBillSummary[];
  summary: CashierSummary;
  filter: CashierBillFilter;
  selectedTableId: string | null;
  onFilterChange: (filter: CashierBillFilter) => void;
  onSelectTable: (tableId: string) => void;
}

/**
 * Filterable list of tables with open unpaid bills (`FR-2`, `US-4`).
 */
export function CashierActiveBillsList({
  bills,
  summary,
  filter,
  selectedTableId,
  onFilterChange,
  onSelectTable,
}: CashierActiveBillsListProps) {
  const filterOptions: {
    id: CashierBillFilter;
    label: string;
    count: number;
  }[] = [
    { id: "all", label: "All", count: summary.activeTableCount },
    { id: "ready", label: "Ready", count: summary.readyToCloseCount },
    { id: "blocked", label: "Blocked", count: summary.blockedCount },
  ];

  return (
    <aside
      aria-label="Open table bills"
      className="min-w-0 space-y-3 rounded-xl border border-line-subtle bg-surface-elevated p-4"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-sm font-bold text-ink-primary">Open Checks</h2>
        <div
          role="group"
          aria-label="Filter open checks by readiness"
          className="flex flex-wrap items-center gap-1 rounded-lg border border-line-subtle bg-surface-muted p-0.5"
        >
          {filterOptions.map((opt) => {
            const active = filter === opt.id;
            return (
              <button
                key={opt.id}
                type="button"
                aria-pressed={active}
                onClick={() => onFilterChange(opt.id)}
                className={`rounded-md px-2 py-1 text-[11px] font-semibold transition-colors ${
                  active
                    ? "bg-brand-primary text-brand-contrast"
                    : "text-ink-secondary hover:text-ink-primary"
                }`}
              >
                {opt.label} ({opt.count})
              </button>
            );
          })}
        </div>
      </div>

      {bills.length === 0 ? (
        <EmptyState
          title={
            summary.activeTableCount === 0
              ? "No open table checks"
              : "No checks match this filter"
          }
          description={
            summary.activeTableCount === 0
              ? "Confirmed Waiter or Customer QR orders appear here automatically."
              : "Switch to All to view other active tables."
          }
          action={
            filter !== "all" ? (
              <button
                type="button"
                onClick={() => onFilterChange("all")}
                className="rounded-lg border border-line-subtle bg-surface-elevated px-3 py-1.5 text-xs font-semibold text-ink-primary hover:bg-surface-muted"
              >
                Show All
              </button>
            ) : undefined
          }
        />
      ) : (
        <ul
          data-testid="cashier-active-bills-list"
          className="space-y-2.5"
          aria-label="Tables with open bills"
        >
          {bills.map((bill) => {
            const isSelected = bill.table_id === selectedTableId;
            const isReady = bill.can_close && bill.unready_order_count === 0;

            return (
              <li key={bill.table_id}>
                <button
                  type="button"
                  data-testid="cashier-bill-card"
                  data-table-id={bill.table_id}
                  data-table-number={bill.table_number}
                  data-can-close={String(isReady)}
                  aria-current={isSelected ? "true" : undefined}
                  onClick={() => onSelectTable(bill.table_id)}
                  className={`w-full rounded-xl border p-3.5 text-left transition-all ${
                    isSelected
                      ? "border-brand-primary bg-surface-muted ring-2 ring-brand-primary/30"
                      : "border-line-subtle bg-surface-base hover:border-brand-primary/50 hover:bg-surface-muted/70"
                  }`}
                >
                  <div className="flex flex-wrap items-start justify-between gap-2">
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="inline-flex items-center rounded-md bg-brand-primary px-2 py-0.5 font-mono text-xs font-bold text-brand-contrast">
                          T{bill.table_number}
                        </span>
                        <span className="truncate text-sm font-bold text-ink-primary">
                          {bill.table_name}
                        </span>
                      </div>
                      <div className="mt-2 flex flex-wrap items-center gap-1.5">
                        <TableStatusBadge status={bill.table_status} />
                        {isReady ? (
                          <Badge variant="success" size="sm" dot>
                            Ready to Close
                          </Badge>
                        ) : (
                          <Badge variant="warning" size="sm" dot>
                            {bill.unready_order_count} Unready
                          </Badge>
                        )}
                      </div>
                    </div>

                    <div className="text-right">
                      <p className="font-mono text-sm font-bold text-ink-primary">
                        {formatCashierMoney(bill.grand_total, bill.currency)}
                      </p>
                      <p className="mt-0.5 text-[11px] text-ink-secondary">
                        {bill.open_order_count} order
                        {bill.open_order_count === 1 ? "" : "s"}
                      </p>
                    </div>
                  </div>
                </button>
              </li>
            );
          })}
        </ul>
      )}
    </aside>
  );
}
