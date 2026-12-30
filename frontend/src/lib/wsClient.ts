import type {
  RealtimeEvent,
  RealtimeEventMap,
  RealtimeEventType,
  UserRole,
  WsChannel,
  WsInboundMessage,
  WsPingMessage,
} from "../types/api";

export const WS_CLOSE_CODE_UNAUTHORIZED = 4401;
export const WS_CLOSE_CODE_FORBIDDEN_CHANNEL = 4403;

export const WS_DEFAULT_HEARTBEAT_INTERVAL_MS = 25_000;
export const WS_DEFAULT_INITIAL_RETRY_MS = 1_000;
export const WS_DEFAULT_MAX_RETRY_MS = 30_000;
export const WS_DEFAULT_BACKOFF_MULTIPLIER = 2;
export const WS_DEFAULT_JITTER_RATIO = 0.2;

export const WS_READY_STATE_CONNECTING = 0;
export const WS_READY_STATE_OPEN = 1;
export const WS_READY_STATE_CLOSING = 2;
export const WS_READY_STATE_CLOSED = 3;

export const ROLE_ALLOWED_WS_CHANNELS: Readonly<
  Record<UserRole, readonly WsChannel[]>
> = {
  waiter: ["tables", "kds"],
  chef: ["kds"],
  cashier: ["tables", "kds"],
  manager: ["tables", "kds"],
};

const ALL_WS_CHANNELS: readonly WsChannel[] = ["tables", "kds"];

const REALTIME_EVENT_TYPES: ReadonlySet<string> = new Set<RealtimeEventType>([
  "new_order",
  "order_preparing",
  "order_ready",
  "order_cancelled",
  "table_status_changed",
  "stock_updated",
]);

export type WsConnectionStatus =
  | "idle"
  | "connecting"
  | "connected"
  | "reconnecting"
  | "disconnected"
  | "error";

export type WsAuthMode = "query" | "header" | "both";

export interface WsBackoffConfig {
  initialDelayMs?: number;
  maxDelayMs?: number;
  multiplier?: number;
  jitterRatio?: number;
}

export type WsEventHandler<K extends RealtimeEventType = RealtimeEventType> = (
  event: RealtimeEventMap[K],
) => void;

export type WsEventSubscriptionMap = Partial<{
  [K in RealtimeEventType]: WsEventHandler<K>;
}>;

export type WsAnyEventHandler = (event: RealtimeEvent) => void;

export interface WsSocketLike {
  readonly readyState: number;
  onopen: ((event: unknown) => void) | null;
  onmessage: ((event: { data: unknown }) => void) | null;
  onerror: ((event: unknown) => void) | null;
  onclose: ((event: { code: number; reason?: string; wasClean?: boolean }) => void) | null;
  send(data: string): void;
  close(code?: number, reason?: string): void;
}

export type WsSocketFactory = (
  url: string,
  options: { headers: Record<string, string> },
) => WsSocketLike;

export interface WsClientSnapshot {
  status: WsConnectionStatus;
  reconnectAttempt: number;
  lastError: string | null;
  lastConnectedAt: string | null;
  lastPongAt: string | null;
  activeChannels: WsChannel[];
  lastCloseCode: number | null;
}

export type WsTimerHandle = ReturnType<typeof globalThis.setTimeout>;

export interface RealtimeSocketClientHandlers {
  events?: WsEventSubscriptionMap;
  onEvent?: WsAnyEventHandler;
  onReconnect?: () => void;
  onAuthError?: (code: number, reason: string) => void;
  onResyncRequired?: (reason?: string) => void;
}

export interface RealtimeSocketClientOptions
  extends RealtimeSocketClientHandlers {
  url: string;
  getToken: () => string | null;
  authMode?: WsAuthMode;
  channels?: readonly WsChannel[];
  role?: UserRole | null;
  heartbeatIntervalMs?: number;
  backoff?: WsBackoffConfig;
  maxReconnectAttempts?: number;
  createSocket?: WsSocketFactory;
  randomFn?: () => number;
  setTimeoutFn?: (fn: () => void, ms: number) => WsTimerHandle;
  clearTimeoutFn?: (id: WsTimerHandle) => void;
  setIntervalFn?: (fn: () => void, ms: number) => WsTimerHandle;
  clearIntervalFn?: (id: WsTimerHandle) => void;
  nowFn?: () => string;
}

