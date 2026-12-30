import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import {
  RealtimeSocketClient,
  WS_CLOSE_CODE_FORBIDDEN_CHANNEL,
  WS_CLOSE_CODE_UNAUTHORIZED,
  WS_READY_STATE_CLOSED,
  WS_READY_STATE_OPEN,
  buildWebSocketUrl,
  buildWsAuthHeaders,
  calculateReconnectDelayMs,
  parseWsInboundMessage,
  resolveChannelsForRole,
  shouldAttemptReconnect,
} from "../../frontend/src/lib/wsClient.ts";

const __dirname = dirname(fileURLToPath(import.meta.url));
const repoRoot = resolve(__dirname, "../..");

function createFakeTimers() {
  let nextId = 1;
  const timeouts = new Map();
  const intervals = new Map();

  return {
    timeouts,
    intervals,
    setTimeoutFn(fn, ms) {
      const id = nextId++;
      timeouts.set(id, { fn, ms });
      return id;
    },
    clearTimeoutFn(id) {
      timeouts.delete(id);
    },
    setIntervalFn(fn, ms) {
      const id = nextId++;
      intervals.set(id, { fn, ms });
      return id;
    },
    clearIntervalFn(id) {
      intervals.delete(id);
    },
    flushNextTimeout() {
      const first = timeouts.entries().next();
      if (first.done) return false;
      const [id, entry] = first.value;
      timeouts.delete(id);
      entry.fn();
      return true;
    },
    tickIntervals() {
      for (const entry of intervals.values()) {
        entry.fn();
      }
    },
  };
}

function createMockSocketFactory() {
  const sockets = [];
  const createSocket = (url, options) => {
    const socket = {
      url,
      headers: options.headers,
      readyState: 0,
      onopen: null,
      onmessage: null,
      onerror: null,
      onclose: null,
      sent: [],
      closedWith: null,
      send(data) {
        this.sent.push(data);
      },
      close(code = 1000, reason = "") {
        this.readyState = WS_READY_STATE_CLOSED;
        this.closedWith = { code, reason };
      },
      triggerOpen() {
        this.readyState = WS_READY_STATE_OPEN;
        this.onopen?.({});
      },
      triggerMessage(data) {
        this.onmessage?.({
          data: typeof data === "string" ? data : JSON.stringify(data),
        });
      },
      triggerError() {
        this.onerror?.({});
      },
      triggerClose(code = 1006, reason = "") {
        this.readyState = WS_READY_STATE_CLOSED;
        this.onclose?.({ code, reason, wasClean: code === 1000 });
      },
    };
    sockets.push(socket);
    return socket;
  };
  return { sockets, createSocket };
}

test("resolveChannelsForRole enforces docs/api-contract.md §5.7 role matrix", () => {
  assert.deepEqual(resolveChannelsForRole("waiter"), ["tables", "kds"]);
  assert.deepEqual(resolveChannelsForRole("chef"), ["kds"]);
  assert.deepEqual(resolveChannelsForRole("cashier"), ["tables", "kds"]);
  assert.deepEqual(resolveChannelsForRole("manager"), ["tables", "kds"]);

  // Chef cannot subscribe to `tables` even if requested.
  assert.deepEqual(resolveChannelsForRole("chef", ["tables", "kds"]), ["kds"]);
  assert.deepEqual(resolveChannelsForRole("chef", ["tables"]), []);

  // Deduplicates while preserving order.
  assert.deepEqual(
    resolveChannelsForRole("waiter", ["kds", "tables", "kds"]),
    ["kds", "tables"],
  );
  assert.deepEqual(resolveChannelsForRole(null), ["tables", "kds"]);
});

test("buildWebSocketUrl and buildWsAuthHeaders handle query, header, and both auth modes", () => {
  assert.deepEqual(buildWsAuthHeaders("  jwt-token-123  "), {
    Authorization: "Bearer jwt-token-123",
  });
  assert.deepEqual(buildWsAuthHeaders("   "), {});
  assert.deepEqual(buildWsAuthHeaders(null), {});

  const queryUrl = buildWebSocketUrl("https://localhost/ws", {
    token: "abc.def.ghi",
    channels: ["kds", "tables"],
    authMode: "query",
  });
  assert.equal(
    queryUrl,
    "wss://localhost/ws?token=abc.def.ghi&channels=kds%2Ctables",
  );

  const headerUrl = buildWebSocketUrl("http://localhost:8005/ws", {
    token: "abc.def.ghi",
    channels: ["kds"],
    authMode: "header",
  });
  assert.equal(headerUrl, "ws://localhost:8005/ws?channels=kds");

  const bothUrl = buildWebSocketUrl("wss://localhost/ws", {
    token: "abc.def.ghi",
    channels: ["tables", "kds"],
    authMode: "both",
  });
  assert.equal(
    bothUrl,
    "wss://localhost/ws?token=abc.def.ghi&channels=tables%2Ckds",
  );
});

