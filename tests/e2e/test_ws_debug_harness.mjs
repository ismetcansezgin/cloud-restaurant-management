import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { parseWsInboundMessage } from "../../frontend/src/lib/wsClient.ts";
import {
  WS_DEBUG_EVENT_TYPES,
  WS_DEBUG_ROUTE,
  appendDebugLogEntry,
  computeDebugMetrics,
  computeDeliveryLatencyMs,
  createDebugLogEntry,
  createSyntheticSampleEvent,
  extractEventTimestamp,
  filterDebugLogEntries,
  getConnectionBadgeVariant,
  inferEventChannel,
  summarizeRealtimeEvent,
} from "../../frontend/src/lib/wsDebugHarness.ts";

const __dirname = dirname(fileURLToPath(import.meta.url));
const repoRoot = resolve(__dirname, "../..");

test("inferEventChannel and extractEventTimestamp cover all 5 canonical events", () => {
  assert.equal(inferEventChannel("new_order"), "kds");
  assert.equal(inferEventChannel("order_ready"), "kds");
  assert.equal(inferEventChannel("order_cancelled"), "kds");
  assert.equal(inferEventChannel("table_status_changed"), "tables");
  assert.equal(inferEventChannel("stock_updated"), "tables");

  for (const evtType of WS_DEBUG_EVENT_TYPES) {
    const sample = createSyntheticSampleEvent(
      evtType,
      "tenant-1",
      "2026-12-12T10:00:00.000Z",
    );
    assert.equal(extractEventTimestamp(sample), "2026-12-12T10:00:00.000Z");
  }
});

test("computeDeliveryLatencyMs computes delta, clamps skew to 0, and rejects invalid dates", () => {
  assert.equal(
    computeDeliveryLatencyMs(
      "2026-12-12T10:00:00.000Z",
      "2026-12-12T10:00:00.420Z",
    ),
    420,
  );
  // Negative clock skew clamps cleanly to 0 ms.
  assert.equal(
    computeDeliveryLatencyMs(
      "2026-12-12T10:00:05.000Z",
      "2026-12-12T10:00:00.000Z",
    ),
    0,
  );
  assert.equal(computeDeliveryLatencyMs(null, "2026-12-12T10:00:00.000Z"), null);
  assert.equal(
    computeDeliveryLatencyMs("not-a-timestamp", "2026-12-12T10:00:00.000Z"),
    null,
  );
  assert.equal(
    computeDeliveryLatencyMs("2026-12-12T10:00:00.000Z", "invalid"),
    null,
  );
});

test("createDebugLogEntry, summarizeRealtimeEvent, and appendDebugLogEntry handle all 5 events and cap size", () => {
  let log = [];
  let seq = 0;

  for (const evtType of WS_DEBUG_EVENT_TYPES) {
    seq += 1;
    const sample = createSyntheticSampleEvent(
      evtType,
      "tenant-abc",
      "2026-12-12T10:00:00.000Z",
    );
    const summary = summarizeRealtimeEvent(sample);
    assert.ok(summary.length > 0);
    const entry = createDebugLogEntry(sample, seq, {
      receivedAt: "2026-12-12T10:00:00.250Z",
      simulated: evtType === "stock_updated",
    });
    assert.equal(entry.tenantId, "tenant-abc");
    assert.equal(entry.latencyMs, 250);
    log = appendDebugLogEntry(log, entry, 3);
  }

  // Newest-first and capped at 3 entries.
  assert.equal(log.length, 3);
  assert.deepEqual(
    log.map((e) => e.sequence),
    [5, 4, 3],
  );
  assert.equal(log[0].simulated, true);
  assert.equal(log[1].simulated, false);
});

test("filterDebugLogEntries filters by event type, channel, and case-insensitive search", () => {
  const e1 = createDebugLogEntry(
    createSyntheticSampleEvent("new_order", "tenant-a", "2026-12-12T10:00:00Z"),
    1,
    { receivedAt: "2026-12-12T10:00:00.100Z" },
  );
  const e2 = createDebugLogEntry(
    createSyntheticSampleEvent(
      "table_status_changed",
      "tenant-b",
      "2026-12-12T10:00:01Z",
    ),
    2,
    { receivedAt: "2026-12-12T10:00:01.200Z" },
  );
  const e3 = createDebugLogEntry(
    createSyntheticSampleEvent(
      "order_cancelled",
      "tenant-a",
      "2026-12-12T10:00:02Z",
    ),
    3,
    { receivedAt: "2026-12-12T10:00:02.300Z" },
  );
  const entries = [e3, e2, e1];

  assert.equal(
    filterDebugLogEntries(entries, { channelFilter: "kds" }).length,
    2,
  );
  assert.equal(
    filterDebugLogEntries(entries, { eventFilter: "table_status_changed" })
      .length,
    1,
  );
  assert.deepEqual(
    filterDebugLogEntries(entries, { search: "ADANA KEBAP" }).map(
      (e) => e.sequence,
    ),
    [1],
  );
  assert.deepEqual(
    filterDebugLogEntries(entries, { search: "TENANT-B" }).map(
      (e) => e.sequence,
    ),
    [2],
  );
});