function dedupeChannels(channels: readonly WsChannel[]): WsChannel[] {
  const seen = new Set<WsChannel>();
  const result: WsChannel[] = [];
  for (const ch of channels) {
    if ((ch === "tables" || ch === "kds") && !seen.has(ch)) {
      seen.add(ch);
      result.push(ch);
    }
  }
  return result;
}

/**
 * Resolve permitted WebSocket channels from role policy (`docs/api-contract.md` §5.7)
 * and optional caller-requested channel filters.
 */
export function resolveChannelsForRole(
  role?: UserRole | null,
  requested?: readonly WsChannel[],
): WsChannel[] {
  const allowed = role ? ROLE_ALLOWED_WS_CHANNELS[role] : ALL_WS_CHANNELS;
  if (!requested || requested.length === 0) {
    return [...allowed];
  }
  const allowedSet = new Set<WsChannel>(allowed);
  const filtered = requested.filter((ch) => allowedSet.has(ch));
  return dedupeChannels(filtered);
}

/**
 * Build Authorization header map for header-capable WebSocket clients.
 */
export function buildWsAuthHeaders(
  token?: string | null,
): Record<string, string> {
  const trimmed = typeof token === "string" ? token.trim() : "";
  if (!trimmed) return {};
  return { Authorization: `Bearer ${trimmed}` };
}

/**
 * Construct normalized `ws(s)://` URL with JWT query auth (for browser native WebSocket)
 * and subscribed channel parameters.
 */
export function buildWebSocketUrl(
  baseUrl: string,
  options: {
    token?: string | null;
    channels?: readonly WsChannel[];
    authMode?: WsAuthMode;
  } = {},
): string {
  const parsed = new URL(baseUrl);
  if (parsed.protocol === "https:") {
    parsed.protocol = "wss:";
  } else if (parsed.protocol === "http:") {
    parsed.protocol = "ws:";
  }

  const authMode: WsAuthMode = options.authMode ?? "query";
  const trimmedToken =
    typeof options.token === "string" ? options.token.trim() : "";

  if (authMode === "header") {
    parsed.searchParams.delete("token");
  } else if (trimmedToken) {
    parsed.searchParams.set("token", trimmedToken);
  } else {
    parsed.searchParams.delete("token");
  }

  const channels = options.channels ? dedupeChannels(options.channels) : [];
  if (channels.length > 0) {
    parsed.searchParams.set("channels", channels.join(","));
  } else {
    parsed.searchParams.delete("channels");
  }

  return parsed.toString();
}

/**
 * Compute bounded exponential backoff delay in milliseconds with symmetric jitter.
 */
export function calculateReconnectDelayMs(
  attempt: number,
  config: WsBackoffConfig = {},
  randomFn: () => number = Math.random,
): number {
  const safeAttempt = Math.max(1, Math.floor(attempt));
  const initialDelayMs = Math.max(
    0,
    config.initialDelayMs ?? WS_DEFAULT_INITIAL_RETRY_MS,
  );
  const maxDelayMs = Math.max(
    initialDelayMs,
    config.maxDelayMs ?? WS_DEFAULT_MAX_RETRY_MS,
  );
  const multiplier = Math.max(
    1,
    config.multiplier ?? WS_DEFAULT_BACKOFF_MULTIPLIER,
  );
  const jitterRatio = Math.min(
    1,
    Math.max(0, config.jitterRatio ?? WS_DEFAULT_JITTER_RATIO),
  );

  const base = Math.min(
    maxDelayMs,
    initialDelayMs * Math.pow(multiplier, safeAttempt - 1),
  );

  const unitRandom = Math.min(1, Math.max(0, randomFn()));
  const jitter = (unitRandom * 2 - 1) * base * jitterRatio;
  const clamped = Math.min(maxDelayMs, Math.max(0, base + jitter));
  return Math.round(clamped);
}

/**
 * Decide whether the WebSocket client should schedule a reconnect after closing.
 */
export function shouldAttemptReconnect(
  closeCode: number,
  manualClose: boolean,
  maxReconnectAttempts?: number,
  nextAttempt?: number,
): boolean {
  if (manualClose) return false;
  if (
    closeCode === WS_CLOSE_CODE_UNAUTHORIZED ||
    closeCode === WS_CLOSE_CODE_FORBIDDEN_CHANNEL
  ) {
    return false;
  }
  if (
    typeof maxReconnectAttempts === "number" &&
    typeof nextAttempt === "number" &&
    nextAttempt > maxReconnectAttempts
  ) {
    return false;
  }
  return true;
}

