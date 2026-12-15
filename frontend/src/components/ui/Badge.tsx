import type { ReactNode } from "react";

export type BadgeVariant =
  | "neutral"
  | "brand"
  | "success"
  | "info"
  | "warning"
  | "danger";

export type BadgeSize = "sm" | "md";

const VARIANT_CLASSES: Record<
  BadgeVariant,
  { pill: string; dot: string }
> = {
  neutral: {
    pill: "border-line-subtle bg-surface-muted text-ink-secondary",
    dot: "bg-slate-400",
  },
  brand: {
    pill: "border-teal-300 bg-teal-50 text-teal-900 dark:border-teal-700 dark:bg-teal-950/60 dark:text-teal-200",
    dot: "bg-teal-500",
  },
  success: {
    pill: "border-table-emptyBorder bg-table-emptyBg text-table-emptyFg",
    dot: "bg-emerald-500",
  },
  info: {
    pill: "border-table-occupiedBorder bg-table-occupiedBg text-table-occupiedFg",
    dot: "bg-blue-500",
  },
  warning: {
    pill: "border-table-awaitingBorder bg-table-awaitingBg text-table-awaitingFg",
    dot: "bg-amber-500",
  },
  danger: {
    pill: "border-red-300 bg-red-50 text-red-900 dark:border-red-700 dark:bg-red-950/60 dark:text-red-200",
    dot: "bg-red-500",
  },
};

const SIZE_CLASSES: Record<BadgeSize, string> = {
  sm: "px-2 py-0.5 text-[11px]",
  md: "px-2.5 py-0.5 text-xs",
};

export interface BadgeProps {
  variant?: BadgeVariant;
  size?: BadgeSize;
  dot?: boolean;
  className?: string;
  children: ReactNode;
}

/**
 * High-contrast status and metadata badge primitive supporting Light & Dark themes.
 */
export function Badge({
  variant = "neutral",
  size = "md",
  dot = false,
  className = "",
  children,
}: BadgeProps) {
  const styles = VARIANT_CLASSES[variant];
  return (
    <span
      className={`inline-flex items-center gap-1.5 rounded-full border font-semibold tracking-wide ${styles.pill} ${SIZE_CLASSES[size]} ${className}`}
    >
      {dot && (
        <span
          aria-hidden="true"
          className={`h-1.5 w-1.5 rounded-full ${styles.dot}`}
        />
      )}
      {children}
    </span>
  );
}
