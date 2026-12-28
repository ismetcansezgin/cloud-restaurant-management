import { useState } from "react";
import { Badge, EmptyState, ErrorState, LoadingState } from "@/components/ui";
import {
  AUDIT_ACTION_OPTIONS,
  computeChartBarPercent,
  filterAuditLogEntries,
  formatAuditMetadataSummary,
  formatManagerMoney,
  parseMoneyCents,
} from "@/lib/managerDashboard";
import type { AuditLogEntry, RevenueReportResponse } from "@/types/api";

export interface ManagerRevenueAuditTabProps {
  reportFrom: string;
  reportTo: string;
  dateRangeError: string | null;
  revenueReport: RevenueReportResponse | null;
  isReportLoading: boolean;
  reportError: string | null;
  auditActionFilter: string;
  auditLogs: readonly AuditLogEntry[];
  auditTotal: number;
  isAuditLoading: boolean;
  isExportingCsv: boolean;
  auditError: string | null;
  onFromChange: (value: string) => void;
  onToChange: (value: string) => void;
  onActionFilterChange: (action: string) => void;
  onApplyDatePreset: (days: number) => void;
  onApplyFilters: (overrides?: {
    from?: string;
    to?: string;
    action?: string;
  }) => Promise<void>;
  onExportCsv: () => Promise<void>;
}

/**
 * Tab 3 — Revenue Reports, Top-Selling Items, and Audit Log Viewer (`FR-9`, `US-5`, `NFR-11`).
 */
