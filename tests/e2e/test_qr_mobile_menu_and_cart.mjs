import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import {
  PREVIEW_QR_MENU,
  QR_CATEGORY_ALL,
  QR_MAX_CART_LINES,
  QR_MAX_NOTE_LENGTH,
  QR_ORDER_CONFIRMED_MESSAGE,
  QR_SOLD_OUT_MESSAGE,
  addItemToQrCart,
  buildQrOrderPayload,
  computeQrCartSummary,
  extractQrMenuCategories,
  filterQrMenuItems,
  formatCentsToDecimal,
  formatQrPrice,
  parsePriceToCents,
  removeQrCartItem,
  updateQrCartItemNotes,
  updateQrCartItemQuantity,
} from "../../frontend/src/lib/qrCart.ts";

const __dirname = dirname(fileURLToPath(import.meta.url));
const repoRoot = resolve(__dirname, "../..");

test("parsePriceToCents, formatCentsToDecimal, and formatQrPrice avoid IEEE-754 float drift", () => {
  assert.equal(parsePriceToCents("180.00"), 18_000);
  assert.equal(parsePriceToCents("30.5"), 3_050);
  assert.equal(parsePriceToCents("0.99"), 99);
  assert.equal(parsePriceToCents("42"), 4_200);
  assert.equal(parsePriceToCents("-5.00"), 0);
  assert.equal(parsePriceToCents("abc"), 0);

  // Classic 0.1 + 0.2 binary float trap stays exact in integer cents.
  const sumCents = parsePriceToCents("0.10") + parsePriceToCents("0.20");
  assert.equal(sumCents, 30);
  assert.equal(formatCentsToDecimal(sumCents), "0.30");
  assert.equal(formatQrPrice("180.5", "TRY"), "180.50 TRY");
  assert.equal(formatQrPrice("19.99"), "19.99 TRY");
});

test("extractQrMenuCategories and filterQrMenuItems support All, category, search, and hideSoldOut", () => {
  const categories = extractQrMenuCategories(PREVIEW_QR_MENU.items);
  assert.equal(categories[0], QR_CATEGORY_ALL);
  assert.ok(categories.includes("Main Course"));
  assert.ok(categories.includes("Soup"));
  assert.ok(categories.includes("Drinks"));

  const soups = filterQrMenuItems(PREVIEW_QR_MENU.items, {
    category: "Soup",
  });
  assert.equal(soups.length, 2);
  assert.ok(soups.every((i) => i.category === "Soup"));

  const mainCoursesAll = filterQrMenuItems(PREVIEW_QR_MENU.items, {
    category: "Main Course",
  });
  const mainCoursesInStock = filterQrMenuItems(PREVIEW_QR_MENU.items, {
    category: "Main Course",
    hideSoldOut: true,
  });
  assert.equal(mainCoursesAll.length, mainCoursesInStock.length + 1);

  const ayranMatches = filterQrMenuItems(PREVIEW_QR_MENU.items, {
    search: "YOGURT",
  });
  assert.deepEqual(
    ayranMatches.map((i) => i.name),
    ["Ayran"],
  );
});

test("addItemToQrCart blocks sold-out items, merges duplicates, and enforces QR_MAX_CART_LINES", () => {
  const adana = PREVIEW_QR_MENU.items.find((i) => i.name === "Adana Kebap");
  const soldOut = PREVIEW_QR_MENU.items.find((i) => i.is_sold_out);
  assert.ok(adana);
  assert.ok(soldOut);

  const blocked = addItemToQrCart([], soldOut);
  assert.equal(blocked.error, QR_SOLD_OUT_MESSAGE);
  assert.deepEqual(blocked.items, []);

  const first = addItemToQrCart([], adana, 2);
  assert.equal(first.error, null);
  assert.equal(first.items.length, 1);
  assert.equal(first.items[0].quantity, 2);

  const second = addItemToQrCart(first.items, adana, 1);
  assert.equal(second.error, null);
  assert.equal(second.items.length, 1);
  assert.equal(second.items[0].quantity, 3);

  const fullCart = Array.from({ length: QR_MAX_CART_LINES }, (_, idx) => ({
    menu_item_id: `item-${idx}`,
    name: `Item ${idx}`,
    price: "10.00",
    quantity: 1,
    notes: "",
  }));
  const overCap = addItemToQrCart(fullCart, adana);
  assert.equal(overCap.items.length, QR_MAX_CART_LINES);
  assert.match(overCap.error ?? "", /50/);
});

