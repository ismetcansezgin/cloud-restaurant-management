export interface TableGridSkeletonProps {
  count?: number;
  className?: string;
}

/**
 * Responsive shimmer skeleton mirroring the Waiter floor plan table cards (`FR-5`).
 */
export function TableGridSkeleton({
  count = 12,
  className = "",
}: TableGridSkeletonProps) {
  const placeholders = Array.from({ length: count }, (_, idx) => idx);

  return (
    <div
      role="status"
      aria-label="Loading table floor plan"
      className={`grid grid-cols-2 gap-4 sm:grid-cols-3 lg:grid-cols-4 ${className}`}
    >
      {placeholders.map((idx) => (
        <div
          key={idx}
          aria-hidden="true"
          className="animate-pulse rounded-xl border border-line-subtle bg-surface-elevated p-4 shadow-sm"
        >
          <div className="flex items-center justify-between gap-2">
            <div className="h-4 w-20 rounded bg-surface-muted" />
            <div className="h-5 w-16 rounded-full bg-surface-muted" />
          </div>
          <div className="mt-4 space-y-2">
            <div className="h-3 w-24 rounded bg-surface-muted" />
            <div className="h-3 w-16 rounded bg-surface-muted" />
          </div>
        </div>
      ))}
    </div>
  );
}