test("computeDebugMetrics computes per-event counts, live/simulated breakdown, latency stats, and NFR-1 rate", () => {
  assert.deepEqual(computeDebugMetrics([]), {
    totalReceived: 0,
    liveCount: 0,
    simulatedCount: 0,
    countsByEvent: {
      new_order: 0,
      order_preparing: 0,
      order_ready: 0,
      order_cancelled: 0,
      table_status_changed: 0,
      stock_updated: 0,
    },
    lastLatencyMs: null,
    avgLatencyMs: null,
    maxLatencyMs: null,
    subSecondDeliveryRate: null,
  });

  const e1 = createDebugLogEntry(
    createSyntheticSampleEvent("new_order", "t1", "2026-12-12T10:00:00.000Z"),
    1,
    { receivedAt: "2026-12-12T10:00:00.400Z", simulated: false }, // 400 ms
  );
  const e2 = createDebugLogEntry(
    createSyntheticSampleEvent("order_ready", "t1", "2026-12-12T10:00:01.000Z"),
    2,
    { receivedAt: "2026-12-12T10:00:02.400Z", simulated: true }, // 1400 ms (> 1s)
  );
  const e3 = createDebugLogEntry(
    createSyntheticSampleEvent(
      "table_status_changed",
      "t1",
      "2026-12-12T10:00:03.000Z",
    ),
    3,
    { receivedAt: "2026-12-12T10:00:03.600Z", simulated: false }, // 600 ms
  );

  const metrics = computeDebugMetrics([e3, e2, e1]);
  assert.equal(metrics.totalReceived, 3);
  assert.equal(metrics.liveCount, 2);
  assert.equal(metrics.simulatedCount, 1);
  assert.equal(metrics.countsByEvent.new_order, 1);
  assert.equal(metrics.countsByEvent.order_ready, 1);
  assert.equal(metrics.countsByEvent.table_status_changed, 1);
  assert.equal(metrics.countsByEvent.order_cancelled, 0);
  assert.equal(metrics.countsByEvent.stock_updated, 0);
  assert.equal(metrics.lastLatencyMs, 600);
  assert.equal(metrics.avgLatencyMs, 800);
  assert.equal(metrics.maxLatencyMs, 1400);
  assert.equal(metrics.subSecondDeliveryRate, 67);
});

test("createSyntheticSampleEvent generates contract-valid payloads for all 5 events", () => {
  for (const evtType of WS_DEBUG_EVENT_TYPES) {
    const sample = createSyntheticSampleEvent(
      evtType,
      "tenant-123",
      "2026-12-12T11:00:00Z",
    );
    const parsed = parseWsInboundMessage(JSON.stringify(sample));
    assert.deepEqual(parsed, sample);
  }
});

test("getConnectionBadgeVariant maps every WsConnectionStatus state", () => {
  assert.equal(getConnectionBadgeVariant("connected"), "success");
  assert.equal(getConnectionBadgeVariant("reconnecting"), "warning");
  assert.equal(getConnectionBadgeVariant("connecting"), "info");
  assert.equal(getConnectionBadgeVariant("error"), "danger");
  assert.equal(getConnectionBadgeVariant("idle"), "neutral");
  assert.equal(getConnectionBadgeVariant("disconnected"), "neutral");
});

test("WsDebugHarnessPage, App, AppShell, and env wire dev-gated debug harness route", () => {
  const envSource = readFileSync(
    resolve(repoRoot, "frontend/src/lib/env.ts"),
    "utf8",
  );
  assert.match(envSource, /\bwsDebugEnabled\b/);
  assert.match(envSource, /import\.meta\.env\.DEV/);

  const pageSource = readFileSync(
    resolve(repoRoot, "frontend/src/pages/WsDebugHarnessPage.tsx"),
    "utf8",
  );
  assert.match(pageSource, /export\s+function\s+WsDebugHarnessPage\b/);
  assert.match(pageSource, /\buseWebSocket\b/);

  const appSource = readFileSync(
    resolve(repoRoot, "frontend/src/App.tsx"),
    "utf8",
  );
  assert.match(appSource, /\bENV\.wsDebugEnabled\b/);
  assert.match(appSource, /\bWS_DEBUG_ROUTE\b/);
  assert.match(appSource, /\bWsDebugHarnessPage\b/);

  const shellSource = readFileSync(
    resolve(repoRoot, "frontend/src/components/AppShell.tsx"),
    "utf8",
  );
  assert.match(shellSource, /\bENV\.wsDebugEnabled\b/);
  assert.match(shellSource, /\bWS_DEBUG_ROUTE\b/);
  assert.equal(WS_DEBUG_ROUTE, "/dev/ws-debug");

  const hookSource = readFileSync(
    resolve(repoRoot, "frontend/src/hooks/useWebSocket.ts"),
    "utf8",
  );
  assert.match(hookSource, /options\.role\s*!==\s*undefined/);
});
