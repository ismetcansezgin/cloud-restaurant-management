export type ToastVariant = "info" | "success" | "warning" | "error";

export interface ToastItem {
  id: string;
  title: string;
  description?: string;
  variant: ToastVariant;
  durationMs: number;
}

export interface ToastInput {
  title: string;
  description?: string;
  variant?: ToastVariant;
  durationMs?: number;
}

export const MAX_VISIBLE_TOASTS = 4;
export const DEFAULT_TOAST_DURATION_MS = 4500;

let fallbackCounter = 0;

function defaultIdFactory(): string {
  if (
    typeof globalThis.crypto !== "undefined" &&
    typeof globalThis.crypto.randomUUID === "function"
  ) {
    return globalThis.crypto.randomUUID();
  }
  fallbackCounter += 1;
  return `toast-${fallbackCounter}`;
}

/**
 * Append a toast item and keep at most `MAX_VISIBLE_TOASTS` newest items.
 */
export function enqueueToast(
  queue: readonly ToastItem[],
  input: ToastInput,
  idFactory: () => string = defaultIdFactory,
): { nextQueue: ToastItem[]; item: ToastItem } {
  const item: ToastItem = {
    id: idFactory(),
    title: input.title,
    description: input.description,
    variant: input.variant ?? "info",
    durationMs: input.durationMs ?? DEFAULT_TOAST_DURATION_MS,
  };
  const combined = [...queue, item];
  const nextQueue =
    combined.length > MAX_VISIBLE_TOASTS
      ? combined.slice(combined.length - MAX_VISIBLE_TOASTS)
      : combined;
  return { nextQueue, item };
}

/**
 * Remove a single toast from the queue by ID.
 */
export function dismissToastById(
  queue: readonly ToastItem[],
  id: string,
): ToastItem[] {
  return queue.filter((toast) => toast.id !== id);
}
