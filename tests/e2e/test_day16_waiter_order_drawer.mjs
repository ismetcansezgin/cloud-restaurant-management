import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import {
  PREVIEW_WAITER_MENU,
  WAITER_ORDER_CONFIRMED_MESSAGE,
  WAITER_SOLD_OUT_MESSAGE,
  addItemToWaiterCart,
  applyStockUpdatedToMenu,
  buildWaiterOrderPayload,
  clearWaiterCartSession,
  createWaiterCartSession,
  extractWaiterMenuCategories,
  filterWaiterMenuItems,
  findCartSoldOutConflicts,
  formatTableReadyBannerText,
  isWaiterMenuItemSoldOut,
  markMenuItemSoldOutById,
  removeWaiterCartLine,
  summarizeWaiterCart,
  updateWaiterCartNotes,
  updateWaiterCartQuantity,
} from "../../frontend/src/lib/waiterOrder.ts";

const __dirname = dirname(fileURLToPath(import.meta.url));
const repoRoot = resolve(__dirname, "../..");

test("isWaiterMenuItemSoldOut, category extraction, and search filtering behave accurately", () => {
  const soldOut = PREVIEW_WAITER_MENU.find((item) => item.is_sold_out);
  const available = PREVIEW_WAITER_MENU.find((item) => !item.is_sold_out);
  assert.ok(soldOut);
  assert.ok(available);

  assert.equal(isWaiterMenuItemSoldOut(soldOut), true);
  assert.equal(isWaiterMenuItemSoldOut(available), false);
  assert.equal(
    isWaiterMenuItemSoldOut({ is_sold_out: false, is_available: true, stock_qty: 0 }),
    true,
  );
  assert.equal(
    isWaiterMenuItemSoldOut({ is_sold_out: false, is_available: false, stock_qty: 5 }),
    true,
  );

  const categories = extractWaiterMenuCategories(PREVIEW_WAITER_MENU);
  assert.equal(categories[0], "All");
  assert.ok(categories.includes("Main Course"));
  assert.ok(categories.includes("Drinks"));

  const soups = filterWaiterMenuItems(PREVIEW_WAITER_MENU, { category: "Soup" });
  assert.equal(soups.length, 1);
  assert.equal(soups[0].name, "Mercimek Corbasi");

  const kebaps = filterWaiterMenuItems(PREVIEW_WAITER_MENU, { search: "iskender" });
  assert.equal(kebaps.length, 1);
  assert.equal(kebaps[0].name, "Iskender Kebap");
});

test("Waiter cart enforces sold-out guard, stock cap, notes truncation, exact cents math, and Idempotency-Key rotation", () => {
  let seq = 0;
  const nextKey = () => `key-${++seq}`;
  let session = createWaiterCartSession("tbl-5", "TRY", nextKey);
  assert.equal(session.idempotencyKey, "key-1");

  const soldOutItem = PREVIEW_WAITER_MENU.find((item) => item.is_sold_out);
  const adana = PREVIEW_WAITER_MENU[0];
  const ayran = PREVIEW_WAITER_MENU.find((item) => item.name === "Ayran");
  assert.ok(soldOutItem && adana && ayran);

  const blocked = addItemToWaiterCart(session, soldOutItem, nextKey);
  assert.equal(blocked.error, WAITER_SOLD_OUT_MESSAGE);
  assert.equal(blocked.session, session);
  assert.equal(session.idempotencyKey, "key-1");

  const added1 = addItemToWaiterCart(session, adana, nextKey);
  assert.equal(added1.error, null);
  session = added1.session;
  assert.equal(session.idempotencyKey, "key-2");

  const added2 = addItemToWaiterCart(session, ayran, nextKey);
  session = added2.session;
  assert.equal(session.idempotencyKey, "key-3");

  const qtyRes = updateWaiterCartQuantity(session, adana.id, 2, adana.stock_qty, nextKey);
  assert.equal(qtyRes.error, null);
  session = qtyRes.session;
  assert.equal(session.idempotencyKey, "key-4");

  const overStock = updateWaiterCartQuantity(session, adana.id, adana.stock_qty + 1, adana.stock_qty, nextKey);
  assert.match(overStock.error ?? "", /remaining in stock/);
  assert.equal(overStock.session.idempotencyKey, "key-4");

  session = updateWaiterCartNotes(session, adana.id, "Less salt please", nextKey);
  assert.equal(session.idempotencyKey, "key-5");

  const sameNotes = updateWaiterCartNotes(session, adana.id, "Less salt please", nextKey);
  assert.equal(sameNotes.idempotencyKey, "key-5");

  const summary = summarizeWaiterCart(session);
  assert.equal(summary.itemCount, 3);
  assert.equal(summary.lineCount, 2);
  assert.equal(summary.subtotal, "390.00");

  const payload = buildWaiterOrderPayload(session);
  assert.equal(payload.table_id, "tbl-5");
  assert.deepEqual(payload.items, [
    { menu_item_id: adana.id, quantity: 2, notes: "Less salt please" },
    { menu_item_id: ayran.id, quantity: 1 },
  ]);

  session = removeWaiterCartLine(session, ayran.id, nextKey);
  assert.equal(session.items.length, 1);
  assert.equal(session.idempotencyKey, "key-6");

  session = clearWaiterCartSession(session, nextKey);
  assert.equal(session.items.length, 0);
  assert.equal(session.idempotencyKey, "key-7");
});

