import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import {
  KDS_AUDIO_MUTE_STORAGE_KEY,
  KDS_CHIME_PRESETS,
  createKdsAudioAlert,
} from "../../frontend/src/lib/kdsAudioAlert.ts";
import {
  KDS_URGENT_THRESHOLD_SECONDS,
  KDS_WARNING_THRESHOLD_SECONDS,
  computeElapsedSeconds,
  computeKdsSummary,
  countOrderItemUnits,
  createPreviewKdsOrders,
  formatElapsedTimer,
  getKdsUrgencyLevel,
  getOrderSourceMeta,
  removeKdsOrderById,
  sortKdsOrdersFifo,
  upsertNewOrderEventFifo,
} from "../../frontend/src/lib/kdsTicket.ts";

const __dirname = dirname(fileURLToPath(import.meta.url));
const repoRoot = resolve(__dirname, "../..");

function createMockAudioHarness(initialState = "suspended") {
  const oscillators = [];
  const gains = [];
  let state = initialState;
  let resumeCalls = 0;
  let closeCalls = 0;

  const ctx = {
    get state() {
      return state;
    },
    currentTime: 10.0,
    destination: { kind: "speakers" },
    createOscillator() {
      const osc = {
        type: "sine",
        frequencyValues: [],
        frequency: {
          setValueAtTime(v, t) {
            osc.frequencyValues.push({ v, t });
          },
          linearRampToValueAtTime() {},
          exponentialRampToValueAtTime() {},
        },
        connectedTo: null,
        startedAt: null,
        stoppedAt: null,
        connect(dest) {
          this.connectedTo = dest;
          return dest;
        },
        start(when) {
          this.startedAt = when;
        },
        stop(when) {
          this.stoppedAt = when;
        },
      };
      oscillators.push(osc);
      return osc;
    },
    createGain() {
      const gainNode = {
        gainEvents: [],
        gain: {
          setValueAtTime(v, t) {
            gainNode.gainEvents.push({ op: "set", v, t });
          },
          linearRampToValueAtTime(v, t) {
            gainNode.gainEvents.push({ op: "linear", v, t });
          },
          exponentialRampToValueAtTime(v, t) {
            gainNode.gainEvents.push({ op: "exp", v, t });
          },
        },
        connectedTo: null,
        connect(dest) {
          this.connectedTo = dest;
          return dest;
        },
      };
      gains.push(gainNode);
      return gainNode;
    },
    async resume() {
      resumeCalls += 1;
      state = "running";
    },
    async close() {
      closeCalls += 1;
      state = "closed";
    },
  };

  return {
    ctx,
    oscillators,
    gains,
    getResumeCalls: () => resumeCalls,
    getCloseCalls: () => closeCalls,
  };
}

function createMemoryStorage(seed = {}) {
  const data = new Map(Object.entries(seed));
  return {
    getItem(key) {
      return data.has(key) ? data.get(key) : null;
    },
    setItem(key, value) {
      data.set(key, String(value));
    },
  };
}

test("sortKdsOrdersFifo sorts ascending by created_at and order_id without mutating input", () => {
  const unsorted = [
    {
      order_id: "ord-b",
      table_id: "t2",
      table_number: 2,
      table_name: "Table 2",
      source: "waiter",
      status: "pending",
      items: [],
      created_at: "2026-12-14T12:00:05Z",
    },
    {
      order_id: "ord-a2",
      table_id: "t1",
      table_number: 1,
      table_name: "Table 1",
      source: "qr",
      status: "pending",
      items: [],
      created_at: "2026-12-14T12:00:00Z",
    },
    {
      order_id: "ord-a1",
      table_id: "t3",
      table_number: 3,
      table_name: "Table 3",
      source: "qr",
      status: "preparing",
      items: [],
      created_at: "2026-12-14T12:00:00Z",
    },
  ];
  const copy = [...unsorted];
  const sorted = sortKdsOrdersFifo(unsorted);

  assert.deepEqual(
    sorted.map((o) => o.order_id),
    ["ord-a1", "ord-a2", "ord-b"],
  );
  assert.deepEqual(unsorted, copy);
});

