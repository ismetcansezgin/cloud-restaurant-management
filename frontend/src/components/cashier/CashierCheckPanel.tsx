import { TableStatusBadge } from "@/components/TableStatusBadge";
import { Badge, EmptyState, LoadingState } from "@/components/ui";
import {
  CASHIER_READ_ONLY_ROLE_MESSAGE,
  formatCashierMoney,
  formatTaxRatePercent,
  getCashierOrderStatusMeta,
  type UnreadyOrdersAlert,
} from "@/lib/cashierBilling";
import type { PaymentMethod, TableBillPreviewResponse } from "@/types/api";

export interface CashierCheckPanelProps {
  preview: TableBillPreviewResponse | null;
  isLoading?: boolean;
  paymentMethod: PaymentMethod;
  canCloseRole: boolean;
  isClosingBill?: boolean;
  unreadyAlert?: UnreadyOrdersAlert | null;
  onPaymentMethodChange: (method: PaymentMethod) => void;
  onCloseBill: () => void;
  onOpenPrintPreview: () => void;
  onRefreshPreview: () => void;
}

/**
 * Itemized digital check panel with Scenario 2 Alt Flow A unready-order guard,
 * Cash/Card payment selector, Close Bill button, and printable check trigger (`FR-2`, `US-4`).
 */
