import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import {
  dismissToastById,
  enqueueToast,
  type ToastInput,
  type ToastItem,
  type ToastVariant,
} from "@/lib/toastQueue";

interface ToastContextValue {
  toasts: readonly ToastItem[];
  showToast: (input: ToastInput) => string;
  dismissToast: (id: string) => void;
  clearToasts: () => void;
}

const VARIANT_STYLES: Record<ToastVariant, string> = {
  info: "border-blue-300 bg-blue-50 text-blue-950 dark:border-blue-700 dark:bg-blue-950/90 dark:text-blue-100",
  success:
    "border-emerald-300 bg-emerald-50 text-emerald-950 dark:border-emerald-700 dark:bg-emerald-950/90 dark:text-emerald-100",
  warning:
    "border-amber-300 bg-amber-50 text-amber-950 dark:border-amber-700 dark:bg-amber-950/90 dark:text-amber-100",
  error:
    "border-red-300 bg-red-50 text-red-950 dark:border-red-700 dark:bg-red-950/90 dark:text-red-100",
};

const ToastContext = createContext<ToastContextValue | null>(null);

/**
 * Provides global toast notifications with automatic timer cleanup and cap eviction.
 */
export function ToastProvider({ children }: { children: ReactNode }) {
  const [toasts, setToasts] = useState<ToastItem[]>([]);
  const timersRef = useRef<Map<string, number>>(new Map());

  const clearTimer = useCallback((id: string) => {
    const timer = timersRef.current.get(id);
    if (timer !== undefined) {
      window.clearTimeout(timer);
      timersRef.current.delete(id);
    }
  }, []);

  const dismissToast = useCallback(
    (id: string) => {
      clearTimer(id);
      setToasts((prev) => dismissToastById(prev, id));
    },
    [clearTimer],
  );

  const clearToasts = useCallback(() => {
    for (const timer of timersRef.current.values()) {
      window.clearTimeout(timer);
    }
    timersRef.current.clear();
    setToasts([]);
  }, []);

  const showToast = useCallback(
    (input: ToastInput): string => {
      let created: ToastItem | null = null;
      setToasts((prev) => {
        const { nextQueue, item } = enqueueToast(prev, input);
        created = item;

        const retainedIds = new Set(nextQueue.map((t) => t.id));
        for (const existing of prev) {
          if (!retainedIds.has(existing.id)) {
            clearTimer(existing.id);
          }
        }
        return nextQueue;
      });

      const toastItem = created as ToastItem | null;
      if (!toastItem) return "";

      if (toastItem.durationMs > 0) {
        const timer = window.setTimeout(() => {
          dismissToast(toastItem.id);
        }, toastItem.durationMs);
        timersRef.current.set(toastItem.id, timer);
      }

      return toastItem.id;
    },
    [clearTimer, dismissToast],
  );

  useEffect(() => clearToasts, [clearToasts]);

  const contextValue = useMemo<ToastContextValue>(
    () => ({ toasts, showToast, dismissToast, clearToasts }),
    [toasts, showToast, dismissToast, clearToasts],
  );

  return (
    <ToastContext.Provider value={contextValue}>
      {children}
      <div
        aria-live="polite"
        aria-label="Notifications"
        className="pointer-events-none fixed inset-x-3 bottom-4 z-50 flex flex-col gap-2 pb-safe sm:inset-x-auto sm:right-4 sm:w-full sm:max-w-sm"
      >
        {toasts.map((toast) => (
          <div
            key={toast.id}
            role={toast.variant === "error" ? "alert" : "status"}
            className={`pointer-events-auto flex items-start justify-between gap-3 rounded-lg border px-4 py-3 text-sm shadow-lg ${VARIANT_STYLES[toast.variant]}`}
          >
            <div className="min-w-0">
              <p className="font-semibold leading-snug">{toast.title}</p>
              {toast.description && (
                <p className="mt-0.5 text-xs opacity-90">
                  {toast.description}
                </p>
              )}
            </div>
            <button
              type="button"
              onClick={() => dismissToast(toast.id)}
              aria-label={`Dismiss ${toast.title}`}
              className="min-h-[32px] min-w-[32px] shrink-0 rounded px-1.5 py-0.5 text-xs font-semibold opacity-80 hover:opacity-100"
            >
              ✕
            </button>
          </div>
        ))}
      </div>
    </ToastContext.Provider>
  );
}

/**
 * Access global toast notification helpers inside `<ToastProvider>`.
 */
export function useToast(): ToastContextValue {
  const ctx = useContext(ToastContext);
  if (!ctx) {
    throw new Error("useToast must be used within a ToastProvider");
  }
  return ctx;
}
