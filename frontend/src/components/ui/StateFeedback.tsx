import type { ReactNode } from "react";

export interface LoadingStateProps {
  label?: string;
  compact?: boolean;
  className?: string;
}

/**
 * Accessible loading indicator with animated spinner.
 */
export function LoadingState({
  label = "Loading...",
  compact = false,
  className = "",
}: LoadingStateProps) {
  return (
    <div
      role="status"
      aria-live="polite"
      className={`flex items-center justify-center gap-3 rounded-xl border border-line-subtle bg-surface-elevated text-sm text-ink-secondary ${
        compact ? "px-4 py-3" : "px-6 py-10"
      } ${className}`}
    >
      <span
        aria-hidden="true"
        className="h-5 w-5 animate-spin rounded-full border-2 border-line-subtle border-t-brand-primary"
      />
      <span className="font-medium text-ink-primary">{label}</span>
    </div>
  );
}

export interface ErrorStateProps {
  title?: string;
  message: string;
  onRetry?: () => void;
  retryLabel?: string;
  className?: string;
}

/**
 * High-contrast error alert panel with optional retry action.
 */
export function ErrorState({
  title = "Something went wrong",
  message,
  onRetry,
  retryLabel = "Try Again",
  className = "",
}: ErrorStateProps) {
  return (
    <div
      role="alert"
      className={`rounded-xl border border-red-300 bg-red-50 px-5 py-4 text-red-950 dark:border-red-700/80 dark:bg-red-950/60 dark:text-red-100 ${className}`}
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <p className="text-sm font-semibold">{title}</p>
          <p className="mt-1 text-xs opacity-90 sm:text-sm">{message}</p>
        </div>
        {onRetry && (
          <button
            type="button"
            onClick={onRetry}
            className="rounded-lg border border-red-400 bg-white/80 px-3 py-1.5 text-xs font-semibold text-red-900 hover:bg-white dark:border-red-600 dark:bg-red-900/60 dark:text-red-100 dark:hover:bg-red-900"
          >
            {retryLabel}
          </button>
        )}
      </div>
    </div>
  );
}

export interface EmptyStateProps {
  title: string;
  description?: string;
  action?: ReactNode;
  className?: string;
}

/**
 * Clean placeholder state when a list, queue, or report range has no records.
 */
export function EmptyState({
  title,
  description,
  action,
  className = "",
}: EmptyStateProps) {
  return (
    <div
      className={`flex flex-col items-center justify-center rounded-xl border border-dashed border-line-subtle bg-surface-muted/60 px-6 py-8 text-center ${className}`}
    >
      <p className="text-sm font-semibold text-ink-primary">{title}</p>
      {description && (
        <p className="mt-1 max-w-md text-xs text-ink-secondary sm:text-sm">
          {description}
        </p>
      )}
      {action && <div className="mt-4">{action}</div>}
    </div>
  );
}