test("computeElapsedSeconds, formatElapsedTimer, and getKdsUrgencyLevel enforce thresholds and formats", () => {
  const nowMs = Date.parse("2026-12-14T12:30:00Z");

  assert.equal(
    computeElapsedSeconds("2026-12-14T12:25:51Z", nowMs),
    249,
  );
  assert.equal(formatElapsedTimer(249), "04:09");
  assert.equal(formatElapsedTimer(3_725), "1:02:05");

  // Negative clock skew & invalid timestamps clamp cleanly to 0
  assert.equal(computeElapsedSeconds("2026-12-14T12:40:00Z", nowMs), 0);
  assert.equal(computeElapsedSeconds("not-a-date", nowMs), 0);

  assert.equal(
    getKdsUrgencyLevel(KDS_WARNING_THRESHOLD_SECONDS - 1),
    "normal",
  );
  assert.equal(
    getKdsUrgencyLevel(KDS_WARNING_THRESHOLD_SECONDS),
    "warning",
  );
  assert.equal(
    getKdsUrgencyLevel(KDS_URGENT_THRESHOLD_SECONDS - 1),
    "warning",
  );
  assert.equal(
    getKdsUrgencyLevel(KDS_URGENT_THRESHOLD_SECONDS),
    "urgent",
  );
});

test("upsertNewOrderEventFifo, removeKdsOrderById, countOrderItemUnits, getOrderSourceMeta, and computeKdsSummary manage queue state", () => {
  const nowMs = Date.parse("2026-12-14T12:30:00Z");
  const initial = createPreviewKdsOrders(nowMs);
  assert.equal(initial.length, 4);

  const initialSummary = computeKdsSummary(initial, nowMs);
  assert.deepEqual(initialSummary, {
    total: 4,
    pending: 2,
    preparing: 2,
    qrCount: 2,
    waiterCount: 2,
    urgentCount: 1,
  });

  assert.deepEqual(getOrderSourceMeta("qr"), {
    label: "QR",
    badgeVariant: "brand",
  });
  assert.deepEqual(getOrderSourceMeta("waiter"), {
    label: "Waiter",
    badgeVariant: "info",
  });
  assert.equal(countOrderItemUnits(initial[0]), 3);

  const incomingEvent = {
    event: "new_order",
    tenant_id: "tenant-1",
    order_id: "ord-new-1",
    table_id: "tbl-9",
    table_number: 9,
    table_name: "Table 9",
    source: "qr",
    status: "pending",
    items: [
      { menu_item_id: "m1", name: "Ayran", quantity: 4, notes: null },
    ],
    created_at: new Date(nowMs - 5_000).toISOString(),
  };

  const inserted = upsertNewOrderEventFifo(initial, incomingEvent);
  assert.equal(inserted.length, 5);
  assert.equal(inserted[4].order_id, "ord-new-1");

  // Re-receiving the same order_id deduplicates cleanly.
  const deduped = upsertNewOrderEventFifo(inserted, incomingEvent);
  assert.equal(deduped.length, 5);

  const afterRemove = removeKdsOrderById(deduped, "ord-new-1");
  assert.equal(afterRemove.length, 4);
  assert.equal(
    afterRemove.some((o) => o.order_id === "ord-new-1"),
    false,
  );
});