export function CashierCheckPanel({
  preview,
  isLoading = false,
  paymentMethod,
  canCloseRole,
  isClosingBill = false,
  unreadyAlert = null,
  onPaymentMethodChange,
  onCloseBill,
  onOpenPrintPreview,
  onRefreshPreview,
}: CashierCheckPanelProps) {
  if (isLoading && !preview) {
    return (
      <LoadingState label="Loading itemized digital check..." />
    );
  }

  if (!preview) {
    return (
      <section className="rounded-xl border border-dashed border-line-subtle bg-surface-elevated p-6">
        <EmptyState
          title="Select an open table check"
          description="Choose a table from the left column to inspect items, tax breakdown, and close the bill."
        />
      </section>
    );
  }

  const effectiveAlert =
    unreadyAlert ??
    (!preview.can_close || preview.blocking_orders.length > 0
      ? {
          detail:
            "Cannot close bill: one or more orders are not yet Ready or Delivered.",
          blockingOrders: preview.blocking_orders,
        }
      : null);

  const isBlocked = Boolean(effectiveAlert);
  const closeDisabled = isLoading || isClosingBill || !canCloseRole || isBlocked;

  return (
    <section
      data-testid="cashier-check-panel"
      aria-label={`Digital check for ${preview.table_name}`}
      className="min-w-0 space-y-5 rounded-xl border border-line-subtle bg-surface-elevated p-4 shadow-sm sm:p-5"
    >
      {/* Check Header */}
      <div className="flex flex-wrap items-start justify-between gap-3 border-b border-line-subtle pb-4">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <span className="inline-flex items-center rounded-md bg-brand-primary px-2.5 py-1 font-mono text-xs font-bold text-brand-contrast">
              T{preview.table_number}
            </span>
            <h2 className="text-lg font-bold text-ink-primary">
              {preview.table_name} — Digital Check
            </h2>
            <TableStatusBadge status={preview.table_status} />
          </div>
          <p className="mt-1 text-xs text-ink-secondary">
            {preview.orders.length} merged order
            {preview.orders.length === 1 ? "" : "s"} · Tax Rate:{" "}
            {formatTaxRatePercent(preview.tax_rate)} · Currency:{" "}
            {preview.currency}
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={onRefreshPreview}
            className="rounded-lg border border-line-subtle bg-surface-muted px-3 py-1.5 text-xs font-semibold text-ink-primary hover:bg-surface-base"
          >
            Refresh Check
          </button>
          <button
            type="button"
            onClick={onOpenPrintPreview}
            className="rounded-lg border border-line-subtle bg-surface-elevated px-3 py-1.5 text-xs font-semibold text-ink-primary hover:bg-surface-muted"
          >
            Printable Check
          </button>
        </div>
      </div>

      {/* Scenario 2 Alt Flow A — Unready Order Warning Alert */}
      {effectiveAlert && (
        <div
          role="alert"
          data-testid="cashier-unready-warning"
          className="rounded-xl border border-amber-400 bg-amber-50 px-4 py-3 text-xs text-amber-950 dark:border-amber-700 dark:bg-amber-950/60 dark:text-amber-100"
        >
          <div className="flex flex-wrap items-center gap-2">
            <Badge variant="warning" size="sm" dot>
              Close Blocked
            </Badge>
            <p className="font-bold">{effectiveAlert.detail}</p>
          </div>
          {effectiveAlert.blockingOrders.length > 0 && (
            <ul className="mt-2 space-y-1 pl-1">
              {effectiveAlert.blockingOrders.map((blocking) => (
                <li
                  key={blocking.order_id}
                  className="flex flex-wrap items-center gap-2 font-mono text-[11px]"
                >
                  <span>#{blocking.order_id.slice(-8).toUpperCase()}</span>
                  <Badge variant="warning" size="sm">
                    {blocking.status}
                  </Badge>
                </li>
              ))}
            </ul>
          )}
          <p className="mt-2 opacity-85">
            Wait until the kitchen marks every active order as Ready or the
            waiter marks it Delivered before closing this bill.
          </p>
        </div>
      )}

      {/* Read-only RBAC Notice for Managers */}
      {!canCloseRole && (
        <div
          role="status"
          data-testid="cashier-readonly-notice"
          className="rounded-xl border border-blue-300 bg-blue-50 px-4 py-2.5 text-xs text-blue-950 dark:border-blue-700 dark:bg-blue-950/50 dark:text-blue-100"
        >
          {CASHIER_READ_ONLY_ROLE_MESSAGE}
        </div>
      )}

      {/* Merged Orders Breakdown */}
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-xs font-semibold text-ink-secondary">
          Orders on check:
        </span>
        {preview.orders.map((order) => {
          const meta = getCashierOrderStatusMeta(order.status);
          return (
            <div
              key={order.order_id}
              className="inline-flex flex-wrap items-center gap-1.5 rounded-lg border border-line-subtle bg-surface-muted/70 px-2.5 py-1 text-[11px]"
            >
              <span className="font-mono font-bold text-ink-primary">
                #{order.order_id.slice(-6).toUpperCase()}
              </span>
              <span className="uppercase text-ink-secondary">
                {order.source}
              </span>
              <Badge variant={meta.badgeVariant} size="sm">
                {meta.label}
              </Badge>
            </div>
          );
        })}
      </div>

      {/* Itemized Check Table */}
      <div className="scrollbar-thin-x overflow-x-auto rounded-xl border border-line-subtle">
        <table className="w-full min-w-[320px] border-collapse text-left text-xs">
          <thead>
            <tr className="border-b border-line-subtle bg-surface-muted text-ink-secondary">
              <th className="px-3.5 py-2.5 font-semibold">Item</th>
              <th className="px-3 py-2.5 text-right font-semibold">Qty</th>
              <th className="px-3 py-2.5 text-right font-semibold">Unit</th>
              <th className="px-3.5 py-2.5 text-right font-semibold">Total</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-line-subtle bg-surface-base">
            {preview.items.map((item) => (
              <tr key={`${item.menu_item_id}-${item.unit_price}`}>
                <td className="px-3.5 py-2.5 font-medium text-ink-primary">
                  {item.name}
                </td>
                <td className="px-3 py-2.5 text-right font-mono text-ink-secondary">
                  {item.quantity}
                </td>
                <td className="px-3 py-2.5 text-right font-mono text-ink-secondary">
                  {formatCashierMoney(item.unit_price, preview.currency)}
                </td>
                <td className="px-3.5 py-2.5 text-right font-mono font-semibold text-ink-primary">
                  {formatCashierMoney(item.line_total, preview.currency)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {/* Totals Breakdown */}
      <div className="space-y-1.5 rounded-xl border border-line-subtle bg-surface-muted/50 px-4 py-3 text-sm">
        <div className="flex items-center justify-between text-ink-secondary">
          <span>Subtotal</span>
          <span className="font-mono">
            {formatCashierMoney(preview.subtotal, preview.currency)}
          </span>
        </div>
        <div className="flex items-center justify-between text-ink-secondary">
          <span>Tax ({formatTaxRatePercent(preview.tax_rate)})</span>
          <span className="font-mono">
            {formatCashierMoney(preview.tax_amount, preview.currency)}
          </span>
        </div>
        <div className="flex items-center justify-between border-t border-line-subtle pt-2 text-base font-bold text-ink-primary">
          <span>Grand Total</span>
          <span className="font-mono">
            {formatCashierMoney(preview.grand_total, preview.currency)}
          </span>
        </div>
      </div>

      {/* Payment Method Selector + Close Bill Action */}
      <div className="flex flex-wrap items-center justify-between gap-4 border-t border-line-subtle pt-4">
        <div className="space-y-1.5">
          <p className="text-xs font-semibold text-ink-secondary">
            Payment Method
          </p>
          <div
            role="radiogroup"
            aria-label="Payment method"
            className="inline-flex rounded-lg border border-line-subtle bg-surface-muted p-0.5"
          >
            {(["cash", "card"] as const).map((method) => {
              const selected = paymentMethod === method;
              return (
                <button
                  key={method}
                  type="button"
                  role="radio"
                  aria-checked={selected}
                  disabled={!canCloseRole || isClosingBill}
                  onClick={() => onPaymentMethodChange(method)}
                  className={`rounded-md px-4 py-1.5 text-xs font-bold transition-colors disabled:opacity-60 ${
                    selected
                      ? "bg-brand-primary text-brand-contrast"
                      : "text-ink-secondary hover:text-ink-primary"
                  }`}
                >
                  {method === "cash" ? "Cash" : "Card"}
                </button>
              );
            })}
          </div>
        </div>

        <button
          type="button"
          data-testid="cashier-close-bill-button"
          disabled={closeDisabled}
          onClick={onCloseBill}
          className="min-h-[44px] w-full rounded-xl bg-emerald-600 px-6 py-3 text-sm font-bold text-white shadow-sm transition-colors hover:bg-emerald-700 disabled:cursor-not-allowed disabled:bg-surface-muted disabled:text-ink-secondary disabled:opacity-70 sm:w-auto"
        >
          {isClosingBill
            ? "Closing Bill..."
            : `Close Bill (${paymentMethod === "cash" ? "Cash" : "Card"})`}
        </button>
      </div>
    </section>
  );
}