/**
 * Parse and validate an inbound JSON WebSocket frame against `docs/api-contract.md` §5.7.
 */
export function parseWsInboundMessage(raw: unknown): WsInboundMessage | null {
  let payload: unknown = raw;
  if (typeof raw === "string") {
    try {
      payload = JSON.parse(raw) as unknown;
    } catch {
      return null;
    }
  }

  if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
    return null;
  }

  const record = payload as Record<string, unknown>;

  if (record.type === "connected") {
    if (
      typeof record.tenant_id !== "string" ||
      !Array.isArray(record.channels)
    ) {
      return null;
    }
    const validChannels = dedupeChannels(
      record.channels.filter(
        (ch): ch is WsChannel => ch === "tables" || ch === "kds",
      ),
    );
    return {
      type: "connected",
      tenant_id: record.tenant_id,
      channels: validChannels,
    };
  }

  if (record.type === "pong") {
    if (typeof record.timestamp !== "string") {
      return null;
    }
    return {
      type: "pong",
      timestamp: record.timestamp,
    };
  }

  if (record.type === "resync_required") {
    return {
      type: "resync_required",
      reason: typeof record.reason === "string" ? record.reason : undefined,
      timestamp:
        typeof record.timestamp === "string" ? record.timestamp : undefined,
    };
  }

  if (record.type === "server_shutdown") {
    return {
      type: "server_shutdown",
      reason: typeof record.reason === "string" ? record.reason : undefined,
      reconnect:
        typeof record.reconnect === "boolean" ? record.reconnect : undefined,
      timestamp:
        typeof record.timestamp === "string" ? record.timestamp : undefined,
    };
  }

  if (
    typeof record.event === "string" &&
    REALTIME_EVENT_TYPES.has(record.event) &&
    typeof record.tenant_id === "string"
  ) {
    return record as unknown as RealtimeEvent;
  }

  return null;
}

export interface EventSubscriptionRegistry {
  setMap: (events?: WsEventSubscriptionMap) => void;
  setAnyHandler: (handler?: WsAnyEventHandler) => void;
  subscribe: <K extends RealtimeEventType>(
    eventType: K,
    handler: WsEventHandler<K>,
  ) => () => void;
  subscribeAny: (handler: WsAnyEventHandler) => () => void;
  dispatch: (event: RealtimeEvent) => void;
  clear: () => void;
}

/**
 * Create a fault-isolated event subscription map supporting declarative handler maps
 * and imperative per-event / catch-all listeners.
 */
export function createEventSubscriptionMap(): EventSubscriptionRegistry {
  let declarativeMap: WsEventSubscriptionMap = {};
  let declarativeAnyHandler: WsAnyEventHandler | undefined;
  const eventListeners = new Map<RealtimeEventType, Set<WsAnyEventHandler>>();
  const anyListeners = new Set<WsAnyEventHandler>();

  function safeInvoke(fn: (() => void) | undefined): void {
    if (!fn) return;
    try {
      fn();
    } catch {
      // Isolate subscriber errors so sibling listeners continue receiving events.
    }
  }

  return {
    setMap(events?: WsEventSubscriptionMap): void {
      declarativeMap = events ?? {};
    },
    setAnyHandler(handler?: WsAnyEventHandler): void {
      declarativeAnyHandler = handler;
    },
    subscribe<K extends RealtimeEventType>(
      eventType: K,
      handler: WsEventHandler<K>,
    ): () => void {
      let bucket = eventListeners.get(eventType);
      if (!bucket) {
        bucket = new Set<WsAnyEventHandler>();
        eventListeners.set(eventType, bucket);
      }
      const wrapped = handler as WsAnyEventHandler;
      bucket.add(wrapped);
      return () => {
        bucket?.delete(wrapped);
        if (bucket && bucket.size === 0) {
          eventListeners.delete(eventType);
        }
      };
    },
    subscribeAny(handler: WsAnyEventHandler): () => void {
      anyListeners.add(handler);
      return () => {
        anyListeners.delete(handler);
      };
    },
    dispatch(event: RealtimeEvent): void {
      const mappedHandler = declarativeMap[event.event] as
        | WsAnyEventHandler
        | undefined;
      if (mappedHandler) {
        safeInvoke(() => mappedHandler(event));
      }

      const listeners = eventListeners.get(event.event);
      if (listeners) {
        for (const listener of [...listeners]) {
          safeInvoke(() => listener(event));
        }
      }

      if (declarativeAnyHandler) {
        safeInvoke(() => declarativeAnyHandler?.(event));
      }

      for (const listener of [...anyListeners]) {
        safeInvoke(() => listener(event));
      }
    },
    clear(): void {
      declarativeMap = {};
      declarativeAnyHandler = undefined;
      eventListeners.clear();
      anyListeners.clear();
    },
  };
}

