import { Badge } from "@/components/ui";
import type { QrFriendlyError } from "@/lib/qrCart";

export interface QrInvalidTokenViewProps {
  error: QrFriendlyError;
  onRetry?: () => void;
  className?: string;
}

/**
 * Friendly, sanitized error screen for invalid, expired, tampered, or rate-limited
 * Customer QR table links (`FR-4`, `NFR-10`). Never exposes stack traces or raw internals.
 */
export function QrInvalidTokenView({
  error,
  onRetry,
  className = "",
}: QrInvalidTokenViewProps) {
  const isInvalidToken = error.kind === "invalid_token";
  const badgeVariant = isInvalidToken
    ? "danger"
    : error.kind === "rate_limited"
      ? "warning"
      : "neutral";
  const badgeLabel = isInvalidToken
    ? "Link Unavailable"
    : error.kind === "rate_limited"
      ? "Please Wait"
      : "Connection Issue";

  return (
    <section
      role="alert"
      data-testid="qr-invalid-token-error"
      data-error-kind={error.kind}
      className={`min-w-0 rounded-2xl border border-line-subtle bg-surface-elevated p-6 text-center shadow-sm sm:p-8 ${className}`}
    >
      <div className="mx-auto flex h-12 w-12 items-center justify-center rounded-full bg-red-100 text-lg font-bold text-red-700 dark:bg-red-950/70 dark:text-red-300">
        !
      </div>

      <div className="mt-4 flex justify-center">
        <Badge variant={badgeVariant} size="sm">
          {badgeLabel}
        </Badge>
      </div>

      <h1 className="mt-3 break-words text-lg font-bold text-ink-primary sm:text-xl">
        {error.title}
      </h1>

      <p className="mx-auto mt-2 max-w-md break-words text-sm leading-relaxed text-ink-secondary">
        {error.message}
      </p>

      {isInvalidToken && (
        <div className="mx-auto mt-5 max-w-md rounded-xl border border-amber-300 bg-amber-50 px-4 py-3 text-left text-xs leading-relaxed text-amber-950 dark:border-amber-700/80 dark:bg-amber-950/50 dark:text-amber-100">
          <p className="font-semibold">What to do next</p>
          <p className="mt-1 opacity-90">
            Please scan the QR code on your table again or ask your waiter for a
            fresh table code.
          </p>
        </div>
      )}

      {error.canRetry && onRetry && (
        <div className="mt-6 flex justify-center">
          <button
            type="button"
            onClick={onRetry}
            className="rounded-xl bg-brand-primary px-5 py-2.5 text-sm font-bold text-brand-contrast hover:opacity-95"
          >
            Try Again
          </button>
        </div>
      )}
    </section>
  );
}
