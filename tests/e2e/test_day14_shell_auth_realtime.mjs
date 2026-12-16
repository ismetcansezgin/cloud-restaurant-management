import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import {
  getTokenRefreshDelayMs,
  parseJwtExpirationMs,
} from "../../frontend/src/lib/authState.ts";
import {
  MAX_RECENT_REALTIME_EVENTS,
  createInitialRealtimeStoreState,
  formatRealtimeToastForRole,
  getRoleShellConfig,
  getShellNavLinks,
  getWsIndicatorMeta,
  realtimeStoreReducer,
} from "../../frontend/src/lib/realtimeStore.ts";

const __dirname = dirname(fileURLToPath(import.meta.url));
const repoRoot = resolve(__dirname, "../..");

function makeJwtWithExp(expSeconds) {
  const header = Buffer.from(
    JSON.stringify({ alg: "HS256", typ: "JWT" }),
  ).toString("base64url");
  const payload = Buffer.from(
    JSON.stringify({ sub: "user-1", exp: expSeconds }),
  ).toString("base64url");
  return `${header}.${payload}.sig`;
}

test("parseJwtExpirationMs and getTokenRefreshDelayMs handle valid, expired, and malformed tokens", () => {
  const expSeconds = 1_800_000_000;
  const token = makeJwtWithExp(expSeconds);

  assert.equal(parseJwtExpirationMs(token), expSeconds * 1000);
  assert.equal(parseJwtExpirationMs(null), null);
  assert.equal(parseJwtExpirationMs(undefined), null);
  assert.equal(parseJwtExpirationMs("not-a-jwt"), null);
  assert.equal(parseJwtExpirationMs("a.!!!.c"), null);

  const nowMs = expSeconds * 1000 - 120_000;
  assert.equal(getTokenRefreshDelayMs(token, nowMs, 60_000), 60_000);
  assert.equal(getTokenRefreshDelayMs(token, expSeconds * 1000 - 10_000, 60_000), 0);
  assert.equal(getTokenRefreshDelayMs("bad-token", nowMs, 60_000), null);
});

test("getRoleShellConfig and getShellNavLinks expose tailored titles and routes per role", () => {
  assert.equal(getRoleShellConfig("waiter").workspaceTitle, "Waiter Tablet");
  assert.equal(getRoleShellConfig("waiter").homeRoute, "/waiter");
  assert.equal(getRoleShellConfig("chef").workspaceTitle, "Kitchen Display");
  assert.equal(getRoleShellConfig("chef").homeRoute, "/kds");
  assert.equal(getRoleShellConfig("cashier").workspaceTitle, "Cashier Desk");
  assert.equal(getRoleShellConfig("cashier").homeRoute, "/cashier");
  assert.equal(getRoleShellConfig("manager").workspaceTitle, "Manager Console");
  assert.equal(getRoleShellConfig("manager").homeRoute, "/manager");

  assert.deepEqual(
    getShellNavLinks(null, true).map((link) => link.to),
    ["/login", "/qr/demo-token"],
  );
  assert.deepEqual(
    getShellNavLinks("waiter", false).map((link) => link.to),
    ["/waiter", "/qr/demo-token"],
  );
  assert.deepEqual(
    getShellNavLinks("chef", true).map((link) => link.to),
    ["/kds", "/qr/demo-token", "/dev/ws-debug"],
  );
  assert.deepEqual(
    getShellNavLinks("cashier", false).map((link) => link.to),
    ["/cashier", "/qr/demo-token"],
  );
  assert.deepEqual(
    getShellNavLinks("manager", true).map((link) => link.to),
    ["/manager", "/waiter", "/kds", "/cashier", "/qr/demo-token", "/dev/ws-debug"],
  );
});

