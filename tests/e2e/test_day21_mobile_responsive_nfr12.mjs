import assert from "node:assert/strict";
import { existsSync, readdirSync, readFileSync } from "node:fs";
import { resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const __dirname = fileURLToPath(new URL(".", import.meta.url));
const repoRoot = resolve(__dirname, "../..");

function readRepoFile(relPath) {
  return readFileSync(resolve(repoRoot, relPath), "utf8");
}

test("index.html enables viewport-fit=cover and mobile metadata without blocking pinch-zoom", () => {
  const html = readRepoFile("frontend/index.html");
  const viewportMatch = /<meta\s+name=["']viewport["']\s+content=["']([^"']+)["']/i.exec(
    html,
  );
  assert.ok(viewportMatch, "Missing viewport meta tag");
  const content = viewportMatch[1].toLowerCase();
  assert.match(content, /width=device-width/);
  assert.match(content, /initial-scale=1/);
  assert.match(content, /viewport-fit=cover/);
  assert.doesNotMatch(content, /user-scalable=no|maximum-scale=1/);

  assert.match(html, /<meta\s+name=["']theme-color["']\s+content=["']#0f766e["']/i);
  assert.match(html, /<meta\s+name=["']mobile-web-app-capable["']\s+content=["']yes["']/i);
  assert.match(
    html,
    /<meta\s+name=["']apple-mobile-web-app-status-bar-style["']\s+content=["']default["']/i,
  );
});

test("index.css defines iOS Safari 16px touch input zoom guard, dvh helpers, safe-area insets, and print reset", () => {
  const css = readRepoFile("frontend/src/index.css");

  assert.match(css, /-webkit-text-size-adjust:\s*100%/);
  assert.match(css, /overflow-x:\s*clip/);
  assert.match(css, /touch-action:\s*manipulation/);
  assert.match(css, /@media\s*\(\s*hover:\s*none\s*\)\s*and\s*\(\s*pointer:\s*coarse\s*\)/);
  assert.match(css, /font-size:\s*16px\s*!important/);

  for (const snippet of [
    "100dvh",
    "85dvh",
    "70dvh",
    "env(safe-area-inset-top)",
    "env(safe-area-inset-bottom)",
    "overscroll-behavior-y: contain",
    "-webkit-overflow-scrolling: touch",
    "scrollbar-width: thin",
  ]) {
    assert.ok(css.includes(snippet), `Missing ${snippet} in frontend/src/index.css`);
  }

  assert.match(css, /@media print\s*\{[\s\S]*?\.max-h-modal-safe/);
});

test("AppShell, QrShell, and QrMobileMenuLayout use sticky-safe overflow-x-clip and safe-area padding", () => {
  const appShell = readRepoFile("frontend/src/components/AppShell.tsx");
  const qrShell = readRepoFile("frontend/src/components/QrShell.tsx");
  const qrLayout = readRepoFile("frontend/src/components/qr/QrMobileMenuLayout.tsx");

  for (const [name, source] of [
    ["AppShell.tsx", appShell],
    ["QrShell.tsx", qrShell],
    ["QrMobileMenuLayout.tsx", qrLayout],
  ]) {
    assert.match(source, /overflow-x-clip/, `${name} should use overflow-x-clip`);
    assert.doesNotMatch(
      source,
      /overflow-x-hidden/,
      `${name} should not use overflow-x-hidden on sticky ancestors`,
    );
  }

  assert.match(appShell, /min-h-dvh-safe/);
  assert.match(appShell, /pt-safe/);
  assert.match(qrShell, /min-h-dvh-safe/);
  assert.match(qrShell, /pt-safe/);
  assert.match(qrLayout, /pb-28/);
  assert.match(qrLayout, /pb-safe/);
  assert.match(qrLayout, /scrollbar-thin-x/);
  assert.match(qrLayout, /min-h-\[44px\]/);
  assert.doesNotMatch(qrLayout, /min-w-\[180px\]/);
});

test("Toast, Modal, QrCartDrawer, and WaiterOrderDrawer enforce mobile bounds, dvh sizing, scroll lock, and safe areas", () => {
  const toast = readRepoFile("frontend/src/components/ui/Toast.tsx");
  assert.match(toast, /inset-x-3/);
  assert.match(toast, /pb-safe/);
  assert.doesNotMatch(toast, /fixed bottom-4 right-4 z-50 flex w-full/);

  const modal = readRepoFile("frontend/src/components/ui/Modal.tsx");
  assert.match(modal, /max-h-modal-safe/);
  assert.match(modal, /overscroll-contain-y/);
  assert.match(modal, /pb-safe/);

  const qrDrawer = readRepoFile("frontend/src/components/qr/QrCartDrawer.tsx");
  assert.match(qrDrawer, /max-h-drawer-safe/);
  assert.match(qrDrawer, /overscroll-contain-y/);
  assert.match(qrDrawer, /pb-safe/);
  assert.match(qrDrawer, /min-h-\[44px\]/);

  const waiterDrawer = readRepoFile(
    "frontend/src/components/waiter/WaiterOrderDrawer.tsx",
  );
  assert.match(waiterDrawer, /document\.body\.style\.overflow\s*=\s*["']hidden["']/);
  assert.match(waiterDrawer, /h-dvh-safe/);
  assert.match(waiterDrawer, /pt-safe/);
  assert.match(waiterDrawer, /pb-safe/);
  assert.match(waiterDrawer, /overscroll-contain-y/);
  assert.match(waiterDrawer, /h-9 w-9/);
});

test("Waiter, KDS, and Cashier components enforce mobile wrapping, scrolling, and touch targets", () => {
  const tableGrid = readRepoFile("frontend/src/components/waiter/TablePlanGrid.tsx");
  assert.match(tableGrid, /break-words/);
  assert.match(tableGrid, /p-3[\s\S]*?sm:p-4/);
  assert.match(tableGrid, /flex w-full items-center gap-2 sm:w-auto/);

  const tableDetail = readRepoFile(
    "frontend/src/components/waiter/TableDetailPanel.tsx",
  );
  assert.match(tableDetail, /grid-cols-1 gap-1\.5 sm:grid-cols-3/);
  assert.match(tableDetail, /min-h-\[42px\]/);

  const kdsCard = readRepoFile("frontend/src/components/kds/KdsTicketCard.tsx");
  assert.match(kdsCard, /min-w-0 break-words/);
  assert.match(kdsCard, /min-h-\[40px\]/);

  const cashierCheck = readRepoFile(
    "frontend/src/components/cashier/CashierCheckPanel.tsx",
  );
  assert.match(cashierCheck, /p-4 shadow-sm sm:p-5/);
  assert.match(cashierCheck, /scrollbar-thin-x/);
  assert.match(cashierCheck, /min-h-\[44px\] w-full[\s\S]*?sm:w-auto/);

  const cashierHistory = readRepoFile(
    "frontend/src/components/cashier/CashierHistoryTable.tsx",
  );
  assert.match(cashierHistory, /scrollbar-thin-x/);
  assert.match(cashierHistory, /min-h-\[34px\] whitespace-nowrap/);
});

test("compiled CSS bundle ships Day 21 dvh, safe-area, touch-action, and overflow-x-clip rules", (t) => {
  const assetsDir = resolve(repoRoot, "frontend/dist/assets");
  if (!existsSync(assetsDir)) {
    t.skip("frontend/dist/assets not built yet");
    return;
  }
  const cssFile = readdirSync(assetsDir).find((name) => name.endsWith(".css"));
  if (!cssFile) {
    t.skip("No compiled CSS file found in frontend/dist/assets");
    return;
  }
  const css = readFileSync(resolve(assetsDir, cssFile), "utf8");
  for (const snippet of [
    "100dvh",
    "85dvh",
    "safe-area-inset-bottom",
    "touch-action:manipulation",
    "overflow-x:clip",
  ]) {
    assert.ok(css.includes(snippet), `Compiled CSS missing ${snippet}`);
  }
});
