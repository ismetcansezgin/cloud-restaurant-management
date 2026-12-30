import { Badge, Modal } from "@/components/ui";
import {
  formatCashierMoney,
  formatTaxRatePercent,
} from "@/lib/cashierBilling";
import type { ClosedBillResponse } from "@/types/api";

export interface PrintableCheckModalProps {
  bill: ClosedBillResponse | null;
  onClose: () => void;
}

/**
 * Print-ready digital check / closed receipt modal (`FR-2`, `US-4`).
 */
export function PrintableCheckModal({
  bill,
  onClose,
}: PrintableCheckModalProps) {
  if (!bill) {
    return null;
  }

  const isPreviewDraft = bill.bill_id === "PRE-CHECK-PREVIEW";
  const closedAtLabel = Number.isFinite(Date.parse(bill.closed_at))
    ? new Date(bill.closed_at).toLocaleString()
    : bill.closed_at;

  const handlePrint = () => {
    if (typeof window !== "undefined" && typeof window.print === "function") {
      window.print();
    }
  };

  return (
    <Modal
      isOpen={Boolean(bill)}
      onClose={onClose}
      size="md"
      title={isPreviewDraft ? "Printable Check Preview" : "Closed Bill Receipt"}
      description={`${bill.table_name} (Table #${bill.table_number})`}
      footer={
        <div className="flex flex-wrap items-center justify-end gap-2 print:hidden">
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg border border-line-subtle bg-surface-elevated px-4 py-2 text-xs font-semibold text-ink-primary hover:bg-surface-muted"
          >
            Close
          </button>
          <button
            type="button"
            onClick={handlePrint}
            className="rounded-lg bg-brand-primary px-4 py-2 text-xs font-bold text-brand-contrast hover:opacity-95"
          >
            Print Check
          </button>
        </div>
      }
    >
      <div
        data-testid="printable-check-modal"
        className="space-y-4 rounded-xl border border-dashed border-line-subtle bg-surface-base p-4 font-mono text-xs text-ink-primary"
      >
        <div className="border-b border-dashed border-line-subtle pb-3 text-center">
          <p className="text-sm font-bold tracking-wide">
            CLOUD RESTAURANT SAAS
          </p>
          <p className="mt-0.5 text-[11px] text-ink-secondary">
            {isPreviewDraft
              ? "PRE-CHECK — NOT YET PAID"
              : "OFFICIAL DIGITAL RECEIPT"}
          </p>
        </div>

        <div className="grid grid-cols-2 gap-1.5 text-[11px]">
          <span className="text-ink-secondary">Receipt ID:</span>
          <span className="truncate text-right font-semibold">
            {isPreviewDraft
              ? "PREVIEW"
              : `#${bill.bill_id.slice(-10).toUpperCase()}`}
          </span>
          <span className="text-ink-secondary">Table:</span>
          <span className="text-right font-semibold">
            {bill.table_name} (T{bill.table_number})
          </span>
          <span className="text-ink-secondary">Date:</span>
          <span className="text-right">{closedAtLabel}</span>
          <span className="text-ink-secondary">Payment:</span>
          <span className="flex justify-end">
            <Badge
              variant={isPreviewDraft ? "warning" : "success"}
              size="sm"
            >
              {isPreviewDraft
                ? `${bill.payment_method.toUpperCase()} (PENDING)`
                : bill.payment_method.toUpperCase()}
            </Badge>
          </span>
          <span className="text-ink-secondary">Orders Merged:</span>
          <span className="text-right">{bill.closed_order_ids.length}</span>
        </div>

        <div className="border-t border-dashed border-line-subtle pt-3">
          <div className="mb-1.5 flex justify-between text-[11px] font-bold text-ink-secondary">
            <span>QTY / ITEM</span>
            <span>AMOUNT</span>
          </div>
          <ul className="space-y-1.5">
            {bill.items.map((item) => (
              <li
                key={`${item.menu_item_id}-${item.unit_price}`}
                className="flex items-start justify-between gap-2"
              >
                <span className="min-w-0 flex-1 break-words">
                  {item.quantity}x {item.name}
                </span>
                <span className="shrink-0 font-semibold">
                  {formatCashierMoney(item.line_total, bill.currency)}
                </span>
              </li>
            ))}
          </ul>
        </div>

        <div className="space-y-1 border-t border-dashed border-line-subtle pt-3 text-xs">
          <div className="flex justify-between text-ink-secondary">
            <span>Subtotal</span>
            <span>{formatCashierMoney(bill.subtotal, bill.currency)}</span>
          </div>
          <div className="flex justify-between text-ink-secondary">
            <span>Tax ({formatTaxRatePercent(bill.tax_rate)})</span>
            <span>{formatCashierMoney(bill.tax_amount, bill.currency)}</span>
          </div>
          <div className="flex justify-between border-t border-line-subtle pt-2 text-sm font-bold">
            <span>GRAND TOTAL</span>
            <span>{formatCashierMoney(bill.grand_total, bill.currency)}</span>
          </div>
        </div>

        <p className="border-t border-dashed border-line-subtle pt-3 text-center text-[11px] text-ink-secondary">
          Thank you for dining with us!
        </p>
      </div>
    </Modal>
  );
}