function defaultCreateSocket(
  url: string,
  _options: { headers: Record<string, string> },
): WsSocketLike {
  if (typeof WebSocket === "undefined") {
    throw new Error("Global WebSocket constructor is unavailable");
  }
  return new WebSocket(url) as unknown as WsSocketLike;
}

/**
 * Stateful WebSocket controller managing JWT query/header auth, role-scoped channels,
 * 25s ping/pong heartbeat, exponential backoff reconnects, and event subscriptions.
 */
export class RealtimeSocketClient {
  private readonly url: string;
  private readonly getToken: () => string | null;
  private readonly authMode: WsAuthMode;
  private readonly channels: WsChannel[];
  private readonly heartbeatIntervalMs: number;
  private readonly backoff?: WsBackoffConfig;
  private readonly maxReconnectAttempts?: number;
  private readonly createSocket: WsSocketFactory;
  private readonly randomFn: () => number;
  private readonly setTimeoutFn: (fn: () => void, ms: number) => WsTimerHandle;
  private readonly clearTimeoutFn: (id: WsTimerHandle) => void;
  private readonly setIntervalFn: (fn: () => void, ms: number) => WsTimerHandle;
  private readonly clearIntervalFn: (id: WsTimerHandle) => void;
  private readonly nowFn: () => string;

  private readonly registry: EventSubscriptionRegistry;
  private readonly snapshotListeners = new Set<
    (snapshot: WsClientSnapshot) => void
  >();

  private onReconnect?: () => void;
  private onAuthError?: (code: number, reason: string) => void;
  private onResyncRequired?: (reason?: string) => void;

  private socket: WsSocketLike | null = null;
  private reconnectTimer: WsTimerHandle | null = null;
  private heartbeatTimer: WsTimerHandle | null = null;
  private manualClose = false;
  private hasConnectedOnce = false;

  private snapshot: WsClientSnapshot;

  constructor(options: RealtimeSocketClientOptions) {
    this.url = options.url;
    this.getToken = options.getToken;
    this.authMode = options.authMode ?? "query";
    this.channels = resolveChannelsForRole(options.role, options.channels);
    this.heartbeatIntervalMs =
      options.heartbeatIntervalMs ?? WS_DEFAULT_HEARTBEAT_INTERVAL_MS;
    this.backoff = options.backoff;
    this.maxReconnectAttempts = options.maxReconnectAttempts;
    this.createSocket = options.createSocket ?? defaultCreateSocket;
    this.randomFn = options.randomFn ?? Math.random;
    this.setTimeoutFn =
      options.setTimeoutFn ?? ((fn, ms) => globalThis.setTimeout(fn, ms));
    this.clearTimeoutFn =
      options.clearTimeoutFn ?? ((id) => globalThis.clearTimeout(id));
    this.setIntervalFn =
      options.setIntervalFn ?? ((fn, ms) => globalThis.setInterval(fn, ms));
    this.clearIntervalFn =
      options.clearIntervalFn ?? ((id) => globalThis.clearInterval(id));
    this.nowFn = options.nowFn ?? (() => new Date().toISOString());

    this.registry = createEventSubscriptionMap();
    this.registry.setMap(options.events);
    this.registry.setAnyHandler(options.onEvent);
    this.onReconnect = options.onReconnect;
    this.onAuthError = options.onAuthError;
    this.onResyncRequired = options.onResyncRequired;

    this.snapshot = {
      status: "idle",
      reconnectAttempt: 0,
      lastError: null,
      lastConnectedAt: null,
      lastPongAt: null,
      activeChannels: [...this.channels],
      lastCloseCode: null,
    };
  }