export function ManagerRevenueAuditTab({
  reportFrom,
  reportTo,
  dateRangeError,
  revenueReport,
  isReportLoading,
  reportError,
  auditActionFilter,
  auditLogs,
  auditTotal,
  isAuditLoading,
  isExportingCsv,
  auditError,
  onFromChange,
  onToChange,
  onActionFilterChange,
  onApplyDatePreset,
  onApplyFilters,
  onExportCsv,
}: ManagerRevenueAuditTabProps) {
  const [auditSearch, setAuditSearch] = useState("");
  const visibleAuditLogs = filterAuditLogEntries(auditLogs, {
    search: auditSearch,
  });
  const hasActiveAuditFilters =
    Boolean(auditActionFilter) || Boolean(auditSearch.trim());

  const maxDailyCents = revenueReport
    ? Math.max(
        0,
        ...revenueReport.daily_series.map((pt) => parseMoneyCents(pt.revenue)),
      )
    : 0;
  const maxItemCents = revenueReport
    ? Math.max(
        0,
        ...revenueReport.top_items.map((item) =>
          parseMoneyCents(item.total_revenue),
        ),
      )
    : 0;

  return (
    <div className="space-y-6">
      {/* Date-Range Picker */}
      <form
        data-testid="manager-date-range-form"
        onSubmit={(e) => {
          e.preventDefault();
          void onApplyFilters();
        }}
        className="flex flex-wrap items-end justify-between gap-3 rounded-xl border border-line-subtle bg-surface-muted/50 p-4"
      >
        <div className="flex flex-wrap items-end gap-3">
          <label className="space-y-1 text-xs">
            <span className="font-semibold text-ink-secondary">From (UTC)</span>
            <input
              type="date"
              value={reportFrom}
              onChange={(e) => onFromChange(e.target.value)}
              className="rounded-lg border border-line-subtle bg-surface-elevated px-3 py-1.5 font-mono text-xs text-ink-primary focus:border-brand-primary focus:outline-none"
            />
          </label>
          <label className="space-y-1 text-xs">
            <span className="font-semibold text-ink-secondary">To (UTC)</span>
            <input
              type="date"
              value={reportTo}
              onChange={(e) => onToChange(e.target.value)}
              className="rounded-lg border border-line-subtle bg-surface-elevated px-3 py-1.5 font-mono text-xs text-ink-primary focus:border-brand-primary focus:outline-none"
            />
          </label>
          <button
            type="submit"
            disabled={isReportLoading || isAuditLoading}
            className="rounded-lg bg-brand-primary px-4 py-1.5 text-xs font-bold text-brand-contrast hover:opacity-95 disabled:opacity-60"
          >
            {isReportLoading ? "Loading..." : "Apply Range"}
          </button>
        </div>

        <div className="flex flex-wrap items-center gap-1.5">
          {[
            { label: "Today", days: 1 },
            { label: "Last 7 Days", days: 7 },
            { label: "Last 30 Days", days: 30 },
          ].map((preset) => (
            <button
              key={preset.days}
              type="button"
              onClick={() => onApplyDatePreset(preset.days)}
              className="rounded-md border border-line-subtle bg-surface-elevated px-2.5 py-1.5 text-[11px] font-semibold text-ink-secondary hover:text-ink-primary"
            >
              {preset.label}
            </button>
          ))}
        </div>

        {dateRangeError && (
          <p className="w-full text-xs font-semibold text-red-700 dark:text-red-300">
            {dateRangeError}
          </p>
        )}
      </form>

      {/* Revenue Report KPIs & Charts */}
      {isReportLoading && !revenueReport ? (
        <LoadingState label="Computing revenue report..." />
      ) : reportError && !revenueReport ? (
        <ErrorState
          title="Could not load revenue report"
          message={reportError}
          onRetry={() => void onApplyFilters()}
        />
      ) : revenueReport ? (
        <div className="space-y-5">
          {/* KPI Grid */}
          <div
            data-testid="manager-revenue-kpis"
            className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4"
          >
            <div className="rounded-xl border border-line-subtle bg-surface-base p-4">
              <p className="text-[11px] font-semibold uppercase tracking-wide text-ink-secondary">
                Total Revenue
              </p>
              <p className="mt-1 font-mono text-xl font-bold text-ink-primary">
                {formatManagerMoney(
                  revenueReport.summary.total_revenue,
                  revenueReport.currency,
                )}
              </p>
              <p className="mt-1 text-[11px] text-ink-secondary">
                Net:{" "}
                {formatManagerMoney(
                  revenueReport.summary.total_subtotal,
                  revenueReport.currency,
                )}{" "}
                · Tax:{" "}
                {formatManagerMoney(
                  revenueReport.summary.total_tax,
                  revenueReport.currency,
                )}
              </p>
            </div>

            <div className="rounded-xl border border-line-subtle bg-surface-base p-4">
              <p className="text-[11px] font-semibold uppercase tracking-wide text-ink-secondary">
                Closed Bills
              </p>
              <p className="mt-1 font-mono text-xl font-bold text-ink-primary">
                {revenueReport.summary.closed_bill_count}
              </p>
              <p className="mt-1 text-[11px] text-ink-secondary">
                {revenueReport.from} → {revenueReport.to}
              </p>
            </div>

            <div className="rounded-xl border border-line-subtle bg-surface-base p-4">
              <p className="text-[11px] font-semibold uppercase tracking-wide text-ink-secondary">
                Average Bill
              </p>
              <p className="mt-1 font-mono text-xl font-bold text-ink-primary">
                {formatManagerMoney(
                  revenueReport.summary.average_bill_value,
                  revenueReport.currency,
                )}
              </p>
              <p className="mt-1 text-[11px] text-ink-secondary">
                Per closed table check
              </p>
            </div>

            <div className="rounded-xl border border-line-subtle bg-surface-base p-4">
              <p className="text-[11px] font-semibold uppercase tracking-wide text-ink-secondary">
                Payment Breakdown
              </p>
              <div className="mt-1.5 space-y-1 text-xs">
                <div className="flex justify-between">
                  <span className="text-ink-secondary">Card</span>
                  <span className="font-mono font-bold text-ink-primary">
                    {formatManagerMoney(
                      revenueReport.summary.payment_breakdown.card,
                      revenueReport.currency,
                    )}
                  </span>
                </div>
                <div className="flex justify-between">
                  <span className="text-ink-secondary">Cash</span>
                  <span className="font-mono font-bold text-ink-primary">
                    {formatManagerMoney(
                      revenueReport.summary.payment_breakdown.cash,
                      revenueReport.currency,
                    )}
                  </span>
                </div>
              </div>
            </div>
          </div>

          {/* Daily Revenue Chart & Top-Selling Items */}
          <div className="grid gap-5 lg:grid-cols-2">
            {/* Daily Revenue Bars */}
            <section
              data-testid="manager-revenue-chart"
              className="rounded-xl border border-line-subtle bg-surface-base p-4"
            >
              <h3 className="text-sm font-bold text-ink-primary">
                Daily Revenue
              </h3>
              <p className="text-[11px] text-ink-secondary">
                Zero-filled UTC daily series matching billing-reports-service.
              </p>

              {revenueReport.daily_series.length === 0 ? (
                <div className="mt-4">
                  <EmptyState
                    title="No daily data"
                    description="No closed bills in the selected range."
                  />
                </div>
              ) : (
                <ul className="mt-4 space-y-2.5">
                  {revenueReport.daily_series.map((pt) => {
                    const pct = computeChartBarPercent(
                      parseMoneyCents(pt.revenue),
                      maxDailyCents,
                    );
                    return (
                      <li
                        key={pt.date}
                        data-date={pt.date}
                        data-revenue={pt.revenue}
                        data-bill-count={pt.bill_count}
                        className="space-y-1 text-xs"
                      >
                        <div className="flex items-center justify-between gap-2">
                          <span className="font-mono text-[11px] font-semibold text-ink-secondary">
                            {pt.date} ({pt.bill_count})
                          </span>
                          <span className="font-mono font-bold text-ink-primary">
                            {formatManagerMoney(
                              pt.revenue,
                              revenueReport.currency,
                            )}
                          </span>
                        </div>
                        <div className="h-2.5 w-full overflow-hidden rounded-full bg-surface-muted">
                          <div
                            className="h-full rounded-full bg-brand-primary transition-all"
                            style={{ width: `${pct}%` }}
                          />
                        </div>
                      </li>
                    );
                  })}
                </ul>
              )}
            </section>

            {/* Top-Selling Items */}
            <section
              data-testid="manager-top-items"
              className="rounded-xl border border-line-subtle bg-surface-base p-4"
            >
              <h3 className="text-sm font-bold text-ink-primary">
                Top-Selling Items
              </h3>
              <p className="text-[11px] text-ink-secondary">
                Ranked by closed bill revenue across the selected dates.
              </p>

              {revenueReport.top_items.length === 0 ? (
                <div className="mt-4">
                  <EmptyState
                    title="No items sold"
                    description="Closed checks will populate top-selling dishes here."
                  />
                </div>
              ) : (
                <div className="mt-4 overflow-x-auto">
                  <table className="w-full min-w-[280px] border-collapse text-left text-xs">
                    <thead>
                      <tr className="border-b border-line-subtle text-ink-secondary">
                        <th className="py-2 pr-2 font-semibold">#</th>
                        <th className="py-2 pr-2 font-semibold">Dish</th>
                        <th className="py-2 pr-2 text-right font-semibold">
                          Qty
                        </th>
                        <th className="py-2 text-right font-semibold">
                          Revenue
                        </th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-line-subtle">
                      {revenueReport.top_items.map((item, idx) => {
                        const pct = computeChartBarPercent(
                          parseMoneyCents(item.total_revenue),
                          maxItemCents,
                        );
                        return (
                          <tr key={item.menu_item_id}>
                            <td className="py-2.5 pr-2 font-mono font-bold text-ink-secondary">
                              {idx + 1}
                            </td>
                            <td className="py-2.5 pr-2">
                              <p className="font-semibold text-ink-primary">
                                {item.name}
                              </p>
                              <div className="mt-1 h-1.5 w-full max-w-[160px] overflow-hidden rounded-full bg-surface-muted">
                                <div
                                  className="h-full rounded-full bg-emerald-500"
                                  style={{ width: `${pct}%` }}
                                />
                              </div>
                            </td>
                            <td className="py-2.5 pr-2 text-right font-mono text-ink-secondary">
                              {item.quantity_sold}
                            </td>
                            <td className="py-2.5 text-right font-mono font-bold text-ink-primary">
                              {formatManagerMoney(
                                item.total_revenue,
                                revenueReport.currency,
                              )}
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              )}
            </section>
          </div>
        </div>
      ) : null}

      {/* Audit Log Viewer */}
      <section
        data-testid="manager-audit-logs"
        className="space-y-3 rounded-xl border border-line-subtle bg-surface-base p-4"
      >
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="text-sm font-bold text-ink-primary">
              Compliance Audit Logs
            </h3>
            <span data-testid="manager-audit-retention-badge">
              <Badge variant="brand" size="sm">
                12-Month Retention (NFR-11)
              </Badge>
            </span>
            <Badge variant="neutral" size="sm">
              Total: {auditTotal}
            </Badge>
            {auditLogs.length > 0 && (
              <span
                data-testid="manager-audit-showing"
                className="text-[11px] text-ink-secondary"
              >
                Showing {visibleAuditLogs.length} of {auditLogs.length}
              </span>
            )}
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <input
              type="search"
              data-testid="manager-audit-search"
              value={auditSearch}
              onChange={(e) => setAuditSearch(e.target.value)}
              placeholder="Search entity, actor, metadata..."
              aria-label="Search audit logs"
              className="w-56 rounded-lg border border-line-subtle bg-surface-elevated px-2.5 py-1.5 text-xs text-ink-primary placeholder:text-ink-secondary/70 focus:border-brand-primary focus:outline-none"
            />
            <select
              data-testid="manager-audit-action-filter"
              value={auditActionFilter}
              aria-label="Filter audit logs by action"
              onChange={(e) => {
                const next = e.target.value;
                onActionFilterChange(next);
                void onApplyFilters({ action: next });
              }}
              className="rounded-lg border border-line-subtle bg-surface-elevated px-2.5 py-1.5 text-xs text-ink-primary focus:border-brand-primary focus:outline-none"
            >
              <option value="">All Actions</option>
              {AUDIT_ACTION_OPTIONS.map((action) => (
                <option key={action} value={action}>
                  {action}
                </option>
              ))}
            </select>
            {hasActiveAuditFilters && (
              <button
                type="button"
                data-testid="manager-audit-clear-filters"
                onClick={() => {
                  setAuditSearch("");
                  if (auditActionFilter) {
                    onActionFilterChange("");
                    void onApplyFilters({ action: "" });
                  }
                }}
                className="rounded-lg border border-line-subtle bg-surface-elevated px-2.5 py-1.5 text-xs font-semibold text-ink-secondary hover:text-ink-primary"
              >
                Clear Filters
              </button>
            )}
            <button
              type="button"
              data-testid="manager-audit-export-csv"
              disabled={isExportingCsv}
              onClick={() => void onExportCsv()}
              className="rounded-lg border border-line-subtle bg-surface-elevated px-3 py-1.5 text-xs font-semibold text-ink-primary hover:bg-surface-muted disabled:opacity-60"
            >
              {isExportingCsv ? "Exporting..." : "Export CSV"}
            </button>
          </div>
        </div>

        {isAuditLoading && auditLogs.length === 0 ? (
          <LoadingState label="Loading audit log entries..." compact />
        ) : auditError && auditLogs.length === 0 ? (
          <ErrorState
            title="Could not load audit logs"
            message={auditError}
            onRetry={() => void onApplyFilters()}
          />
        ) : visibleAuditLogs.length === 0 ? (
          <EmptyState
            title="No audit events found"
            description="Try expanding the date range, clearing search text, or selecting All Actions."
          />
        ) : (
          <div className="overflow-x-auto rounded-xl border border-line-subtle">
            <table className="w-full min-w-[600px] border-collapse text-left text-xs">
              <thead>
                <tr className="border-b border-line-subtle bg-surface-muted text-ink-secondary">
                  <th className="px-3 py-2 font-semibold">Timestamp</th>
                  <th className="px-3 py-2 font-semibold">Action</th>
                  <th className="px-3 py-2 font-semibold">Entity</th>
                  <th className="px-3 py-2 font-semibold">Actor</th>
                  <th className="px-3 py-2 font-semibold">Metadata</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-line-subtle bg-surface-elevated">
                {visibleAuditLogs.map((entry) => {
                  const tsLabel = Number.isFinite(Date.parse(entry.created_at))
                    ? new Date(entry.created_at).toLocaleString([], {
                        month: "short",
                        day: "numeric",
                        hour: "2-digit",
                        minute: "2-digit",
                        second: "2-digit",
                      })
                    : entry.created_at;

                  return (
                    <tr key={entry.id}>
                      <td className="whitespace-nowrap px-3 py-2 font-mono text-[11px] text-ink-secondary">
                        {tsLabel}
                      </td>
                      <td className="whitespace-nowrap px-3 py-2">
                        <Badge variant="brand" size="sm">
                          {entry.action}
                        </Badge>
                      </td>
                      <td className="whitespace-nowrap px-3 py-2 font-mono text-[11px] text-ink-primary">
                        {entry.entity_type}
                        {entry.entity_id
                          ? ` #${entry.entity_id.slice(-6).toUpperCase()}`
                          : ""}
                      </td>
                      <td className="whitespace-nowrap px-3 py-2 font-mono text-[11px] text-ink-secondary">
                        {entry.user_id
                          ? entry.user_id.slice(-8).toUpperCase()
                          : "public/qr"}
                      </td>
                      <td className="max-w-xs truncate px-3 py-2 font-mono text-[11px] text-ink-secondary">
                        {formatAuditMetadataSummary(entry.metadata)}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}
