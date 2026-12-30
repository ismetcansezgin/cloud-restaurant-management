import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useReducer,
  useRef,
  type ReactNode,
} from "react";
import { useToast } from "@/components/ui";
import { useAuth } from "@/context/AuthContext";
import { useWebSocket, type UseWebSocketResult } from "@/hooks/useWebSocket";
import {
  createInitialRealtimeStoreState,
  formatRealtimeToastForRole,
  realtimeStoreReducer,
} from "@/lib/realtimeStore";
import {
  WS_CLOSE_CODE_FORBIDDEN_CHANNEL,
  WS_CLOSE_CODE_UNAUTHORIZED,
} from "@/lib/wsClient";
import type { RealtimeEvent } from "@/types/api";

export interface RealtimeContextValue extends UseWebSocketResult {
  lastEvent: RealtimeEvent | null;
  recentEvents: readonly RealtimeEvent[];
  eventCount: number;
  reconnectCount: number;
  lastEventAt: string | null;
  clearRecentEvents: () => void;
}

export const RealtimeContext = createContext<RealtimeContextValue | null>(null);

/**
 * App-level WebSocket state store coordinating single authenticated socket lifecycle,
 * `4401` token refresh recovery, `4403` alerts, and role-scoped global toast notifications.
 */
export function RealtimeProvider({ children }: { children: ReactNode }) {
  const { user, isAuthenticated, refreshSession } = useAuth();
  const { showToast } = useToast();
  const [store, dispatch] = useReducer(
    realtimeStoreReducer,
    undefined,
    createInitialRealtimeStoreState,
  );

  const userRoleRef = useRef(user?.role ?? null);
  userRoleRef.current = user?.role ?? null;

  const refreshInFlightRef = useRef<Promise<void> | null>(null);
  const wsReconnectRef = useRef<(() => void) | null>(null);

  const handleEvent = useCallback(
    (event: RealtimeEvent) => {
      dispatch({
        type: "EVENT_RECEIVED",
        event,
        receivedAt: new Date().toISOString(),
      });
      const toastInput = formatRealtimeToastForRole(event, userRoleRef.current);
      if (toastInput) {
        showToast(toastInput);
      }
    },
    [showToast],
  );

  const handleReconnect = useCallback(() => {
    dispatch({ type: "RECONNECTED" });
    showToast({
      title: "Live updates restored",
      description: "WebSocket connection re-established.",
      variant: "success",
      durationMs: 3500,
    });
  }, [showToast]);

  const handleAuthError = useCallback(
    (code: number, reason: string) => {
      if (code === WS_CLOSE_CODE_UNAUTHORIZED) {
        if (!refreshInFlightRef.current) {
          refreshInFlightRef.current = (async () => {
            try {
              const nextToken = await refreshSession();
              if (nextToken) {
                wsReconnectRef.current?.();
              }
            } finally {
              refreshInFlightRef.current = null;
            }
          })();
        }
        return;
      }

      if (code === WS_CLOSE_CODE_FORBIDDEN_CHANNEL) {
        showToast({
          title: "Realtime channel restricted",
          description: reason || "Your role is not permitted on this channel.",
          variant: "error",
          durationMs: 5000,
        });
      }
    },
    [refreshSession, showToast],
  );

  const handleResyncRequired = useCallback(
    (_reason?: string) => {
      dispatch({ type: "RECONNECTED" });
      showToast({
        title: "Refreshing live state",
        description: "Syncing latest data after gateway recovery.",
        variant: "info",
        durationMs: 3000,
      });
    },
    [showToast],
  );

  const ws = useWebSocket({
    enabled: isAuthenticated,
    onEvent: handleEvent,
    onReconnect: handleReconnect,
    onAuthError: handleAuthError,
    onResyncRequired: handleResyncRequired,
  });

  wsReconnectRef.current = ws.reconnect;

  useEffect(() => {
    if (!isAuthenticated) {
      refreshInFlightRef.current = null;
      dispatch({ type: "RESET" });
    }
  }, [isAuthenticated]);

  const clearRecentEvents = useCallback(() => {
    dispatch({ type: "CLEAR_EVENTS" });
  }, []);

  const value = useMemo<RealtimeContextValue>(
    () => ({
      ...ws,
      lastEvent: store.lastEvent,
      recentEvents: store.recentEvents,
      eventCount: store.eventCount,
      reconnectCount: store.reconnectCount,
      lastEventAt: store.lastEventAt,
      clearRecentEvents,
    }),
    [ws, store, clearRecentEvents],
  );

  return (
    <RealtimeContext.Provider value={value}>
      {children}
    </RealtimeContext.Provider>
  );
}

/**
 * Access the global WebSocket connection status, subscription helpers, and recent event store.
 */
export function useRealtime(): RealtimeContextValue {
  const ctx = useContext(RealtimeContext);
  if (!ctx) {
    throw new Error("useRealtime must be used within a RealtimeProvider");
  }
  return ctx;
}