  getSnapshot(): WsClientSnapshot {
    return {
      ...this.snapshot,
      activeChannels: [...this.snapshot.activeChannels],
    };
  }

  onSnapshotChange(listener: (snapshot: WsClientSnapshot) => void): () => void {
    this.snapshotListeners.add(listener);
    return () => {
      this.snapshotListeners.delete(listener);
    };
  }

  updateHandlers(handlers: RealtimeSocketClientHandlers): void {
    this.registry.setMap(handlers.events);
    this.registry.setAnyHandler(handlers.onEvent);
    this.onReconnect = handlers.onReconnect;
    this.onAuthError = handlers.onAuthError;
    this.onResyncRequired = handlers.onResyncRequired;
  }

  subscribe<K extends RealtimeEventType>(
    eventType: K,
    handler: WsEventHandler<K>,
  ): () => void {
    return this.registry.subscribe(eventType, handler);
  }

  subscribeAny(handler: WsAnyEventHandler): () => void {
    return this.registry.subscribeAny(handler);
  }

  send(payload: string | Record<string, unknown>): boolean {
    if (!this.socket || this.socket.readyState !== WS_READY_STATE_OPEN) {
      return false;
    }
    const serialized =
      typeof payload === "string" ? payload : JSON.stringify(payload);
    this.socket.send(serialized);
    return true;
  }

  connect(): void {
    if (
      this.socket &&
      (this.socket.readyState === WS_READY_STATE_CONNECTING ||
        this.socket.readyState === WS_READY_STATE_OPEN)
    ) {
      return;
    }

    this.manualClose = false;
    this.clearReconnectTimer();

    const token = this.getToken();
    const trimmedToken = typeof token === "string" ? token.trim() : "";
    if (!trimmedToken) {
      this.patchSnapshot({
        status: "idle",
        lastError: null,
      });
      return;
    }

    const headers =
      this.authMode === "header" || this.authMode === "both"
        ? buildWsAuthHeaders(trimmedToken)
        : {};
    const targetUrl = buildWebSocketUrl(this.url, {
      token: trimmedToken,
      channels: this.channels,
      authMode: this.authMode,
    });

    this.patchSnapshot({
      status: this.snapshot.reconnectAttempt > 0 ? "reconnecting" : "connecting",
      lastError: null,
    });

    let nextSocket: WsSocketLike;
    try {
      nextSocket = this.createSocket(targetUrl, { headers });
    } catch (error: unknown) {
      this.patchSnapshot({
        status: "error",
        lastError:
          error instanceof Error
            ? error.message
            : "Failed to initialize WebSocket connection",
      });
      return;
    }

    this.socket = nextSocket;

    nextSocket.onopen = () => {
      if (this.socket !== nextSocket) return;
      const wasReconnect = this.hasConnectedOnce;
      this.hasConnectedOnce = true;
      this.clearReconnectTimer();
      this.startHeartbeat();
      this.patchSnapshot({
        status: "connected",
        reconnectAttempt: 0,
        lastError: null,
        lastConnectedAt: this.nowFn(),
        lastCloseCode: null,
      });
      if (wasReconnect) {
        try {
          this.onReconnect?.();
        } catch {
          // Isolate callback errors from socket lifecycle.
        }
      }
    };

    nextSocket.onmessage = (evt) => {
      if (this.socket !== nextSocket) return;
      const parsed = parseWsInboundMessage(evt.data);
      if (!parsed) return;

      if ("type" in parsed) {
        if (parsed.type === "connected") {
          this.patchSnapshot({
            activeChannels: parsed.channels,
          });
        } else if (parsed.type === "pong") {
          this.patchSnapshot({
            lastPongAt: parsed.timestamp,
          });
        } else if (parsed.type === "resync_required") {
          try {
            this.onResyncRequired?.(parsed.reason);
          } catch {
            // Isolate resync callback errors from socket lifecycle.
          }
        } else if (parsed.type === "server_shutdown") {
          this.patchSnapshot({
            lastError: parsed.reason || "Server restarting — reconnecting...",
          });
        }
        return;
      }

      this.registry.dispatch(parsed);
    };

    nextSocket.onerror = () => {
      if (this.socket !== nextSocket) return;
      this.patchSnapshot({
        lastError: "WebSocket connection error",
      });
    };

    nextSocket.onclose = (evt) => {
      if (this.socket !== nextSocket) return;
      this.socket = null;
      this.stopHeartbeat();

      const closeCode = typeof evt?.code === "number" ? evt.code : 1006;
      const closeReason = typeof evt?.reason === "string" ? evt.reason : "";

      if (this.manualClose) {
        this.patchSnapshot({
          status: "disconnected",
          lastCloseCode: closeCode,
        });
        return;
      }

      if (
        closeCode === WS_CLOSE_CODE_UNAUTHORIZED ||
        closeCode === WS_CLOSE_CODE_FORBIDDEN_CHANNEL
      ) {
        const message =
          closeCode === WS_CLOSE_CODE_UNAUTHORIZED
            ? closeReason || "WebSocket authentication failed (4401)"
            : closeReason ||
              "Requested channel forbidden for current role (4403)";
        this.patchSnapshot({
          status: "error",
          lastError: message,
          lastCloseCode: closeCode,
        });
        try {
          this.onAuthError?.(closeCode, message);
        } catch {
          // Isolate auth error handler exceptions.
        }
        return;
      }

      const nextAttempt = this.snapshot.reconnectAttempt + 1;
      if (
        !shouldAttemptReconnect(
          closeCode,
          false,
          this.maxReconnectAttempts,
          nextAttempt,
        )
      ) {
        this.patchSnapshot({
          status: "error",
          lastError: "Maximum WebSocket reconnect attempts reached",
          lastCloseCode: closeCode,
        });
        return;
      }

      const delayMs = calculateReconnectDelayMs(
        nextAttempt,
        this.backoff,
        this.randomFn,
      );
      this.patchSnapshot({
        status: "reconnecting",
        reconnectAttempt: nextAttempt,
        lastCloseCode: closeCode,
      });

      this.reconnectTimer = this.setTimeoutFn(() => {
        this.reconnectTimer = null;
        if (!this.manualClose) {
          this.connect();
        }
      }, delayMs);
    };
  }

