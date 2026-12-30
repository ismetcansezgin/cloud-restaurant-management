import {
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { AuthContext } from "@/context/AuthContext";
import { ENV } from "@/lib/env";
import { storage } from "@/lib/storage";
import {
  RealtimeSocketClient,
  resolveChannelsForRole,
  type WsAnyEventHandler,
  type WsAuthMode,
  type WsBackoffConfig,
  type WsClientSnapshot,
  type WsConnectionStatus,
  type WsEventHandler,
  type WsEventSubscriptionMap,
  type WsSocketFactory,
} from "@/lib/wsClient";
import type {
  RealtimeEventType,
  UserRole,
  WsChannel,
} from "@/types/api";

export interface UseWebSocketOptions {
  url?: string;
  token?: string | null;
  authMode?: WsAuthMode;
  channels?: readonly WsChannel[];
  role?: UserRole | null;
  enabled?: boolean;
  events?: WsEventSubscriptionMap;
  onEvent?: WsAnyEventHandler;
  onReconnect?: () => void;
  onAuthError?: (code: number, reason: string) => void;
  onResyncRequired?: (reason?: string) => void;
  heartbeatIntervalMs?: number;
  backoff?: WsBackoffConfig;
  maxReconnectAttempts?: number;
  createSocket?: WsSocketFactory;
}

export interface UseWebSocketResult {
  status: WsConnectionStatus;
  isConnected: boolean;
  reconnectAttempt: number;
  lastError: string | null;
  lastConnectedAt: string | null;
  lastPongAt: string | null;
  activeChannels: WsChannel[];
  lastCloseCode: number | null;
  subscribe: <K extends RealtimeEventType>(
    eventType: K,
    handler: WsEventHandler<K>,
  ) => () => void;
  subscribeAny: (handler: WsAnyEventHandler) => () => void;
  send: (payload: string | Record<string, unknown>) => boolean;
  reconnect: () => void;
  disconnect: () => void;
}

/**
 * Subscribe to the authenticated staff WebSocket gateway (`/ws`) with JWT query/header auth,
 * role-filtered channels, 25s ping/pong heartbeat, exponential backoff, and typed event maps.
 */
export function useWebSocket(
  options: UseWebSocketOptions = {},
): UseWebSocketResult {
  const auth = useContext(AuthContext);

  const url = options.url ?? ENV.wsUrl;
  const authMode: WsAuthMode = options.authMode ?? "query";
  const enabled = options.enabled ?? true;
  const effectiveRole =
    options.role !== undefined ? options.role : (auth?.user?.role ?? null);
  const requestedChannels = options.channels;
  const explicitToken = options.token;

  const resolvedChannels = useMemo(
    () => resolveChannelsForRole(effectiveRole, requestedChannels),
    [effectiveRole, requestedChannels],
  );
  const channelsKey = resolvedChannels.join(",");

  const stableChannels = useMemo<WsChannel[]>(
    () => (channelsKey ? (channelsKey.split(",") as WsChannel[]) : []),
    [channelsKey],
  );

  const hasAuthToken =
    explicitToken !== undefined
      ? Boolean(explicitToken && explicitToken.trim())
      : Boolean(auth?.isAuthenticated && storage.getAccessToken());

  const shouldConnect = enabled && hasAuthToken && stableChannels.length > 0;

  const tokenRef = useRef<string | null | undefined>(explicitToken);
  tokenRef.current = explicitToken;

  const authRef = useRef(auth);
  authRef.current = auth;

  const handlersRef = useRef({
    events: options.events,
    onEvent: options.onEvent,
    onReconnect: options.onReconnect,
    onAuthError: options.onAuthError,
    onResyncRequired: options.onResyncRequired,
  });
  handlersRef.current = {
    events: options.events,
    onEvent: options.onEvent,
    onReconnect: options.onReconnect,
    onAuthError: options.onAuthError,
    onResyncRequired: options.onResyncRequired,
  };

  const clientRef = useRef<RealtimeSocketClient | null>(null);

  const [snapshot, setSnapshot] = useState<WsClientSnapshot>(() => ({
    status: "idle",
    reconnectAttempt: 0,
    lastError: null,
    lastConnectedAt: null,
    lastPongAt: null,
    activeChannels: stableChannels,
    lastCloseCode: null,
  }));

  useEffect(() => {
    if (clientRef.current) {
      clientRef.current.updateHandlers(handlersRef.current);
    }
  });

  const initialDelayMs = options.backoff?.initialDelayMs;
  const maxDelayMs = options.backoff?.maxDelayMs;
  const multiplier = options.backoff?.multiplier;
  const jitterRatio = options.backoff?.jitterRatio;

  const backoffConfig = useMemo<WsBackoffConfig | undefined>(() => {
    if (
      initialDelayMs === undefined &&
      maxDelayMs === undefined &&
      multiplier === undefined &&
      jitterRatio === undefined
    ) {
      return undefined;
    }
    return {
      initialDelayMs,
      maxDelayMs,
      multiplier,
      jitterRatio,
    };
  }, [initialDelayMs, maxDelayMs, multiplier, jitterRatio]);

  useEffect(() => {
    if (!shouldConnect) {
      clientRef.current = null;
      setSnapshot({
        status: "idle",
        reconnectAttempt: 0,
        lastError: null,
        lastConnectedAt: null,
        lastPongAt: null,
        activeChannels: stableChannels,
        lastCloseCode: null,
      });
      return;
    }

    const client = new RealtimeSocketClient({
      url,
      authMode,
      role: effectiveRole,
      channels: stableChannels,
      getToken: () => {
        if (tokenRef.current !== undefined) {
          return tokenRef.current;
        }
        return authRef.current?.isAuthenticated
          ? storage.getAccessToken()
          : null;
      },
      events: handlersRef.current.events,
      onEvent: handlersRef.current.onEvent,
      onReconnect: handlersRef.current.onReconnect,
      onAuthError: handlersRef.current.onAuthError,
      onResyncRequired: handlersRef.current.onResyncRequired,
      heartbeatIntervalMs: options.heartbeatIntervalMs,
      backoff: backoffConfig,
      maxReconnectAttempts: options.maxReconnectAttempts,
      createSocket: options.createSocket,
    });

    clientRef.current = client;
    setSnapshot(client.getSnapshot());
    const unsubscribeSnapshot = client.onSnapshotChange((next) => {
      setSnapshot(next);
    });
    client.connect();

    return () => {
      unsubscribeSnapshot();
      client.disconnect();
      if (clientRef.current === client) {
        clientRef.current = null;
      }
    };
  }, [
    shouldConnect,
    url,
    authMode,
    effectiveRole,
    stableChannels,
    options.heartbeatIntervalMs,
    backoffConfig,
    options.maxReconnectAttempts,
    options.createSocket,
  ]);

  const subscribe = useCallback(
    <K extends RealtimeEventType>(
      eventType: K,
      handler: WsEventHandler<K>,
    ): (() => void) => {
      if (!clientRef.current) {
        return () => {};
      }
      return clientRef.current.subscribe(eventType, handler);
    },
    [],
  );

  const subscribeAny = useCallback(
    (handler: WsAnyEventHandler): (() => void) => {
      if (!clientRef.current) {
        return () => {};
      }
      return clientRef.current.subscribeAny(handler);
    },
    [],
  );

  const send = useCallback(
    (payload: string | Record<string, unknown>): boolean => {
      return clientRef.current?.send(payload) ?? false;
    },
    [],
  );

  const reconnect = useCallback((): void => {
    clientRef.current?.reconnect();
  }, []);

  const disconnect = useCallback((): void => {
    clientRef.current?.disconnect();
  }, []);

  return {
    status: snapshot.status,
    isConnected: snapshot.status === "connected",
    reconnectAttempt: snapshot.reconnectAttempt,
    lastError: snapshot.lastError,
    lastConnectedAt: snapshot.lastConnectedAt,
    lastPongAt: snapshot.lastPongAt,
    activeChannels: snapshot.activeChannels,
    lastCloseCode: snapshot.lastCloseCode,
    subscribe,
    subscribeAny,
    send,
    reconnect,
    disconnect,
  };
}
