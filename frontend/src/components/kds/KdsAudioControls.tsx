import { Badge, type BadgeVariant } from "@/components/ui";
import type { KdsAudioState } from "@/lib/kdsAudioAlert";

export interface KdsAudioControlsProps {
  muted: boolean;
  audioState: KdsAudioState;
  onToggleMute: () => void;
  onUnlockAudio: () => void;
  onTestChime: () => void;
  className?: string;
}

function resolveStatusBadge(
  muted: boolean,
  audioState: KdsAudioState,
): { label: string; variant: BadgeVariant } {
  if (muted) {
    return { label: "Muted", variant: "neutral" };
  }
  if (audioState === "unsupported") {
    return { label: "Audio Unsupported", variant: "danger" };
  }
  if (audioState === "unlocked") {
    return { label: "Sound On", variant: "success" };
  }
  return { label: "Audio Locked", variant: "warning" };
}

/**
 * Kitchen Display sound alert toolbar with autoplay unlock banner and mute/unmute toggle.
 */
export function KdsAudioControls({
  muted,
  audioState,
  onToggleMute,
  onUnlockAudio,
  onTestChime,
  className = "",
}: KdsAudioControlsProps) {
  const statusBadge = resolveStatusBadge(muted, audioState);
  const showAutoplayBanner = !muted && audioState === "locked";

  return (
    <div className={`space-y-3 ${className}`}>
      {showAutoplayBanner && (
        <div
          role="region"
          aria-label="Kitchen audio unlock prompt"
          className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-amber-300 bg-amber-50 px-4 py-3 text-xs text-amber-950 dark:border-amber-700/80 dark:bg-amber-950/60 dark:text-amber-100"
        >
          <div>
            <p className="font-bold">Browser audio requires a click to start</p>
            <p className="mt-0.5 opacity-90">
              Unlock Web Audio chimes so incoming kitchen tickets play an alert
              immediately.
            </p>
          </div>
          <button
            type="button"
            onClick={onUnlockAudio}
            className="rounded-lg bg-amber-600 px-3.5 py-2 text-xs font-bold text-white shadow-sm hover:bg-amber-700"
          >
            Enable Kitchen Sound Alerts
          </button>
        </div>
      )}

      <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-line-subtle bg-surface-muted/70 px-4 py-2.5">
        <div className="flex flex-wrap items-center gap-2">
          <Badge dot variant={statusBadge.variant} size="sm">
            {statusBadge.label}
          </Badge>
          <span className="text-xs text-ink-secondary">
            {muted
              ? "Audio alerts are muted for this kitchen display."
              : audioState === "unlocked"
                ? "New tickets play a 2-tone Web Audio chime automatically."
                : audioState === "unsupported"
                  ? "Web Audio API unavailable in this environment."
                  : "Click Enable Kitchen Sound Alerts or Test Chime to unlock audio."}
          </span>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={onToggleMute}
            aria-pressed={muted}
            className={`rounded-lg border px-3 py-1.5 text-xs font-semibold transition-colors ${
              muted
                ? "border-amber-300 bg-amber-50 text-amber-900 dark:border-amber-700 dark:bg-amber-950/60 dark:text-amber-200"
                : "border-line-subtle bg-surface-elevated text-ink-primary hover:bg-surface-muted"
            }`}
          >
            {muted ? "Unmute Alerts" : "Mute Alerts"}
          </button>

          <button
            type="button"
            onClick={onTestChime}
            disabled={audioState === "unsupported"}
            className="rounded-lg border border-line-subtle bg-surface-elevated px-3 py-1.5 text-xs font-semibold text-ink-primary hover:bg-surface-muted disabled:cursor-not-allowed disabled:opacity-50"
          >
            Test Chime
          </button>
        </div>
      </div>
    </div>
  );
}
