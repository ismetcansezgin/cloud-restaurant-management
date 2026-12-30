import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useToast } from "@/components/ui";
import { useAuth } from "@/context/AuthContext";
import { useRealtime } from "@/context/RealtimeContext";
import { ApiClientError } from "@/lib/apiClient";
import { menuApi, ordersApi } from "@/lib/apiEndpoints";
import type { TablePlanItem } from "@/lib/tablePlan";
import type { WaiterFloorPlanMode } from "@/hooks/useWaiterFloorPlan";
import {
  PREVIEW_WAITER_MENU,
  WAITER_ORDER_CONFIRMED_MESSAGE,
  WAITER_SOLD_OUT_MESSAGE,
  addItemToWaiterCart,
  applyStockUpdatedToMenu,
  buildWaiterOrderPayload,
  clearWaiterCartSession,
  createWaiterCartSession,
  findCartSoldOutConflicts,
  markMenuItemSoldOutById,
  removeWaiterCartLine,
  summarizeWaiterCart,
  updateWaiterCartNotes,
  updateWaiterCartQuantity,
  type WaiterCartSession,
  type WaiterCartSummary,
} from "@/lib/waiterOrder";
import type {
  MenuItemDto,
  OrderResponse,
  StockUpdatedEvent,
} from "@/types/api";

export interface UseWaiterOrderDrawerOptions {
  mode: WaiterFloorPlanMode;
  onOrderSubmitted?: (order: OrderResponse) => void;
}

export interface WaiterOrderConfirmation {
  orderId: string;
  tableId: string;
  tableNumber: number;
  tableName: string;
  message: string;
  submittedAt: string;
}

export interface UseWaiterOrderDrawerResult {
  drawerTable: TablePlanItem | null;
  isOpen: boolean;
  menuItems: MenuItemDto[];
  isMenuLoading: boolean;
  menuError: string | null;
  cartSession: WaiterCartSession | null;
  cartSummary: WaiterCartSummary | null;
  soldOutConflicts: MenuItemDto[];
  cartFeedback: string | null;
  isSubmitting: boolean;
  submitError: string | null;
  lastConfirmation: WaiterOrderConfirmation | null;
  openDrawer: (table: TablePlanItem) => void;
  closeDrawer: () => void;
  refreshMenu: () => Promise<void>;
  addMenuItem: (item: MenuItemDto) => void;
  updateItemQuantity: (menuItemId: string, nextQuantity: number) => void;
  updateItemNotes: (menuItemId: string, notes: string) => void;
  removeItem: (menuItemId: string) => void;
  clearCart: () => void;
  dismissConfirmation: () => void;
  submitOrder: () => Promise<OrderResponse | null>;
}

function getOrCreateSession(
  map: Record<string, WaiterCartSession>,
  tableId: string,
  currency: string,
): WaiterCartSession {
  return map[tableId] ?? createWaiterCartSession(tableId, currency);
}

/**
 * Manages Waiter Order Drawer state, live `/api/v1/menu` + WebSocket `stock_updated` sync,
 * sold-out guards (`FR-1`, `FR-6`), and persistent per-cart `Idempotency-Key` submission (`NFR-8`).
 */