test("calculateReconnectDelayMs enforces bounded exponential backoff with deterministic jitter", () => {
  const noJitter = () => 0.5;
  assert.equal(calculateReconnectDelayMs(1, undefined, noJitter), 1_000);
  assert.equal(calculateReconnectDelayMs(2, undefined, noJitter), 2_000);
  assert.equal(calculateReconnectDelayMs(3, undefined, noJitter), 4_000);
  assert.equal(calculateReconnectDelayMs(4, undefined, noJitter), 8_000);
  assert.equal(calculateReconnectDelayMs(5, undefined, noJitter), 16_000);
  assert.equal(calculateReconnectDelayMs(6, undefined, noJitter), 30_000);
  assert.equal(calculateReconnectDelayMs(7, undefined, noJitter), 30_000);

  // Jitter bounds on attempt 2 (base 2000ms, default 20% jitter => 1600..2400).
  assert.equal(calculateReconnectDelayMs(2, undefined, () => 0), 1_600);
  assert.equal(calculateReconnectDelayMs(2, undefined, () => 1), 2_400);
});

test("shouldAttemptReconnect allows transient disconnects and blocks manual/auth/cap stops", () => {
  assert.equal(shouldAttemptReconnect(1006, false, 5, 1), true);
  assert.equal(shouldAttemptReconnect(1000, false, 5, 1), true);
  assert.equal(shouldAttemptReconnect(1006, true, 5, 1), false);
  assert.equal(
    shouldAttemptReconnect(WS_CLOSE_CODE_UNAUTHORIZED, false, 5, 1),
    false,
  );
  assert.equal(
    shouldAttemptReconnect(WS_CLOSE_CODE_FORBIDDEN_CHANNEL, false, 5, 1),
    false,
  );
  assert.equal(shouldAttemptReconnect(1006, false, 3, 3), true);
  assert.equal(shouldAttemptReconnect(1006, false, 3, 4), false);
});

test("parseWsInboundMessage parses connected, pong, and all 5 canonical events", () => {
  assert.deepEqual(
    parseWsInboundMessage(
      JSON.stringify({
        type: "connected",
        tenant_id: "tenant-1",
        channels: ["kds", "tables"],
      }),
    ),
    {
      type: "connected",
      tenant_id: "tenant-1",
      channels: ["kds", "tables"],
    },
  );

  assert.deepEqual(
    parseWsInboundMessage(
      JSON.stringify({
        type: "pong",
        timestamp: "2026-12-10T12:00:00Z",
      }),
    ),
    {
      type: "pong",
      timestamp: "2026-12-10T12:00:00Z",
    },
  );

  const sampleEvents = [
    {
      event: "new_order",
      tenant_id: "t1",
      order_id: "o1",
      table_id: "tbl1",
      table_number: 5,
      table_name: "Table 5",
      source: "qr",
      status: "pending",
      items: [],
      created_at: "2026-12-10T12:00:00Z",
    },
    {
      event: "order_ready",
      tenant_id: "t1",
      order_id: "o1",
      table_id: "tbl1",
      table_number: 5,
      table_name: "Table 5",
      status: "ready",
      timestamp: "2026-12-10T12:05:00Z",
    },
    {
      event: "order_cancelled",
      tenant_id: "t1",
      order_id: "o1",
      table_id: "tbl1",
      table_number: 5,
      reason: "Customer changed mind",
      timestamp: "2026-12-10T12:02:00Z",
    },
    {
      event: "table_status_changed",
      tenant_id: "t1",
      table_id: "tbl1",
      table_number: 5,
      status: "awaiting_order",
      timestamp: "2026-12-10T12:00:00Z",
    },
    {
      event: "stock_updated",
      tenant_id: "t1",
      menu_item_id: "m1",
      stock_qty: 0,
      is_sold_out: true,
      timestamp: "2026-12-10T12:00:01Z",
    },
  ];

  for (const evt of sampleEvents) {
    assert.deepEqual(parseWsInboundMessage(JSON.stringify(evt)), evt);
  }

  assert.equal(parseWsInboundMessage("not-json"), null);
  assert.equal(parseWsInboundMessage(JSON.stringify({ event: "unknown" })), null);
  assert.equal(parseWsInboundMessage(null), null);
  assert.equal(parseWsInboundMessage([]), null);
});