test("getWsIndicatorMeta maps all 6 WebSocket connection statuses accurately", () => {
  const connected = getWsIndicatorMeta("connected", 0, null);
  assert.equal(connected.label, "WS Live");
  assert.equal(connected.tone, "emerald");
  assert.equal(connected.canReconnect, false);

  const connecting = getWsIndicatorMeta("connecting", 0, null);
  assert.equal(connecting.tone, "blue");
  assert.equal(connecting.pulse, true);
  assert.equal(connecting.canReconnect, false);

  const reconnecting = getWsIndicatorMeta("reconnecting", 3, "Socket dropped");
  assert.equal(reconnecting.label, "Reconnecting #3");
  assert.equal(reconnecting.shortLabel, "Retry #3");
  assert.equal(reconnecting.tone, "amber");
  assert.equal(reconnecting.pulse, true);
  assert.equal(reconnecting.canReconnect, true);
  assert.equal(reconnecting.detail, "Socket dropped");

  const disconnected = getWsIndicatorMeta("disconnected", 0, null);
  assert.equal(disconnected.label, "WS Offline");
  assert.equal(disconnected.tone, "slate");
  assert.equal(disconnected.canReconnect, true);

  const error = getWsIndicatorMeta("error", 1, "Handshake rejected (4401)");
  assert.equal(error.label, "WS Error");
  assert.equal(error.tone, "red");
  assert.equal(error.canReconnect, true);
  assert.equal(error.detail, "Handshake rejected (4401)");

  const idle = getWsIndicatorMeta("idle", 0, null);
  assert.equal(idle.label, "WS Standby");
  assert.equal(idle.canReconnect, false);
});

test("formatRealtimeToastForRole scopes toast notifications to relevant staff roles", () => {
  const readyEvent = {
    event: "order_ready",
    tenant_id: "t-1",
    order_id: "o-1",
    table_id: "tb-1",
    table_number: 4,
    table_name: "Window 4",
    status: "ready",
    timestamp: "2026-12-16T12:00:00Z",
  };
  assert.equal(formatRealtimeToastForRole(readyEvent, null), null);
  assert.equal(formatRealtimeToastForRole(readyEvent, "chef"), null);
  assert.equal(formatRealtimeToastForRole(readyEvent, "waiter")?.variant, "success");
  assert.equal(formatRealtimeToastForRole(readyEvent, "cashier")?.title, "Order Ready · Table 4");
  assert.equal(formatRealtimeToastForRole(readyEvent, "manager")?.variant, "success");

  const newOrderEvent = {
    event: "new_order",
    tenant_id: "t-1",
    order_id: "o-2",
    table_id: "tb-2",
    table_number: 7,
    table_name: "Patio 7",
    source: "qr",
    status: "pending",
    items: [{ menu_item_id: "m-1", name: "Burger", quantity: 2 }],
    created_at: "2026-12-16T12:01:00Z",
  };
  assert.equal(formatRealtimeToastForRole(newOrderEvent, "waiter"), null);
  assert.equal(formatRealtimeToastForRole(newOrderEvent, "cashier"), null);
  assert.equal(formatRealtimeToastForRole(newOrderEvent, "chef")?.variant, "info");
  assert.match(formatRealtimeToastForRole(newOrderEvent, "manager")?.description ?? "", /1 item via QR Menu/);

  const soldOutEvent = {
    event: "stock_updated",
    tenant_id: "t-1",
    menu_item_id: "item-42",
    stock_qty: 0,
    is_sold_out: true,
    timestamp: "2026-12-16T12:02:00Z",
  };
  assert.equal(formatRealtimeToastForRole(soldOutEvent, "cashier"), null);
  assert.equal(formatRealtimeToastForRole(soldOutEvent, "waiter")?.variant, "warning");

  const inStockEvent = { ...soldOutEvent, stock_qty: 12, is_sold_out: false };
  assert.equal(formatRealtimeToastForRole(inStockEvent, "waiter"), null);

  const cancelledEvent = {
    event: "order_cancelled",
    tenant_id: "t-1",
    order_id: "o-3",
    table_id: "tb-3",
    table_number: 2,
    reason: "Customer changed mind",
    timestamp: "2026-12-16T12:03:00Z",
  };
  assert.equal(formatRealtimeToastForRole(cancelledEvent, "cashier")?.variant, "warning");
});