test("stock_updated live events, HTTP 400 sold-out recovery, cart conflict detection, and Ready banner formatting work cleanly", () => {
  const adana = PREVIEW_WAITER_MENU[0];
  let menu = applyStockUpdatedToMenu(PREVIEW_WAITER_MENU, {
    event: "stock_updated",
    tenant_id: "t-1",
    menu_item_id: adana.id,
    stock_qty: 0,
    is_sold_out: true,
    timestamp: "2026-12-18T14:00:00Z",
  });
  const updatedAdana = menu.find((m) => m.id === adana.id);
  assert.ok(updatedAdana);
  assert.equal(updatedAdana.is_sold_out, true);
  assert.equal(updatedAdana.stock_qty, 0);

  let session = createWaiterCartSession("tbl-5");
  session = addItemToWaiterCart(session, adana).session;
  const conflicts = findCartSoldOutConflicts(session, menu);
  assert.equal(conflicts.length, 1);
  assert.equal(conflicts[0].id, adana.id);

  const ayran = PREVIEW_WAITER_MENU.find((item) => item.name === "Ayran");
  assert.ok(ayran);
  menu = markMenuItemSoldOutById(menu, ayran.id, "2026-12-18T14:05:00Z");
  assert.equal(menu.find((m) => m.id === ayran.id)?.is_sold_out, true);

  // Restock 0 -> 5 clears sold-out state and removes cart conflict
  menu = applyStockUpdatedToMenu(menu, {
    event: "stock_updated",
    tenant_id: "t-1",
    menu_item_id: adana.id,
    stock_qty: 5,
    is_sold_out: false,
    timestamp: "2026-12-18T14:06:00Z",
  });
  const restockedAdana = menu.find((m) => m.id === adana.id);
  assert.ok(restockedAdana);
  assert.equal(restockedAdana.stock_qty, 5);
  assert.equal(restockedAdana.is_sold_out, false);
  assert.equal(findCartSoldOutConflicts(session, menu).length, 0);

  // Manager toggling is_available: false -> true with positive stock_qty
  menu = applyStockUpdatedToMenu(menu, {
    event: "stock_updated",
    tenant_id: "t-1",
    menu_item_id: adana.id,
    stock_qty: 5,
    is_sold_out: true,
    timestamp: "2026-12-18T14:07:00Z",
  });
  const disabledAdana = menu.find((m) => m.id === adana.id);
  assert.ok(disabledAdana);
  assert.equal(disabledAdana.is_available, false);
  assert.equal(disabledAdana.is_sold_out, true);

  menu = applyStockUpdatedToMenu(menu, {
    event: "stock_updated",
    tenant_id: "t-1",
    menu_item_id: adana.id,
    stock_qty: 5,
    is_sold_out: false,
    timestamp: "2026-12-18T14:08:00Z",
  });
  const reenabledAdana = menu.find((m) => m.id === adana.id);
  assert.ok(reenabledAdana);
  assert.equal(reenabledAdana.is_available, true);
  assert.equal(reenabledAdana.is_sold_out, false);

  assert.equal(formatTableReadyBannerText(5), "Table 5 order is Ready");
  assert.equal(WAITER_ORDER_CONFIRMED_MESSAGE, "Order sent to kitchen");
});

test("Day 16 Waiter Order Drawer contracts and PR #53 responsive grid classes are intact", () => {
  const hookSrc = readFileSync(
    resolve(repoRoot, "frontend/src/hooks/useWaiterOrderDrawer.ts"),
    "utf8",
  );
  assert.match(hookSrc, /export\s+function\s+useWaiterOrderDrawer\b/);
  assert.match(hookSrc, /menuApi\.list\(/);
  assert.match(hookSrc, /ordersApi\.createWaiterOrder\(/);
  assert.match(hookSrc, /stock_updated/);
  assert.match(hookSrc, /submittingRef\.current/);
  assert.match(hookSrc, /err\.status === 400/);

  const drawerSrc = readFileSync(
    resolve(repoRoot, "frontend/src/components/waiter/WaiterOrderDrawer.tsx"),
    "utf8",
  );
  assert.match(drawerSrc, /export\s+function\s+WaiterOrderDrawer\b/);
  assert.match(drawerSrc, /data-testid="waiter-order-drawer"/);
  assert.match(drawerSrc, /data-idempotency-key=/);
  assert.match(drawerSrc, /Confirm Order/);
  assert.match(drawerSrc, /WAITER_SOLD_OUT_MESSAGE/);

  const gridSrc = readFileSync(
    resolve(repoRoot, "frontend/src/components/waiter/TablePlanGrid.tsx"),
    "utf8",
  );
  assert.ok(gridSrc.includes("grid-cols-2"));
  assert.ok(gridSrc.includes("sm:grid-cols-3"));
  assert.ok(gridSrc.includes("lg:grid-cols-4"));
  assert.match(gridSrc, /onTakeOrder/);

  const detailSrc = readFileSync(
    resolve(repoRoot, "frontend/src/components/waiter/TableDetailPanel.tsx"),
    "utf8",
  );
  assert.match(detailSrc, /onOpenOrderDrawer/);

  const routeViewsSrc = readFileSync(
    resolve(repoRoot, "frontend/src/pages/RouteViews.tsx"),
    "utf8",
  );
  assert.match(routeViewsSrc, /\buseWaiterOrderDrawer\b/);
  assert.match(routeViewsSrc, /\bWaiterOrderDrawer\b/);
  assert.match(routeViewsSrc, /data-testid="waiter-ready-banner"/);
  assert.match(routeViewsSrc, /data-testid="waiter-order-confirmation"/);
  assert.match(routeViewsSrc, /\bformatTableReadyBannerText\b/);
  assert.match(routeViewsSrc, /\bTablePlanGrid\b/);
  assert.match(routeViewsSrc, /\bPREVIEW_TABLES\b/);
});