test("updateQrCartItemQuantity, updateQrCartItemNotes, and removeQrCartItem update immutably", () => {
  const adana = PREVIEW_QR_MENU.items[0];
  const ayran = PREVIEW_QR_MENU.items.find((i) => i.name === "Ayran");
  assert.ok(ayran);

  let cart = addItemToQrCart([], adana, 2).items;
  cart = addItemToQrCart(cart, ayran, 1).items;
  const before = cart;

  const updatedQty = updateQrCartItemQuantity(cart, adana.id, 4);
  assert.notEqual(updatedQty, before);
  assert.equal(before[0].quantity, 2);
  assert.equal(updatedQty[0].quantity, 4);

  const longNote = "x".repeat(QR_MAX_NOTE_LENGTH + 40);
  const updatedNotes = updateQrCartItemNotes(updatedQty, adana.id, longNote);
  assert.equal(updatedNotes[0].notes.length, QR_MAX_NOTE_LENGTH);

  const zeroRemoved = updateQrCartItemQuantity(updatedNotes, ayran.id, 0);
  assert.equal(zeroRemoved.length, 1);

  const explicitRemoved = removeQrCartItem(zeroRemoved, adana.id);
  assert.deepEqual(explicitRemoved, []);
});

test("computeQrCartSummary and buildQrOrderPayload emit contract-valid totals and request body", () => {
  const adana = PREVIEW_QR_MENU.items.find((i) => i.name === "Adana Kebap");
  const ayran = PREVIEW_QR_MENU.items.find((i) => i.name === "Ayran");
  assert.ok(adana && ayran);

  let cart = addItemToQrCart([], adana, 2).items; // 2 * 180.00 = 360.00
  cart = addItemToQrCart(cart, ayran, 3).items; // 3 * 30.00 = 90.00
  cart = updateQrCartItemNotes(cart, adana.id, "  No onions  ");
  cart = updateQrCartItemNotes(cart, ayran.id, "   ");

  const summary = computeQrCartSummary(cart, PREVIEW_QR_MENU.currency);
  assert.equal(summary.itemCount, 5);
  assert.equal(summary.lineCount, 2);
  assert.equal(summary.subtotalCents, 45_000);
  assert.equal(summary.subtotal, "450.00");
  assert.equal(summary.currency, "TRY");

  const payload = buildQrOrderPayload(cart);
  assert.deepEqual(payload, {
    items: [
      { menu_item_id: adana.id, quantity: 2, notes: "No onions" },
      { menu_item_id: ayran.id, quantity: 3 },
    ],
  });
});

test("PREVIEW_QR_MENU includes multiple categories and at least one sold-out item", () => {
  assert.ok(PREVIEW_QR_MENU.items.length >= 8);
  const categories = new Set(PREVIEW_QR_MENU.items.map((i) => i.category));
  assert.ok(categories.size >= 4);
  assert.ok(PREVIEW_QR_MENU.items.some((i) => i.is_sold_out === true));
  assert.ok(PREVIEW_QR_MENU.items.some((i) => i.is_sold_out === false));
});

test("QR components, barrel, and RouteViews wire drawer dialog, sold-out guard, and confirmation copy", () => {
  const drawerSource = readFileSync(
    resolve(repoRoot, "frontend/src/components/qr/QrCartDrawer.tsx"),
    "utf8",
  );
  assert.match(drawerSource, /export\s+function\s+QrCartDrawer\b/);
  assert.match(drawerSource, /role="dialog"/);
  assert.match(drawerSource, /Confirm Order/);

  const layoutSource = readFileSync(
    resolve(repoRoot, "frontend/src/components/qr/QrMobileMenuLayout.tsx"),
    "utf8",
  );
  assert.match(layoutSource, /export\s+function\s+QrMobileMenuLayout\b/);
  assert.match(layoutSource, /\bQrCartDrawer\b/);
  assert.match(layoutSource, /\bQR_SOLD_OUT_MESSAGE\b/);
  assert.match(layoutSource, /data-sold-out/);

  const barrelSource = readFileSync(
    resolve(repoRoot, "frontend/src/components/qr/index.ts"),
    "utf8",
  );
  assert.match(barrelSource, /\bQrMobileMenuLayout\b/);
  assert.match(barrelSource, /\bQrCartDrawer\b/);

  const routeViewsSource = readFileSync(
    resolve(repoRoot, "frontend/src/pages/RouteViews.tsx"),
    "utf8",
  );
  assert.match(routeViewsSource, /\bQrMobileMenuLayout\b/);
  assert.match(routeViewsSource, /\bQR_ORDER_CONFIRMED_MESSAGE\b/);
  assert.equal(QR_SOLD_OUT_MESSAGE, "This item is currently sold out");
  assert.equal(
    QR_ORDER_CONFIRMED_MESSAGE,
    "Your order has been sent to the kitchen",
  );
});
