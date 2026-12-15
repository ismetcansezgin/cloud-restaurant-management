import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import {
  DEFAULT_TOAST_DURATION_MS,
  MAX_VISIBLE_TOASTS,
  dismissToastById,
  enqueueToast,
} from "../../frontend/src/lib/toastQueue.ts";

const __dirname = dirname(fileURLToPath(import.meta.url));
const repoRoot = resolve(__dirname, "../..");

test("enqueueToast applies default variant/duration and enforces MAX_VISIBLE_TOASTS", () => {
  let queue = [];
  let seq = 0;
  const nextId = () => `id-${++seq}`;

  for (let i = 1; i <= MAX_VISIBLE_TOASTS + 2; i += 1) {
    const res = enqueueToast(
      queue,
      { title: `Notification ${i}` },
      nextId,
    );
    queue = res.nextQueue;
    assert.equal(res.item.variant, "info");
    assert.equal(res.item.durationMs, DEFAULT_TOAST_DURATION_MS);
  }

  assert.equal(queue.length, MAX_VISIBLE_TOASTS);
  assert.deepEqual(
    queue.map((t) => t.title),
    [
      "Notification 3",
      "Notification 4",
      "Notification 5",
      "Notification 6",
    ],
  );
});

test("dismissToastById removes only the matching toast while preserving others", () => {
  let queue = [];
  queue = enqueueToast(
    queue,
    { title: "Saved", variant: "success", durationMs: 3000 },
    () => "t1",
  ).nextQueue;
  queue = enqueueToast(
    queue,
    { title: "Sold out", description: "Item #5", variant: "error" },
    () => "t2",
  ).nextQueue;

  const afterDismiss = dismissToastById(queue, "t1");
  assert.equal(afterDismiss.length, 1);
  assert.equal(afterDismiss[0].id, "t2");
  assert.equal(afterDismiss[0].variant, "error");
});

test("frontend/src/types/api.ts exports all frozen docs/api-contract.md domain types", () => {
  const apiTypesSource = readFileSync(
    resolve(repoRoot, "frontend/src/types/api.ts"),
    "utf8",
  );
  const expectedExports = [
    "MenuItemDto",
    "TableDto",
    "OrderResponse",
    "QrMenuResponse",
    "KdsOrderDto",
    "RealtimeEvent",
    "TableBillPreviewResponse",
    "ClosedBillResponse",
    "RevenueReportResponse",
    "AuditLogEntry",
  ];
  for (const symbol of expectedExports) {
    assert.match(
      apiTypesSource,
      new RegExp(`export\\s+(?:interface|type)\\s+${symbol}\\b`),
      `Missing exported contract symbol: ${symbol}`,
    );
  }
});

test("frontend/src/components/ui/index.ts exports all Day 06 UI primitives", () => {
  const barrelSource = readFileSync(
    resolve(repoRoot, "frontend/src/components/ui/index.ts"),
    "utf8",
  );
  const expectedExports = [
    "Badge",
    "Modal",
    "ToastProvider",
    "useToast",
    "LoadingState",
    "ErrorState",
    "EmptyState",
    "TableGridSkeleton",
  ];
  for (const symbol of expectedExports) {
    assert.match(
      barrelSource,
      new RegExp(`\\b${symbol}\\b`),
      `Missing UI barrel export: ${symbol}`,
    );
  }
});
