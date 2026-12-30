import { useCallback, useEffect, useRef, useState } from "react";
import { useToast } from "@/components/ui";
import { ApiClientError } from "@/lib/apiClient";
import { qrApi } from "@/lib/apiEndpoints";
import { generateIdempotencyKey } from "@/lib/apiSmoke";
import {
  PREVIEW_QR_MENU,
  QR_NETWORK_ERROR_MESSAGE,
  QR_ORDER_CONFIRMED_MESSAGE,
  QR_RATE_LIMIT_MESSAGE,
  QR_SOLD_OUT_MESSAGE,
  QR_STATUS_POLL_INTERVAL_MS,
  addItemToQrCart,
  buildQrOrderPayload,
  buildQrTrackedOrdersStorageKey,
  classifyQrError,
  createTrackedOrderFromResponse,
  formatCentsToDecimal,
  isQrDemoToken,
  markQrMenuItemSoldOut,
  mergeQrOrderStatusUpdate,
  parsePriceToCents,
  pruneSoldOutItemsFromQrCart,
  removeQrCartItem,
  shouldPollQrOrders,
  updateQrCartItemNotes,
  updateQrCartItemQuantity,
  type QrCartItem,
  type QrFriendlyError,
  type QrTrackedOrder,
} from "@/lib/qrCart";
import type {
  OrderResponse,
  QrMenuItemDto,
  QrMenuResponse,
} from "@/types/api";

export type QrOrderingMode = "live" | "preview";

export interface UseQrOrderingOptions {
  token: string | undefined;
}

export interface UseQrOrderingResult {
  mode: QrOrderingMode;
  menu: QrMenuResponse | null;
  cart: QrCartItem[];
  trackedOrders: QrTrackedOrder[];
  isLoadingMenu: boolean;
  isRefreshingMenu: boolean;
  friendlyError: QrFriendlyError | null;
  isSubmittingOrder: boolean;
  submitError: string | null;
  confirmationMessage: string | null;
  isPollingStatus: boolean;
  isRefreshingStatus: boolean;
  refreshMenu: (options?: { silent?: boolean }) => Promise<void>;
  refreshOrderStatuses: (options?: { silent?: boolean }) => Promise<void>;
  addItem: (item: QrMenuItemDto) => void;
  updateQuantity: (menuItemId: string, nextQuantity: number) => void;
  updateNotes: (menuItemId: string, notes: string) => void;
  removeItem: (menuItemId: string) => void;
  clearCart: () => void;
  confirmOrder: () => Promise<void>;
  dismissConfirmation: () => void;
}

function readTrackedOrdersFromStorage(storageKey: string): QrTrackedOrder[] {
  if (typeof window === "undefined") {
    return [];
  }
  try {
    const raw = window.sessionStorage.getItem(storageKey);
    if (!raw) return [];
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.filter(
      (entry): entry is QrTrackedOrder =>
        typeof entry === "object" &&
        entry !== null &&
        typeof (entry as QrTrackedOrder).order_id === "string" &&
        typeof (entry as QrTrackedOrder).status === "string" &&
        Array.isArray((entry as QrTrackedOrder).items),
    );
  } catch {
    return [];
  }
}

function writeTrackedOrdersToStorage(
  storageKey: string,
  orders: readonly QrTrackedOrder[],
): void {
  if (typeof window === "undefined") {
    return;
  }
  try {
    window.sessionStorage.setItem(storageKey, JSON.stringify(orders));
  } catch {
    // Ignore storage quota or private-browsing failures (iOS Safari safe).
  }
}

function isInvalidTokenStatus(status: number): boolean {
  return status === 400 || status === 401 || status === 403 || status === 404;
}

/**
 * Zero-login Customer QR Self-Ordering controller (`FR-4`, `FR-6`, `US-3`, `NFR-10`, `NFR-12`):
 * fetches `/api/v1/qr/{token}/menu`, submits orders with stable `Idempotency-Key`,
 * handles `409` sold-out races, sanitizes invalid/tampered QR token errors, and polls
 * `/api/v1/qr/{token}/orders/{order_id}` for live order status updates.
 */
