import type { TableStatus } from "@/types/api";

const TABLE_STATUS_CONFIG: Record<
  TableStatus,
  { label: string; dotClass: string; badgeClass: string }
> = {
  empty: {
    label: "Empty",
    dotClass: "bg-emerald-500",
    badgeClass:
      "bg-table-emptyBg text-table-emptyFg border-table-emptyBorder",
  },
  occupied: {
    label: "Occupied",
    dotClass: "bg-blue-500",
    badgeClass:
      "bg-table-occupiedBg text-table-occupiedFg border-table-occupiedBorder",
  },
  awaiting_order: {
    label: "Awaiting Order",
    dotClass: "bg-amber-500",
    badgeClass:
      "bg-table-awaitingBg text-table-awaitingFg border-table-awaitingBorder",
  },
};

interface TableStatusBadgeProps {
  status: TableStatus;
  className?: string;
}

/**
 * High-contrast color-coded table status badge (FR-5).
 */
export function TableStatusBadge({
  status,
  className = "",
}: TableStatusBadgeProps) {
  const config = TABLE_STATUS_CONFIG[status];
  return (
    <span
      className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-xs font-semibold tracking-wide ${config.badgeClass} ${className}`}
    >
      <span
        aria-hidden="true"
        className={`h-2 w-2 rounded-full ${config.dotClass}`}
      />
      {config.label}
    </span>
  );
}
