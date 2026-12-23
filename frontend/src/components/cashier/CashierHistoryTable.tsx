import { Badge, EmptyState } from "@/components/ui";
import { formatCashierMoney } from "@/lib/cashierBilling";
import type { BillHistoryItem } from "@/types/api";

export interface CashierHistoryTableProps {
  history: readonly BillHistoryItem[];
  isReceiptLoading?: boolean;
  onViewReceipt: (billId: string) => void;
}

/**
 * Recently closed bills history table (`GET /api/v1/bills/history`, `FR-2`).
 */
export function CashierHistoryTable({
  history,
  isReceiptLoading = false,
  onViewReceipt,
}: CashierHistoryTableProps) {
  return (
    <section
      data-testid="cashier-history-section"
      aria-label="Recently closed bills"
      className="min-w-0 space-y-3 rounded-xl border border-line-subtle bg-surface-elevated p-4 sm:p-5"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 className="text-sm font-bold text-ink-primary">
            Closed Bill History
          </h2>
          <p className="text-xs text-ink-secondary">
            Audit-recorded receipts from recent checkouts.
          </p>
        </div>
        <Badge variant="neutral" size="sm">
          {history.length} closed
        </Badge>
      </div>

      {history.length === 0 ? (
        <EmptyState
          title="No closed bills yet"
          description="Bills closed during this shift will appear here with printable receipts."
        />
      ) : (
        <div className="scrollbar-thin-x overflow-x-auto rounded-xl border border-line-subtle">
          <table className="w-full min-w-[480px] border-collapse text-left text-xs">
            <thead>
              <tr className="border-b border-line-subtle bg-surface-muted text-ink-secondary">
                <th className="px-3.5 py-2.5 font-semibold">Receipt</th>
                <th className="px-3 py-2.5 font-semibold">Table</th>
                <th className="px-3 py-2.5 font-semibold">Method</th>
                <th className="px-3 py-2.5 font-semibold">Closed At</th>
                <th className="px-3 py-2.5 text-right font-semibold">Total</th>
                <th className="px-3.5 py-2.5 text-right font-semibold">
                  Action
                </th>
              </tr>
            </thead>
            <tbody className="divide-y divide-line-subtle bg-surface-base">
              {history.map((item) => {
                const closedLabel = Number.isFinite(Date.parse(item.closed_at))
                  ? new Date(item.closed_at).toLocaleString([], {
                      month: "short",
                      day: "numeric",
                      hour: "2-digit",
                      minute: "2-digit",
                    })
                  : item.closed_at;

                return (
                  <tr key={item.bill_id}>
                    <td className="px-3.5 py-2.5 font-mono text-[11px] font-semibold text-ink-primary">
                      #{item.bill_id.slice(-8).toUpperCase()}
                    </td>
                    <td className="px-3 py-2.5 font-medium text-ink-primary">
                      {item.table_name} (T{item.table_number})
                    </td>
                    <td className="px-3 py-2.5">
                      <Badge
                        variant={
                          item.payment_method === "card" ? "info" : "success"
                        }
                        size="sm"
                      >
                        {item.payment_method.toUpperCase()}
                      </Badge>
                    </td>
                    <td className="px-3 py-2.5 text-ink-secondary">
                      {closedLabel}
                    </td>
                    <td className="px-3 py-2.5 text-right font-mono font-bold text-ink-primary">
                      {formatCashierMoney(item.grand_total, item.currency)}
                    </td>
                    <td className="px-3.5 py-2.5 text-right">
                      <button
                        type="button"
                        disabled={isReceiptLoading}
                        onClick={() => onViewReceipt(item.bill_id)}
                        className="min-h-[34px] whitespace-nowrap rounded-md border border-line-subtle bg-surface-elevated px-2.5 py-1 text-[11px] font-semibold text-ink-primary hover:bg-surface-muted disabled:opacity-60"
                      >
                        View Receipt
                      </button>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