test("RealtimeSocketClient manages JWT auth, ping/pong, subscriptions, backoff reconnect, 4401/4403 stop, and manual disconnect", () => {
  let token = "token-v1";
  const timers = createFakeTimers();
  const mock = createMockSocketFactory();
  const receivedOrderReady = [];
  const receivedTableChanges = [];
  const receivedAny = [];
  let reconnectCallbacks = 0;
  const authErrors = [];

  const client = new RealtimeSocketClient({
    url: "https://localhost/ws",
    getToken: () => token,
    authMode: "both",
    role: "waiter",
    events: {
      order_ready: (evt) => receivedOrderReady.push(evt.order_id),
    },
    onEvent: (evt) => receivedAny.push(evt.event),
    onReconnect: () => {
      reconnectCallbacks += 1;
    },
    onAuthError: (code, reason) => {
      authErrors.push({ code, reason });
    },
    backoff: { initialDelayMs: 500, maxDelayMs: 4000, multiplier: 2, jitterRatio: 0 },
    createSocket: mock.createSocket,
    randomFn: () => 0.5,
    setTimeoutFn: timers.setTimeoutFn,
    clearTimeoutFn: timers.clearTimeoutFn,
    setIntervalFn: timers.setIntervalFn,
    clearIntervalFn: timers.clearIntervalFn,
    nowFn: () => "2026-12-10T12:00:00Z",
  });

  // Faulty listener should not prevent healthy listeners from running.
  client.subscribe("table_status_changed", () => {
    throw new Error("boom");
  });
  const unsubscribeTable = client.subscribe("table_status_changed", (evt) => {
    receivedTableChanges.push(evt.status);
  });

  client.connect();
  assert.equal(mock.sockets.length, 1);
  assert.equal(
    mock.sockets[0].url,
    "wss://localhost/ws?token=token-v1&channels=tables%2Ckds",
  );
  assert.deepEqual(mock.sockets[0].headers, {
    Authorization: "Bearer token-v1",
  });
  assert.equal(client.getSnapshot().status, "connecting");

  mock.sockets[0].triggerOpen();
  assert.equal(client.getSnapshot().status, "connected");
  assert.equal(client.getSnapshot().lastConnectedAt, "2026-12-10T12:00:00Z");
  assert.equal(reconnectCallbacks, 0);

  // Connected frame & pong frame
  mock.sockets[0].triggerMessage({
    type: "connected",
    tenant_id: "tenant-1",
    channels: ["kds"],
  });
  assert.deepEqual(client.getSnapshot().activeChannels, ["kds"]);

  timers.tickIntervals();
  assert.deepEqual(mock.sockets[0].sent, [JSON.stringify({ type: "ping" })]);
  mock.sockets[0].triggerMessage({
    type: "pong",
    timestamp: "2026-12-10T12:00:25Z",
  });
  assert.equal(client.getSnapshot().lastPongAt, "2026-12-10T12:00:25Z");

  // Event routing + unsubscribe
  mock.sockets[0].triggerMessage({
    event: "order_ready",
    tenant_id: "tenant-1",
    order_id: "ord-1",
    table_id: "tbl-5",
    table_number: 5,
    table_name: "Table 5",
    status: "ready",
    timestamp: "2026-12-10T12:01:00Z",
  });
  mock.sockets[0].triggerMessage({
    event: "table_status_changed",
    tenant_id: "tenant-1",
    table_id: "tbl-5",
    table_number: 5,
    status: "occupied",
    timestamp: "2026-12-10T12:01:01Z",
  });
  assert.deepEqual(receivedOrderReady, ["ord-1"]);
  assert.deepEqual(receivedTableChanges, ["occupied"]);
  assert.deepEqual(receivedAny, ["order_ready", "table_status_changed"]);

  unsubscribeTable();
  mock.sockets[0].triggerMessage({
    event: "table_status_changed",
    tenant_id: "tenant-1",
    table_id: "tbl-5",
    table_number: 5,
    status: "empty",
    timestamp: "2026-12-10T12:01:02Z",
  });
  assert.deepEqual(receivedTableChanges, ["occupied"]);

  // Unexpected close triggers backoff reconnect and reads fresh token.
  token = "token-v2";
  mock.sockets[0].triggerClose(1006, "Network dropped");
  assert.equal(client.getSnapshot().status, "reconnecting");
  assert.equal(client.getSnapshot().reconnectAttempt, 1);
  assert.equal(timers.intervals.size, 0);
  assert.equal(timers.timeouts.size, 1);
  const scheduled = [...timers.timeouts.values()][0];
  assert.equal(scheduled.ms, 500);

  assert.equal(timers.flushNextTimeout(), true);
  assert.equal(mock.sockets.length, 2);
  assert.equal(
    mock.sockets[1].url,
    "wss://localhost/ws?token=token-v2&channels=tables%2Ckds",
  );
  mock.sockets[1].triggerOpen();
  assert.equal(client.getSnapshot().status, "connected");
  assert.equal(client.getSnapshot().reconnectAttempt, 0);
  assert.equal(reconnectCallbacks, 1);

  // Second drop increments backoff if disconnected again before opening, check 4401 stops retries.
  mock.sockets[1].triggerClose(WS_CLOSE_CODE_UNAUTHORIZED, "Unauthorized");
  assert.equal(client.getSnapshot().status, "error");
  assert.equal(client.getSnapshot().lastCloseCode, 4401);
  assert.equal(timers.timeouts.size, 0);
  assert.deepEqual(authErrors, [{ code: 4401, reason: "Unauthorized" }]);

  // Manual reconnect works after error, and 4403 also stops retries.
  client.reconnect();
  assert.equal(mock.sockets.length, 3);
  mock.sockets[2].triggerClose(WS_CLOSE_CODE_FORBIDDEN_CHANNEL, "Forbidden channel");
  assert.equal(client.getSnapshot().status, "error");
  assert.equal(client.getSnapshot().lastCloseCode, 4403);
  assert.equal(timers.timeouts.size, 0);
  assert.equal(authErrors.length, 2);

  // Manual disconnect closes clean and clears all timers.
  client.reconnect();
  mock.sockets[3].triggerOpen();
  client.disconnect();
  assert.equal(client.getSnapshot().status, "disconnected");
  assert.equal(timers.intervals.size, 0);
  assert.equal(timers.timeouts.size, 0);
});