test("createKdsAudioAlert synthesizes Web Audio chimes, persists mute toggle, and handles locked/unsupported contexts", async () => {
  const harness = createMockAudioHarness("suspended");
  const storage = createMemoryStorage();

  const alert = createKdsAudioAlert({
    createAudioContext: () => harness.ctx,
    storage,
  });

  assert.equal(alert.isMuted(), false);
  assert.equal(alert.getAudioState(), "locked");

  const unlockedState = await alert.unlock();
  assert.equal(unlockedState, "unlocked");
  assert.equal(harness.getResumeCalls(), 1);

  const playRes = await alert.playChime("new_order");
  assert.deepEqual(playRes, { played: true, reason: "played" });
  assert.equal(harness.oscillators.length, KDS_CHIME_PRESETS.new_order.length);
  assert.equal(harness.gains.length, KDS_CHIME_PRESETS.new_order.length);
  assert.equal(
    harness.oscillators[0].frequencyValues[0].v,
    KDS_CHIME_PRESETS.new_order[0].frequencyHz,
  );

  // Mute toggle persists to storage and skips oscillator synthesis
  assert.equal(alert.toggleMute(), true);
  assert.equal(storage.getItem(KDS_AUDIO_MUTE_STORAGE_KEY), "true");
  assert.deepEqual(await alert.playChime("urgent"), {
    played: false,
    reason: "muted",
  });

  // Unmute & verify urgent preset plays 3 tones
  assert.equal(alert.setMuted(false), false);
  assert.equal(storage.getItem(KDS_AUDIO_MUTE_STORAGE_KEY), "false");
  const urgentRes = await alert.playChime("urgent");
  assert.deepEqual(urgentRes, { played: true, reason: "played" });
  assert.equal(
    harness.oscillators.length,
    KDS_CHIME_PRESETS.new_order.length + KDS_CHIME_PRESETS.urgent.length,
  );

  await alert.dispose();
  assert.equal(harness.getCloseCalls(), 1);

  // Blocked resume returns "locked"
  const lockedAlert = createKdsAudioAlert({
    createAudioContext: () => ({
      state: "suspended",
      currentTime: 0,
      destination: {},
      createOscillator() {
        throw new Error("should not play");
      },
      createGain() {
        throw new Error("should not play");
      },
      async resume() {
        throw new Error("NotAllowedError");
      },
      async close() {},
    }),
    storage: createMemoryStorage(),
  });
  assert.equal(await lockedAlert.unlock(), "locked");
  assert.deepEqual(await lockedAlert.playChime(), {
    played: false,
    reason: "locked",
  });

  // Missing AudioContext returns "unsupported"
  const unsupportedAlert = createKdsAudioAlert({
    createAudioContext: null,
    storage: null,
  });
  assert.equal(unsupportedAlert.getAudioState(), "unsupported");
  assert.deepEqual(await unsupportedAlert.playChime(), {
    played: false,
    reason: "unsupported",
  });
});

test("KDS components, barrel, and RouteViews wire KdsTicketCard, KdsAudioControls, and Web Audio utility", () => {
  const controlsSource = readFileSync(
    resolve(repoRoot, "frontend/src/components/kds/KdsAudioControls.tsx"),
    "utf8",
  );
  assert.match(controlsSource, /export\s+function\s+KdsAudioControls\b/);
  assert.match(controlsSource, /Enable Kitchen Sound Alerts/);
  assert.match(controlsSource, /Mute Alerts/);

  const cardSource = readFileSync(
    resolve(repoRoot, "frontend/src/components/kds/KdsTicketCard.tsx"),
    "utf8",
  );
  assert.match(cardSource, /export\s+function\s+KdsTicketCard\b/);
  assert.match(cardSource, /Mark Ready/);
  assert.match(cardSource, /data-order-status/);

  const barrelSource = readFileSync(
    resolve(repoRoot, "frontend/src/components/kds/index.ts"),
    "utf8",
  );
  assert.match(barrelSource, /\bKdsTicketCard\b/);
  assert.match(barrelSource, /\bKdsAudioControls\b/);

  const routeViewsSource = readFileSync(
    resolve(repoRoot, "frontend/src/pages/RouteViews.tsx"),
    "utf8",
  );
  assert.match(routeViewsSource, /\bKdsTicketCard\b/);
  assert.match(routeViewsSource, /\bKdsAudioControls\b/);
  assert.match(routeViewsSource, /\bcreateKdsAudioAlert\b/);
});