export function useWaiterOrderDrawer({
  mode,
  onOrderSubmitted,
}: UseWaiterOrderDrawerOptions): UseWaiterOrderDrawerResult {
  const { user, isAuthenticated } = useAuth();
  const realtime = useRealtime();
  const { showToast } = useToast();

  const [drawerTable, setDrawerTable] = useState<TablePlanItem | null>(null);
  const [menuItems, setMenuItems] = useState<MenuItemDto[]>(() =>
    mode === "preview" ? [...PREVIEW_WAITER_MENU] : [],
  );
  const [isMenuLoading, setIsMenuLoading] = useState(false);
  const [menuError, setMenuError] = useState<string | null>(null);
  const [sessionsByTable, setSessionsByTable] = useState<
    Record<string, WaiterCartSession>
  >({});
  const [cartFeedback, setCartFeedback] = useState<string | null>(null);
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [lastConfirmation, setLastConfirmation] =
    useState<WaiterOrderConfirmation | null>(null);

  const mountedRef = useRef(true);
  const submittingRef = useRef(false);
  const modeRef = useRef(mode);
  modeRef.current = mode;
  const drawerTableRef = useRef(drawerTable);
  drawerTableRef.current = drawerTable;
  const sessionsRef = useRef(sessionsByTable);
  sessionsRef.current = sessionsByTable;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const refreshMenu = useCallback(async () => {
    if (modeRef.current === "preview") {
      setMenuItems([...PREVIEW_WAITER_MENU]);
      setMenuError(null);
      setIsMenuLoading(false);
      return;
    }
    if (!isAuthenticated) return;

    setIsMenuLoading(true);
    try {
      const response = await menuApi.list();
      if (!mountedRef.current || modeRef.current !== "live") return;
      setMenuItems(response.items);
      setMenuError(null);
    } catch (err: unknown) {
      if (!mountedRef.current || modeRef.current !== "live") return;
      const detail =
        err instanceof ApiClientError && err.detail
          ? err.detail
          : "Unable to load live menu items.";
      setMenuError(detail);
    } finally {
      if (mountedRef.current) {
        setIsMenuLoading(false);
      }
    }
  }, [isAuthenticated]);

  useEffect(() => {
    void refreshMenu();
  }, [mode, refreshMenu]);

  const prevReconnectCountRef = useRef(realtime.reconnectCount);
  useEffect(() => {
    if (
      mode === "live" &&
      realtime.reconnectCount > prevReconnectCountRef.current
    ) {
      void refreshMenu();
    }
    prevReconnectCountRef.current = realtime.reconnectCount;
  }, [mode, realtime.reconnectCount, refreshMenu]);

  useEffect(() => {
    if (mode !== "live") return;

    const unsubStock = realtime.subscribe(
      "stock_updated",
      (event: StockUpdatedEvent) => {
        setMenuItems((prev) => {
          const nextMenu = applyStockUpdatedToMenu(prev, event);
          const openTable = drawerTableRef.current;
          if (openTable) {
            const activeSession = sessionsRef.current[openTable.id];
            const inCart = activeSession?.items.some(
              (line) => line.menu_item_id === event.menu_item_id,
            );
            const matchedItem = nextMenu.find(
              (item) => item.id === event.menu_item_id,
            );
            if (
              inCart &&
              matchedItem &&
              (event.is_sold_out || event.stock_qty <= 0)
            ) {
              const warningText = `${matchedItem.name}: ${WAITER_SOLD_OUT_MESSAGE}`;
              setCartFeedback(warningText);
              showToast({
                title: WAITER_SOLD_OUT_MESSAGE,
                description: `${matchedItem.name} just ran out of stock.`,
                variant: "warning",
                durationMs: 5000,
              });
            }
          }
          return nextMenu;
        });
      },
    );

    return () => {
      unsubStock();
    };
  }, [mode, realtime, showToast]);

  const activeCurrency = menuItems[0]?.currency ?? "TRY";

  const activeTableId = drawerTable?.id ?? null;

  const cartSession = useMemo(() => {
    if (!activeTableId) return null;
    return getOrCreateSession(sessionsByTable, activeTableId, activeCurrency);
  }, [activeCurrency, activeTableId, sessionsByTable]);

  const cartSummary = useMemo(
    () => (cartSession ? summarizeWaiterCart(cartSession) : null),
    [cartSession],
  );

  const soldOutConflicts = useMemo(
    () =>
      cartSession ? findCartSoldOutConflicts(cartSession, menuItems) : [],
    [cartSession, menuItems],
  );

  const openDrawer = useCallback(
    (table: TablePlanItem) => {
      setDrawerTable(table);
      setCartFeedback(null);
      setSubmitError(null);
      setSessionsByTable((prev) =>
        prev[table.id]
          ? prev
          : {
              ...prev,
              [table.id]: createWaiterCartSession(
                table.id,
                table.billSummary?.currency ?? activeCurrency,
              ),
            },
      );
      if (modeRef.current === "live" && menuItems.length === 0) {
        void refreshMenu();
      }
    },
    [activeCurrency, menuItems.length, refreshMenu],
  );

  const closeDrawer = useCallback(() => {
    setDrawerTable(null);
    setCartFeedback(null);
    setSubmitError(null);
  }, []);

  const addMenuItem = useCallback(
    (item: MenuItemDto) => {
      if (!activeTableId) return;
      setCartFeedback(null);
      setSubmitError(null);

      setSessionsByTable((prev) => {
        const current = getOrCreateSession(prev, activeTableId, activeCurrency);
        const result = addItemToWaiterCart(current, item);
        if (result.error) {
          setCartFeedback(result.error);
          showToast({
            title: result.error,
            description: `${item.name} cannot be added right now.`,
            variant: "warning",
            durationMs: 3500,
          });
          return prev;
        }
        return { ...prev, [activeTableId]: result.session };
      });
    },
    [activeCurrency, activeTableId, showToast],
  );

  const updateItemQuantity = useCallback(
    (menuItemId: string, nextQuantity: number) => {
      if (!activeTableId) return;
      setCartFeedback(null);
      setSubmitError(null);
      const liveItem = menuItems.find((item) => item.id === menuItemId);
      const maxStock = liveItem?.stock_qty;

      setSessionsByTable((prev) => {
        const current = getOrCreateSession(prev, activeTableId, activeCurrency);
        const result = updateWaiterCartQuantity(
          current,
          menuItemId,
          nextQuantity,
          maxStock,
        );
        if (result.error) {
          setCartFeedback(result.error);
          return prev;
        }
        return { ...prev, [activeTableId]: result.session };
      });
    },
    [activeCurrency, activeTableId, menuItems],
  );

  const updateItemNotes = useCallback(
    (menuItemId: string, notes: string) => {
      if (!activeTableId) return;
      setSessionsByTable((prev) => {
        const current = getOrCreateSession(prev, activeTableId, activeCurrency);
        const nextSession = updateWaiterCartNotes(current, menuItemId, notes);
        return nextSession === current
          ? prev
          : { ...prev, [activeTableId]: nextSession };
      });
    },
    [activeCurrency, activeTableId],
  );

  const removeItem = useCallback(
    (menuItemId: string) => {
      if (!activeTableId) return;
      setCartFeedback(null);
      setSubmitError(null);
      setSessionsByTable((prev) => {
        const current = getOrCreateSession(prev, activeTableId, activeCurrency);
        return {
          ...prev,
          [activeTableId]: removeWaiterCartLine(current, menuItemId),
        };
      });
    },
    [activeCurrency, activeTableId],
  );

  const clearCart = useCallback(() => {
    if (!activeTableId) return;
    setCartFeedback(null);
    setSubmitError(null);
    setSessionsByTable((prev) => {
      const current = getOrCreateSession(prev, activeTableId, activeCurrency);
      return {
        ...prev,
        [activeTableId]: clearWaiterCartSession(current),
      };
    });
  }, [activeCurrency, activeTableId]);

  const dismissConfirmation = useCallback(() => {
    setLastConfirmation(null);
  }, []);

  const submitOrder = useCallback(async (): Promise<OrderResponse | null> => {
    const table = drawerTableRef.current;
    if (!table || submittingRef.current) return null;

    const currentSession = sessionsRef.current[table.id];
    if (!currentSession || currentSession.items.length === 0) {
      return null;
    }

    const conflicts = findCartSoldOutConflicts(currentSession, menuItems);
    if (conflicts.length > 0) {
      const names = conflicts.map((c) => c.name).join(", ");
      const msg = `${WAITER_SOLD_OUT_MESSAGE}: ${names}`;
      setSubmitError(msg);
      showToast({
        title: WAITER_SOLD_OUT_MESSAGE,
        description: `Remove or reduce ${names} before submitting.`,
        variant: "warning",
        durationMs: 4500,
      });
      return null;
    }

    submittingRef.current = true;
    setIsSubmitting(true);
    setSubmitError(null);

    const payload = buildWaiterOrderPayload(currentSession);
    const idempotencyKey = currentSession.idempotencyKey;

    try {
      let createdOrder: OrderResponse;
      if (modeRef.current === "preview") {
        const summary = summarizeWaiterCart(currentSession);
        createdOrder = {
          order_id: `preview-${Date.now()}`,
          tenant_id: user?.tenant_id ?? "preview-tenant",
          table_id: table.id,
          table_number: table.table_number,
          table_name: table.name,
          source: "waiter",
          status: "pending",
          items: currentSession.items.map((line) => ({
            menu_item_id: line.menu_item_id,
            name: line.name,
            quantity: line.quantity,
            unit_price: line.price,
            line_total: line.price,
            notes: line.notes || null,
          })),
          subtotal: summary.subtotal,
          currency: summary.currency,
          message: WAITER_ORDER_CONFIRMED_MESSAGE,
          created_at: new Date().toISOString(),
        };
      } else {
        createdOrder = await ordersApi.createWaiterOrder(
          payload,
          idempotencyKey,
        );
      }

      if (!mountedRef.current) return null;

      setSessionsByTable((prev) => ({
        ...prev,
        [table.id]: clearWaiterCartSession(
          prev[table.id] ?? currentSession,
        ),
      }));
      const confirmation: WaiterOrderConfirmation = {
        orderId: createdOrder.order_id,
        tableId: table.id,
        tableNumber: table.table_number,
        tableName: table.name,
        message: WAITER_ORDER_CONFIRMED_MESSAGE,
        submittedAt: createdOrder.created_at,
      };
      setLastConfirmation(confirmation);
      showToast({
        title: WAITER_ORDER_CONFIRMED_MESSAGE,
        description: `Table ${table.table_number} (${table.name}) · ${payload.items.length} item(s).`,
        variant: "success",
        durationMs: 4500,
      });
      onOrderSubmitted?.(createdOrder);
      setDrawerTable(null);
      return createdOrder;
    } catch (err: unknown) {
      if (!mountedRef.current) return null;

      if (err instanceof ApiClientError && err.status === 400) {
        const soldOutId = err.payload?.menu_item_id;
        if (modeRef.current === "preview") {
          if (typeof soldOutId === "string" && soldOutId.length > 0) {
            setMenuItems((prev) => markMenuItemSoldOutById(prev, soldOutId));
          }
        } else {
          try {
            const freshMenu = await menuApi.list();
            if (mountedRef.current && modeRef.current === "live") {
              setMenuItems(freshMenu.items);
              setMenuError(null);
            }
          } catch {
            if (typeof soldOutId === "string" && soldOutId.length > 0) {
              setMenuItems((prev) => markMenuItemSoldOutById(prev, soldOutId));
            }
          }
        }
        const detail = err.detail || WAITER_SOLD_OUT_MESSAGE;
        setSubmitError(detail);
        showToast({
          title: WAITER_SOLD_OUT_MESSAGE,
          description: detail,
          variant: "warning",
          durationMs: 5000,
        });
        return null;
      }

      const detail =
        err instanceof ApiClientError && err.detail
          ? err.detail
          : "Order submission failed. Your Idempotency-Key is preserved for safe retry.";
      setSubmitError(detail);
      showToast({
        title: "Order not confirmed",
        description: detail,
        variant: "error",
        durationMs: 5000,
      });
      return null;
    } finally {
      submittingRef.current = false;
      if (mountedRef.current) {
        setIsSubmitting(false);
      }
    }
  }, [menuItems, onOrderSubmitted, showToast, user?.tenant_id]);

  return {
    drawerTable,
    isOpen: Boolean(drawerTable),
    menuItems,
    isMenuLoading,
    menuError,
    cartSession,
    cartSummary,
    soldOutConflicts,
    cartFeedback,
    isSubmitting,
    submitError,
    lastConfirmation,
    openDrawer,
    closeDrawer,
    refreshMenu,
    addMenuItem,
    updateItemQuantity,
    updateItemNotes,
    removeItem,
    clearCart,
    dismissConfirmation,
    submitOrder,
  };
}