test("useWebSocket hook and hooks barrel match expected exports and wiring", () => {
  const hookSource = readFileSync(
    resolve(repoRoot, "frontend/src/hooks/useWebSocket.ts"),
    "utf8",
  );
  assert.match(hookSource, /export\s+function\s+useWebSocket\b/);
  assert.match(hookSource, /\bRealtimeSocketClient\b/);
  assert.match(hookSource, /\bENV\.wsUrl\b/);
  assert.match(hookSource, /\bAuthContext\b/);

  const barrelSource = readFileSync(
    resolve(repoRoot, "frontend/src/hooks/index.ts"),
    "utf8",
  );
  assert.match(barrelSource, /\buseWebSocket\b/);
});

test("parseWsInboundMessage handles order_preparing, resync_required, and server_shutdown", () => {
  const preparing = parseWsInboundMessage({
    event: "order_preparing",
    tenant_id: "tenant-1",
    order_id: "ord-1",
    table_id: "tbl-1",
    table_number: 5,
    table_name: "Table 5",
    status: "preparing",
    timestamp: "2026-12-30T12:00:00Z",
  });
  assert.equal(preparing?.event, "order_preparing");

  const resync = parseWsInboundMessage({
    type: "resync_required",
    reason: "pubsub_reconnected",
    timestamp: "2026-12-30T12:00:01Z",
  });
  assert.deepEqual(resync, {
    type: "resync_required",
    reason: "pubsub_reconnected",
    timestamp: "2026-12-30T12:00:01Z",
  });

  const shutdown = parseWsInboundMessage({
    type: "server_shutdown",
    reason: "Server shutting down",
    reconnect: true,
    timestamp: "2026-12-30T12:00:02Z",
  });
  assert.deepEqual(shutdown, {
    type: "server_shutdown",
    reason: "Server shutting down",
    reconnect: true,
    timestamp: "2026-12-30T12:00:02Z",
  });
});

test("RealtimeSocketClient invokes onResyncRequired and records server_shutdown status", () => {
  const mock = createMockSocketFactory();
  const timers = createFakeTimers();
  let resyncReason = null;

  const client = new RealtimeSocketClient({
    url: "wss://localhost/ws",
    role: "chef",
    getToken: () => "tok-123",
    createSocket: mock.createSocket,
    onResyncRequired: (reason) => {
      resyncReason = reason ?? "default";
    },
    setTimeoutFn: timers.setTimeoutFn,
    clearTimeoutFn: timers.clearTimeoutFn,
    setIntervalFn: timers.setIntervalFn,
    clearIntervalFn: timers.clearIntervalFn,
  });

  client.connect();
  mock.sockets[0].triggerOpen();
  mock.sockets[0].triggerMessage({
    type: "resync_required",
    reason: "pubsub_reconnected",
  });
  assert.equal(resyncReason, "pubsub_reconnected");

  mock.sockets[0].triggerMessage({
    type: "server_shutdown",
    reason: "Rolling deploy",
    reconnect: true,
  });
  assert.equal(client.getSnapshot().lastError, "Rolling deploy");
  client.disconnect();
});