test("realtimeStoreReducer caps recent events at MAX_RECENT_REALTIME_EVENTS and resets cleanly", () => {
  let state = createInitialRealtimeStoreState();

  for (let i = 1; i <= MAX_RECENT_REALTIME_EVENTS + 5; i += 1) {
    state = realtimeStoreReducer(state, {
      type: "EVENT_RECEIVED",
      event: {
        event: "table_status_changed",
        tenant_id: "t-1",
        table_id: `tb-${i}`,
        table_number: i,
        status: "occupied",
        timestamp: `2026-12-16T12:00:${String(i).padStart(2, "0")}Z`,
      },
      receivedAt: `2026-12-16T12:00:${String(i).padStart(2, "0")}Z`,
    });
  }

  assert.equal(state.eventCount, MAX_RECENT_REALTIME_EVENTS + 5);
  assert.equal(state.recentEvents.length, MAX_RECENT_REALTIME_EVENTS);
  assert.equal(state.lastEvent?.table_number, MAX_RECENT_REALTIME_EVENTS + 5);

  state = realtimeStoreReducer(state, { type: "RECONNECTED" });
  assert.equal(state.reconnectCount, 1);

  state = realtimeStoreReducer(state, { type: "CLEAR_EVENTS" });
  assert.equal(state.recentEvents.length, 0);
  assert.equal(state.lastEvent, null);
  assert.equal(state.reconnectCount, 1);

  state = realtimeStoreReducer(state, { type: "RESET" });
  assert.deepEqual(state, createInitialRealtimeStoreState());
});

test("Day 14 shell, auth refresh, realtime store, and CI contracts are wired in frontend source", () => {
  const apiClientSrc = readFileSync(
    resolve(repoRoot, "frontend/src/lib/apiClient.ts"),
    "utf8",
  );
  assert.match(apiClientSrc, /export\s+async\s+function\s+refreshAccessToken\b/);
  assert.ok(apiClientSrc.includes('"/auth/refresh"'));
  assert.ok(apiClientSrc.includes('"/auth/login"'));
  assert.ok(apiClientSrc.includes('"/auth/logout"'));
  assert.ok(apiClientSrc.includes("inflightRefresh"));
  assert.ok(apiClientSrc.includes("_retry"));
  assert.ok(apiClientSrc.includes("unauthorizedHandler?.()"));
  assert.ok(apiClientSrc.includes("payload?.detail"));

  const authContextSrc = readFileSync(
    resolve(repoRoot, "frontend/src/context/AuthContext.tsx"),
    "utf8",
  );
  assert.match(authContextSrc, /\buseToast\b/);
  assert.match(authContextSrc, /\brefreshSession\b/);
  assert.match(authContextSrc, /\bgetTokenRefreshDelayMs\b/);
  assert.ok(authContextSrc.includes("registerUnauthorizedHandler"));
  assert.ok(authContextSrc.includes("error.status === 401 || error.status === 403"));
  assert.ok(authContextSrc.includes('navigate("/login", { replace: true })'));

  const realtimeCtxSrc = readFileSync(
    resolve(repoRoot, "frontend/src/context/RealtimeContext.tsx"),
    "utf8",
  );
  assert.match(realtimeCtxSrc, /export\s+function\s+RealtimeProvider\b/);
  assert.match(realtimeCtxSrc, /export\s+function\s+useRealtime\b/);
  assert.match(realtimeCtxSrc, /\buseWebSocket\b/);
  assert.match(realtimeCtxSrc, /\bWS_CLOSE_CODE_UNAUTHORIZED\b/);
  assert.match(realtimeCtxSrc, /\bWS_CLOSE_CODE_FORBIDDEN_CHANNEL\b/);

  const wsBadgeSrc = readFileSync(
    resolve(repoRoot, "frontend/src/components/WsConnectionBadge.tsx"),
    "utf8",
  );
  assert.match(wsBadgeSrc, /data-testid="ws-connection-badge"/);
  assert.match(wsBadgeSrc, /data-ws-status=\{status\}/);
  assert.match(wsBadgeSrc, /\bgetWsIndicatorMeta\b/);

  const appShellSrc = readFileSync(
    resolve(repoRoot, "frontend/src/components/AppShell.tsx"),
    "utf8",
  );
  assert.match(appShellSrc, /\bWsConnectionBadge\b/);
  assert.match(appShellSrc, /\bgetRoleShellConfig\b/);
  assert.match(appShellSrc, /\bgetShellNavLinks\b/);
  assert.match(appShellSrc, /\bshowToast\b/);
  assert.match(appShellSrc, /data-role-shell=/);

  const appSrc = readFileSync(
    resolve(repoRoot, "frontend/src/App.tsx"),
    "utf8",
  );
  assert.match(appSrc, /<AuthProvider>[\s\S]*<RealtimeProvider>[\s\S]*<AppRoutes\s*\/>[\s\S]*<\/RealtimeProvider>[\s\S]*<\/AuthProvider>/);
});