export function useQrOrdering({
  token,
}: UseQrOrderingOptions): UseQrOrderingResult {
  const { showToast } = useToast();
  const normalizedToken = (token ?? "").trim();
  const mode: QrOrderingMode = isQrDemoToken(normalizedToken)
    ? "preview"
    : "live";
  const storageKey = buildQrTrackedOrdersStorageKey(
    normalizedToken || "missing",
  );

  const [menu, setMenu] = useState<QrMenuResponse | null>(
    mode === "preview" ? PREVIEW_QR_MENU : null,
  );
  const [cart, setCart] = useState<QrCartItem[]>([]);
  const [trackedOrders, setTrackedOrders] = useState<QrTrackedOrder[]>([]);
  const [isLoadingMenu, setIsLoadingMenu] = useState(mode === "live");
  const [isRefreshingMenu, setIsRefreshingMenu] = useState(false);
  const [friendlyError, setFriendlyError] = useState<QrFriendlyError | null>(
    null,
  );
  const [isSubmittingOrder, setIsSubmittingOrder] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [confirmationMessage, setConfirmationMessage] = useState<string | null>(
    null,
  );
  const [isRefreshingStatus, setIsRefreshingStatus] = useState(false);

  const mountedRef = useRef(true);
  const submittingOrderRef = useRef(false);
  const menuFetchSeqRef = useRef(0);
  const idempotencyKeyRef = useRef<string | null>(null);
  const cartRef = useRef<QrCartItem[]>(cart);
  cartRef.current = cart;
  const trackedOrdersRef = useRef<QrTrackedOrder[]>(trackedOrders);
  trackedOrdersRef.current = trackedOrders;
  const previewOrderCounterRef = useRef(0);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const persistTrackedOrders = useCallback(
    (nextOrders: QrTrackedOrder[]) => {
      setTrackedOrders(nextOrders);
      trackedOrdersRef.current = nextOrders;
      writeTrackedOrdersToStorage(storageKey, nextOrders);
    },
    [storageKey],
  );

  const refreshMenu = useCallback(
    async (options: { silent?: boolean } = {}) => {
      if (mode === "preview") {
        setMenu(PREVIEW_QR_MENU);
        setFriendlyError(null);
        setIsLoadingMenu(false);
        setIsRefreshingMenu(false);
        return;
      }

      if (!normalizedToken) {
        setMenu(null);
        setFriendlyError(classifyQrError(401));
        setIsLoadingMenu(false);
        setIsRefreshingMenu(false);
        return;
      }

      const seq = ++menuFetchSeqRef.current;
      if (!options.silent) {
        setIsLoadingMenu((prev) => prev || menu === null);
      }
      setIsRefreshingMenu(true);

      try {
        const nextMenu = await qrApi.getMenu(normalizedToken);
        if (!mountedRef.current || seq !== menuFetchSeqRef.current) return;

        setMenu(nextMenu);
        setFriendlyError(null);

        const pruned = pruneSoldOutItemsFromQrCart(
          cartRef.current,
          nextMenu.items,
        );
        if (pruned.removedNames.length > 0) {
          setCart(pruned.items);
          cartRef.current = pruned.items;
          idempotencyKeyRef.current = null;
          showToast({
            title: QR_SOLD_OUT_MESSAGE,
            description: `Removed from cart: ${pruned.removedNames.join(", ")}.`,
            variant: "warning",
          });
        }
      } catch (err: unknown) {
        if (!mountedRef.current || seq !== menuFetchSeqRef.current) return;
        const status = err instanceof ApiClientError ? err.status : 0;
        setFriendlyError(classifyQrError(status));
        if (isInvalidTokenStatus(status)) {
          setMenu(null);
        }
      } finally {
        if (mountedRef.current && seq === menuFetchSeqRef.current) {
          setIsLoadingMenu(false);
          setIsRefreshingMenu(false);
        }
      }
    },
    [menu, mode, normalizedToken, showToast],
  );

  // Reset state and load menu whenever route token changes.
  useEffect(() => {
    idempotencyKeyRef.current = null;
    setCart([]);
    cartRef.current = [];
    setSubmitError(null);
    setConfirmationMessage(null);

    const restored = readTrackedOrdersFromStorage(storageKey);
    setTrackedOrders(restored);
    trackedOrdersRef.current = restored;

    if (mode === "preview") {
      setMenu(PREVIEW_QR_MENU);
      setFriendlyError(null);
      setIsLoadingMenu(false);
      setIsRefreshingMenu(false);
      return;
    }

    if (!normalizedToken) {
      setMenu(null);
      setFriendlyError(classifyQrError(401));
      setIsLoadingMenu(false);
      setIsRefreshingMenu(false);
      return;
    }

    setFriendlyError(null);
    setIsLoadingMenu(true);
    const seq = ++menuFetchSeqRef.current;

    void qrApi
      .getMenu(normalizedToken)
      .then((nextMenu) => {
        if (!mountedRef.current || seq !== menuFetchSeqRef.current) return;
        setMenu(nextMenu);
        setFriendlyError(null);
      })
      .catch((err: unknown) => {
        if (!mountedRef.current || seq !== menuFetchSeqRef.current) return;
        const status = err instanceof ApiClientError ? err.status : 0;
        setMenu(null);
        setFriendlyError(classifyQrError(status));
      })
      .finally(() => {
        if (mountedRef.current && seq === menuFetchSeqRef.current) {
          setIsLoadingMenu(false);
          setIsRefreshingMenu(false);
        }
      });
  }, [mode, normalizedToken, storageKey]);

  const refreshOrderStatuses = useCallback(
    async (options: { silent?: boolean } = {}) => {
      if (mode !== "live" || !normalizedToken) {
        return;
      }

      const activeOrders = trackedOrdersRef.current.filter(
        (order) =>
          order.status !== "delivered" &&
          order.status !== "paid" &&
          order.status !== "cancelled",
      );
      if (activeOrders.length === 0) {
        return;
      }

      if (!options.silent) {
        setIsRefreshingStatus(true);
      }

      try {
        const results = await Promise.allSettled(
          activeOrders.map((order) =>
            qrApi.getOrderStatus(normalizedToken, order.order_id),
          ),
        );
        if (!mountedRef.current) return;

        let nextOrders = trackedOrdersRef.current;
        let sawInvalidToken = false;
        const newlyReadyIds: string[] = [];

        for (const result of results) {
          if (result.status === "fulfilled") {
            const update = result.value;
            const prev = nextOrders.find(
              (order) => order.order_id === update.order_id,
            );
            if (prev && prev.status !== "ready" && update.status === "ready") {
              newlyReadyIds.push(update.order_id);
            }
            nextOrders = mergeQrOrderStatusUpdate(nextOrders, update);
          } else if (
            result.reason instanceof ApiClientError &&
            result.reason.status === 401
          ) {
            sawInvalidToken = true;
          }
        }

        if (nextOrders !== trackedOrdersRef.current) {
          persistTrackedOrders(nextOrders);
        }

        if (newlyReadyIds.length > 0) {
          showToast({
            title: "Your order is ready!",
            description: "A waiter will bring your dishes to the table shortly.",
            variant: "success",
          });
        }

        if (sawInvalidToken) {
          setMenu(null);
          setFriendlyError(classifyQrError(401));
        }
      } finally {
        if (mountedRef.current && !options.silent) {
          setIsRefreshingStatus(false);
        }
      }
    },
    [mode, normalizedToken, persistTrackedOrders, showToast],
  );

  const isPollingStatus =
    mode === "live" && !friendlyError && shouldPollQrOrders(trackedOrders);

  useEffect(() => {
    if (!isPollingStatus) {
      return;
    }

    const timerId = window.setInterval(() => {
      void refreshOrderStatuses({ silent: true });
    }, QR_STATUS_POLL_INTERVAL_MS);

    return () => {
      window.clearInterval(timerId);
    };
  }, [isPollingStatus, refreshOrderStatuses]);

  const addItem = useCallback(
    (item: QrMenuItemDto) => {
      const result = addItemToQrCart(cartRef.current, item);
      setCart(result.items);
      cartRef.current = result.items;
      if (result.error) {
        showToast({
          title: result.error,
          description: `${item.name} cannot be ordered right now.`,
          variant: "warning",
        });
      } else {
        idempotencyKeyRef.current = null;
        setSubmitError(null);
      }
    },
    [showToast],
  );

  const updateQuantity = useCallback(
    (menuItemId: string, nextQuantity: number) => {
      const next = updateQrCartItemQuantity(
        cartRef.current,
        menuItemId,
        nextQuantity,
      );
      setCart(next);
      cartRef.current = next;
      idempotencyKeyRef.current = null;
      setSubmitError(null);
    },
    [],
  );

  const updateNotes = useCallback((menuItemId: string, notes: string) => {
    const next = updateQrCartItemNotes(cartRef.current, menuItemId, notes);
    setCart(next);
    cartRef.current = next;
    idempotencyKeyRef.current = null;
    setSubmitError(null);
  }, []);

  const removeItem = useCallback((menuItemId: string) => {
    const next = removeQrCartItem(cartRef.current, menuItemId);
    setCart(next);
    cartRef.current = next;
    idempotencyKeyRef.current = null;
    setSubmitError(null);
  }, []);

  const clearCart = useCallback(() => {
    setCart([]);
    cartRef.current = [];
    idempotencyKeyRef.current = null;
    setSubmitError(null);
  }, []);

  const confirmOrder = useCallback(async () => {
    if (submittingOrderRef.current || isSubmittingOrder) {
      return;
    }
    const payload = buildQrOrderPayload(cartRef.current);
    if (payload.items.length === 0) {
      return;
    }

    if (mode === "preview") {
      previewOrderCounterRef.current += 1;
      const nowIso = new Date().toISOString();
      let subtotalCents = 0;
      const items = cartRef.current.map((line) => {
        const lineCents = parsePriceToCents(line.price) * line.quantity;
        subtotalCents += lineCents;
        return {
          menu_item_id: line.menu_item_id,
          name: line.name,
          quantity: line.quantity,
          unit_price: line.price,
          line_total: formatCentsToDecimal(lineCents),
          notes: line.notes.trim() || null,
        };
      });

      const synthetic: OrderResponse = {
        order_id: `demo-order-${String(previewOrderCounterRef.current).padStart(4, "0")}`,
        tenant_id: "00000000-0000-4000-8000-000000000001",
        table_id: PREVIEW_QR_MENU.table_id,
        table_number: PREVIEW_QR_MENU.table_number,
        table_name: PREVIEW_QR_MENU.table_name,
        source: "qr",
        status: "pending",
        items,
        subtotal: formatCentsToDecimal(subtotalCents),
        currency: PREVIEW_QR_MENU.currency,
        message: QR_ORDER_CONFIRMED_MESSAGE,
        created_at: nowIso,
      };

      const tracked = createTrackedOrderFromResponse(synthetic);
      persistTrackedOrders([tracked, ...trackedOrdersRef.current]);
      setCart([]);
      cartRef.current = [];
      setSubmitError(null);
      setConfirmationMessage(QR_ORDER_CONFIRMED_MESSAGE);
      showToast({
        title: QR_ORDER_CONFIRMED_MESSAGE,
        description: `${payload.items.length} dish line(s) queued for ${PREVIEW_QR_MENU.table_name}.`,
        variant: "success",
      });
      return;
    }

    if (!normalizedToken) {
      setMenu(null);
      setFriendlyError(classifyQrError(401));
      return;
    }

    submittingOrderRef.current = true;
    setIsSubmittingOrder(true);
    setSubmitError(null);
    const idempotencyKey =
      idempotencyKeyRef.current ?? generateIdempotencyKey();
    idempotencyKeyRef.current = idempotencyKey;

    try {
      const response = await qrApi.createOrder(
        normalizedToken,
        payload,
        idempotencyKey,
      );
      if (!mountedRef.current) return;

      const confirmedMsg = response.message || QR_ORDER_CONFIRMED_MESSAGE;
      const tracked = createTrackedOrderFromResponse(response);
      persistTrackedOrders([tracked, ...trackedOrdersRef.current]);
      setCart([]);
      cartRef.current = [];
      idempotencyKeyRef.current = null;
      setSubmitError(null);
      setConfirmationMessage(confirmedMsg);
      showToast({
        title: confirmedMsg,
        description: `Order #${response.order_id.slice(-6).toUpperCase()} sent for ${response.table_name}.`,
        variant: "success",
      });
    } catch (err: unknown) {
      if (!mountedRef.current) return;

      if (err instanceof ApiClientError) {
        const soldOutId =
          typeof err.payload?.menu_item_id === "string"
            ? err.payload.menu_item_id
            : null;
        const isSoldOutError =
          err.status === 409 ||
          (err.status === 400 &&
            (Boolean(soldOutId) ||
              err.message.toLowerCase().includes("sold out")));

        if (isSoldOutError) {
          let actuallySoldOut = true;
          if (soldOutId) {
            try {
              const freshMenu = await qrApi.getMenu(normalizedToken);
              if (mountedRef.current) {
                setMenu(freshMenu);
                setFriendlyError(null);
              }
              const freshItem = freshMenu.items.find(
                (item) => item.id === soldOutId,
              );
              if (freshItem && !freshItem.is_sold_out) {
                actuallySoldOut = false;
              }
            } catch {
              actuallySoldOut = true;
            }
          } else {
            void refreshMenu({ silent: true });
          }

          if (!mountedRef.current) return;

          idempotencyKeyRef.current = null;
          if (soldOutId && actuallySoldOut) {
            setMenu((prev) => markQrMenuItemSoldOut(prev, soldOutId));
            const nextCart = removeQrCartItem(cartRef.current, soldOutId);
            setCart(nextCart);
            cartRef.current = nextCart;
            setSubmitError(QR_SOLD_OUT_MESSAGE);
            showToast({
              title: QR_SOLD_OUT_MESSAGE,
              description: "The menu has been refreshed with current stock.",
              variant: "warning",
            });
          } else if (soldOutId && !actuallySoldOut) {
            const insufficientMsg =
              "Not enough stock available for the requested quantity. Please lower the quantity and try again.";
            setSubmitError(insufficientMsg);
            showToast({
              title: "Insufficient stock",
              description: insufficientMsg,
              variant: "warning",
            });
          } else {
            setSubmitError(QR_SOLD_OUT_MESSAGE);
            showToast({
              title: QR_SOLD_OUT_MESSAGE,
              description: "The menu has been refreshed with current stock.",
              variant: "warning",
            });
          }
          return;
        }

        if (err.status === 401 || err.status === 403 || err.status === 404) {
          setMenu(null);
          setFriendlyError(classifyQrError(err.status));
          return;
        }

        if (err.status === 400) {
          setSubmitError(
            "Unable to submit your order. Please review your cart and try again.",
          );
          return;
        }

        if (err.status === 429) {
          setSubmitError(QR_RATE_LIMIT_MESSAGE);
          return;
        }
      }

      setSubmitError(QR_NETWORK_ERROR_MESSAGE);
    } finally {
      submittingOrderRef.current = false;
      if (mountedRef.current) {
        setIsSubmittingOrder(false);
      }
    }
  }, [
    isSubmittingOrder,
    mode,
    normalizedToken,
    persistTrackedOrders,
    refreshMenu,
    showToast,
  ]);

  const dismissConfirmation = useCallback(() => {
    setConfirmationMessage(null);
  }, []);

  return {
    mode,
    menu,
    cart,
    trackedOrders,
    isLoadingMenu,
    isRefreshingMenu,
    friendlyError,
    isSubmittingOrder,
    submitError,
    confirmationMessage,
    isPollingStatus,
    isRefreshingStatus,
    refreshMenu,
    refreshOrderStatuses,
    addItem,
    updateQuantity,
    updateNotes,
    removeItem,
    clearCart,
    confirmOrder,
    dismissConfirmation,
  };
}
