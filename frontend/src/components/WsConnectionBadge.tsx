import { useRealtime } from "@/context/RealtimeContext";
import {
  getWsIndicatorMeta,
  type WsIndicatorTone,
} from "@/lib/realtimeStore";

const TONE_CONTAINER_CLASSES: Record<WsIndicatorTone, string> = {
  emerald:
    "border-emerald-300 bg-emerald-50 text-emerald-900 dark:border-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-200",
  blue: "border-blue-300 bg-blue-50 text-blue-900 dark:border-blue-700 dark:bg-blue-950/60 dark:text-blue-200",
  amber:
    "border-amber-300 bg-amber-50 text-amber-900 dark:border-amber-700 dark:bg-amber-950/60 dark:text-amber-200",
  red: "border-red-300 bg-red-50 text-red-900 dark:border-red-700 dark:bg-red-950/60 dark:text-red-200",
  slate:
    "border-line-subtle bg-surface-muted text-ink-secondary",
};

const TONE_DOT_CLASSES: Record<WsIndicatorTone, string> = {
  emerald: "bg-emerald-500",
  blue: "bg-blue-500",
  amber: "bg-amber-500",
  red: "bg-red-500",
  slate: "bg-slate-400 dark:bg-slate-500",
};

/**
 * Header live WebSocket connection status indicator backed by `RealtimeContext`.
 */
export function WsConnectionBadge() {
  const { status, reconnectAttempt, lastError, activeChannels, reconnect } =
    useRealtime();
  const meta = getWsIndicatorMeta(status, reconnectAttempt, lastError);
  const channelsSummary = activeChannels.join(", ") || "none";

  return (
    <div
      data-testid="ws-connection-badge"
      data-ws-status={status}
      role="status"
      aria-live="polite"
      title={`${meta.detail} (${channelsSummary})`}
      className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-xs font-semibold transition-colors ${TONE_CONTAINER_CLASSES[meta.tone]}`}
    >
      <span
        aria-hidden="true"
        className={`h-2 w-2 rounded-full ${TONE_DOT_CLASSES[meta.tone]} ${
          meta.pulse ? "animate-pulse" : ""
        }`}
      />
      <span className="hidden sm:inline">{meta.label}</span>
      <span className="sm:hidden">{meta.shortLabel}</span>

      {meta.canReconnect && (
        <button
          type="button"
          onClick={reconnect}
          className="ml-0.5 rounded-full border border-current/25 px-1.5 py-0.5 text-[10px] font-semibold leading-none hover:opacity-80"
        >
          Reconnect
        </button>
      )}
    </div>
  );
}