  disconnect(): void {
    this.manualClose = true;
    this.clearReconnectTimer();
    this.stopHeartbeat();

    const active = this.socket;
    this.socket = null;
    if (
      active &&
      (active.readyState === WS_READY_STATE_CONNECTING ||
        active.readyState === WS_READY_STATE_OPEN)
    ) {
      active.close(1000, "Client disconnected");
    }

    this.patchSnapshot({
      status: "disconnected",
      reconnectAttempt: 0,
    });
  }

  reconnect(): void {
    this.manualClose = true;
    this.clearReconnectTimer();
    this.stopHeartbeat();

    const active = this.socket;
    this.socket = null;
    if (
      active &&
      (active.readyState === WS_READY_STATE_CONNECTING ||
        active.readyState === WS_READY_STATE_OPEN)
    ) {
      active.close(1000, "Client reconnecting");
    }

    this.manualClose = false;
    this.patchSnapshot({
      reconnectAttempt: 0,
      lastError: null,
    });
    this.connect();
  }

  private startHeartbeat(): void {
    this.stopHeartbeat();
    if (this.heartbeatIntervalMs <= 0) return;

    this.heartbeatTimer = this.setIntervalFn(() => {
      if (!this.socket || this.socket.readyState !== WS_READY_STATE_OPEN) {
        return;
      }
      const pingFrame: WsPingMessage = { type: "ping" };
      this.socket.send(JSON.stringify(pingFrame));
    }, this.heartbeatIntervalMs);
  }

  private stopHeartbeat(): void {
    if (this.heartbeatTimer !== null) {
      this.clearIntervalFn(this.heartbeatTimer);
      this.heartbeatTimer = null;
    }
  }

  private clearReconnectTimer(): void {
    if (this.reconnectTimer !== null) {
      this.clearTimeoutFn(this.reconnectTimer);
      this.reconnectTimer = null;
    }
  }

  private patchSnapshot(partial: Partial<WsClientSnapshot>): void {
    this.snapshot = {
      ...this.snapshot,
      ...partial,
      activeChannels: partial.activeChannels
        ? [...partial.activeChannels]
        : [...this.snapshot.activeChannels],
    };
    const next = this.getSnapshot();
    for (const listener of [...this.snapshotListeners]) {
      try {
        listener(next);
      } catch {
        // Ignore subscriber failures.
      }
    }
  }
}
