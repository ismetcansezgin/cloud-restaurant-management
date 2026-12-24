import type {
  CreateWaiterOrderRequest,
  MenuItemDto,
  OrderItemInput,
  StockUpdatedEvent,
} from "../types/api";

export const WAITER_SOLD_OUT_MESSAGE = "This item is currently sold out";
export const WAITER_ORDER_CONFIRMED_MESSAGE = "Order sent to kitchen";
export const WAITER_CATEGORY_ALL = "All";
export const WAITER_MAX_NOTE_LENGTH = 250;
export const WAITER_MAX_CART_LINES = 50;

export interface WaiterCartLine {
  menu_item_id: string;
  name: string;
  price: string;
  quantity: number;
  notes: string;
}

export interface WaiterCartSession {
  tableId: string;
  currency: string;
  idempotencyKey: string;
  items: WaiterCartLine[];
}

export interface WaiterCartMutationResult {
  session: WaiterCartSession;
  error: string | null;
}

export interface WaiterCartSummary {
  itemCount: number;
  lineCount: number;
  subtotalCents: number;
  subtotal: string;
  currency: string;
}

export const PREVIEW_WAITER_MENU: readonly MenuItemDto[] = [
  {
    id: "00000000-0000-4000-8000-000000000201",
    name: "Adana Kebap",
    category: "Main Course",
    description: "Charcoal-grilled spiced minced lamb kebab with lavash.",
    price: "180.00",
    currency: "TRY",
    stock_qty: 18,
    is_available: true,
    is_sold_out: false,
    updated_at: "2026-12-18T10:00:00Z",
  },
  {
    id: "00000000-0000-4000-8000-000000000202",
    name: "Iskender Kebap",
    category: "Main Course",
    description: "Sliced doner over pita bread with tomato sauce and butter.",
    price: "225.00",
    currency: "TRY",
    stock_qty: 12,
    is_available: true,
    is_sold_out: false,
    updated_at: "2026-12-18T10:00:00Z",
  },
  {
    id: "00000000-0000-4000-8000-000000000203",
    name: "Kuzu Tandir",
    category: "Main Course",
    description: "Slow-roasted lamb shoulder with seasoned rice pilaf.",
    price: "290.00",
    currency: "TRY",
    stock_qty: 0,
    is_available: true,
    is_sold_out: true,
    updated_at: "2026-12-18T10:00:00Z",
  },
  {
    id: "00000000-0000-4000-8000-000000000204",
    name: "Mercimek Corbasi",
    category: "Soup",
    description: "Traditional red lentil soup with lemon and chili butter.",
    price: "85.00",
    currency: "TRY",
    stock_qty: 25,
    is_available: true,
    is_sold_out: false,
    updated_at: "2026-12-18T10:00:00Z",
  },
  {
    id: "00000000-0000-4000-8000-000000000206",
    name: "Coban Salata",
    category: "Sides",
    description: "Fresh diced tomato, cucumber, pepper, onion, and sumac.",
    price: "75.00",
    currency: "TRY",
    stock_qty: 20,
    is_available: true,
    is_sold_out: false,
    updated_at: "2026-12-18T10:00:00Z",
  },
  {
    id: "00000000-0000-4000-8000-000000000208",
    name: "Ayran",
    category: "Drinks",
    description: "Chilled house-churned yogurt drink.",
    price: "30.00",
    currency: "TRY",
    stock_qty: 40,
    is_available: true,
    is_sold_out: false,
    updated_at: "2026-12-18T10:00:00Z",
  },
  {
    id: "00000000-0000-4000-8000-000000000210",
    name: "Fistikli Baklava",
    category: "Dessert",
    description: "Crispy phyllo pastry layered with Antep pistachios.",
    price: "145.00",
    currency: "TRY",
    stock_qty: 8,
    is_available: true,
    is_sold_out: false,
    updated_at: "2026-12-18T10:00:00Z",
  },
] as const;

let fallbackKeySeq = 0;

/**
 * Generate a UUIDv4 `Idempotency-Key` without external runtime imports.
 */
export function createOrderIdempotencyKey(): string {
  const cryptoObj = globalThis.crypto;
  if (cryptoObj && typeof cryptoObj.randomUUID === "function") {
    return cryptoObj.randomUUID();
  }
  if (cryptoObj && typeof cryptoObj.getRandomValues === "function") {
    const bytes = new Uint8Array(16);
    cryptoObj.getRandomValues(bytes);
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0"));
    return `${hex.slice(0, 4).join("")}-${hex.slice(4, 6).join("")}-${hex.slice(6, 8).join("")}-${hex.slice(8, 10).join("")}-${hex.slice(10, 16).join("")}`;
  }
  fallbackKeySeq += 1;
  const suffix = String(fallbackKeySeq).padStart(12, "0");
  return `00000000-0000-4000-8000-${suffix}`;
}

/**
 * Create an empty per-table Waiter order cart session with an initial persistent `Idempotency-Key`.
 */
export function createWaiterCartSession(
  tableId: string,
  currency: string = "TRY",
  keyFactory: () => string = createOrderIdempotencyKey,
): WaiterCartSession {
  return {
    tableId,
    currency: currency.trim() || "TRY",
    idempotencyKey: keyFactory(),
    items: [],
  };
}

/**
 * Return true when a menu item cannot be ordered due to availability flag, zero stock, or `is_sold_out`.
 */
export function isWaiterMenuItemSoldOut(
  item: Pick<MenuItemDto, "is_sold_out" | "is_available" | "stock_qty">,
): boolean {
  return item.is_sold_out || !item.is_available || item.stock_qty <= 0;
}

/**
 * Extract sorted unique categories prefixed by `All`.
 */
export function extractWaiterMenuCategories(
  items: readonly Pick<MenuItemDto, "category">[],
): string[] {
  const unique = new Set<string>();
  for (const item of items) {
    const normalized = item.category.trim();
    if (normalized) {
      unique.add(normalized);
    }
  }
  return [
    WAITER_CATEGORY_ALL,
    ...Array.from(unique).sort((a, b) => a.localeCompare(b)),
  ];
}

/**
 * Filter Waiter menu items by selected category and case-insensitive name/description search.
 */
export function filterWaiterMenuItems(
  items: readonly MenuItemDto[],
  options: { category?: string; search?: string } = {},
): MenuItemDto[] {
  const category = options.category?.trim() ?? WAITER_CATEGORY_ALL;
  const query = options.search?.trim().toLowerCase() ?? "";

  return items.filter((item) => {
    if (
      category &&
      category !== WAITER_CATEGORY_ALL &&
      item.category.trim() !== category
    ) {
      return false;
    }
    if (!query) {
      return true;
    }

    const haystack = `${item.name} ${item.category} ${item.description ?? ""}`
      .toLowerCase();
    return haystack.includes(query);
  });
}

function parsePriceToCents(price: string): number {
  const normalized = price.trim();
  if (!normalized) return 0;
  const negative = normalized.startsWith("-");
  const unsigned = negative ? normalized.slice(1) : normalized;
  const [wholePart = "0", fracPart = ""] = unsigned.split(".");
  const whole = Number.parseInt(wholePart.replace(/\D/g, "") || "0", 10);
  const cents = Number.parseInt(
    fracPart.replace(/\D/g, "").padEnd(2, "0").slice(0, 2),
    10,
  );
  const total = whole * 100 + cents;
  return negative ? -total : total;
}

function formatCentsToMoney(cents: number): string {
  const negative = cents < 0;
  const abs = Math.abs(cents);
  const whole = Math.floor(abs / 100);
  const remainder = String(abs % 100).padStart(2, "0");
  return `${negative ? "-" : ""}${whole}.${remainder}`;
}

/**
 * Add 1 unit of a menu item to the table cart, rotating `Idempotency-Key` only on actual mutation.
 */
export function addItemToWaiterCart(
  session: WaiterCartSession,
  item: MenuItemDto,
  keyFactory: () => string = createOrderIdempotencyKey,
): WaiterCartMutationResult {
  if (isWaiterMenuItemSoldOut(item)) {
    return {
      session,
      error: WAITER_SOLD_OUT_MESSAGE,
    };
  }

  const index = session.items.findIndex(
    (line) => line.menu_item_id === item.id,
  );
  if (index >= 0) {
    const existing = session.items[index];
    if (existing.quantity + 1 > item.stock_qty) {
      return {
        session,
        error: `Only ${item.stock_qty} remaining in stock for ${item.name}.`,
      };
    }
    const nextItems = [...session.items];
    nextItems[index] = {
      ...existing,
      quantity: existing.quantity + 1,
    };
    return {
      session: {
        ...session,
        currency: item.currency || session.currency,
        idempotencyKey: keyFactory(),
        items: nextItems,
      },
      error: null,
    };
  }

  if (session.items.length >= WAITER_MAX_CART_LINES) {
    return {
      session,
      error: `Maximum ${WAITER_MAX_CART_LINES} items per order reached.`,
    };
  }

  return {
    session: {
      ...session,
      currency: item.currency || session.currency,
      idempotencyKey: keyFactory(),
      items: [
        ...session.items,
        {
          menu_item_id: item.id,
          name: item.name,
          price: item.price,
          quantity: 1,
          notes: "",
        },
      ],
    },
    error: null,
  };
}

/**
 * Update quantity for a Waiter cart line, removing it at `<= 0` or guarding against stock cap.
 */
export function updateWaiterCartQuantity(
  session: WaiterCartSession,
  menuItemId: string,
  nextQuantity: number,
  maxStock?: number,
  keyFactory: () => string = createOrderIdempotencyKey,
): WaiterCartMutationResult {
  const index = session.items.findIndex(
    (line) => line.menu_item_id === menuItemId,
  );
  if (index === -1) {
    return { session, error: null };
  }

  if (nextQuantity <= 0) {
    return {
      session: removeWaiterCartLine(session, menuItemId, keyFactory),
      error: null,
    };
  }

  if (maxStock !== undefined && maxStock >= 0 && nextQuantity > maxStock) {
    if (maxStock === 0) {
      return { session, error: WAITER_SOLD_OUT_MESSAGE };
    }
    return {
      session,
      error: `Only ${maxStock} remaining in stock for ${session.items[index].name}.`,
    };
  }

  const nextItems = [...session.items];
  nextItems[index] = {
    ...nextItems[index],
    quantity: Math.floor(nextQuantity),
  };

  return {
    session: {
      ...session,
      idempotencyKey: keyFactory(),
      items: nextItems,
    },
    error: null,
  };
}

/**
 * Update line item kitchen notes (clamped to 250 chars) and rotate `Idempotency-Key` if text changed.
 */
export function updateWaiterCartNotes(
  session: WaiterCartSession,
  menuItemId: string,
  notes: string,
  keyFactory: () => string = createOrderIdempotencyKey,
): WaiterCartSession {
  const index = session.items.findIndex(
    (line) => line.menu_item_id === menuItemId,
  );
  if (index === -1) return session;

  const clamped = notes.slice(0, WAITER_MAX_NOTE_LENGTH);
  if (session.items[index].notes === clamped) {
    return session;
  }

  const nextItems = [...session.items];
  nextItems[index] = {
    ...nextItems[index],
    notes: clamped,
  };

  return {
    ...session,
    idempotencyKey: keyFactory(),
    items: nextItems,
  };
}

/**
 * Remove a line item from the table cart session and rotate `Idempotency-Key`.
 */
export function removeWaiterCartLine(
  session: WaiterCartSession,
  menuItemId: string,
  keyFactory: () => string = createOrderIdempotencyKey,
): WaiterCartSession {
  const nextItems = session.items.filter(
    (line) => line.menu_item_id !== menuItemId,
  );
  if (nextItems.length === session.items.length) {
    return session;
  }
  return {
    ...session,
    idempotencyKey: keyFactory(),
    items: nextItems,
  };
}

/**
 * Clear all items in a Waiter table cart session and assign a fresh `Idempotency-Key`.
 */
export function clearWaiterCartSession(
  session: WaiterCartSession,
  keyFactory: () => string = createOrderIdempotencyKey,
): WaiterCartSession {
  return createWaiterCartSession(session.tableId, session.currency, keyFactory);
}

/**
 * Summarize total unit count, line count, and exact integer-cent subtotal.
 */
export function summarizeWaiterCart(
  session: WaiterCartSession,
): WaiterCartSummary {
  let itemCount = 0;
  let subtotalCents = 0;

  for (const line of session.items) {
    itemCount += line.quantity;
    subtotalCents += parsePriceToCents(line.price) * line.quantity;
  }

  return {
    itemCount,
    lineCount: session.items.length,
    subtotalCents,
    subtotal: formatCentsToMoney(subtotalCents),
    currency: session.currency,
  };
}

/**
 * Serialize a `WaiterCartSession` into the `POST /api/v1/orders` request body.
 */
export function buildWaiterOrderPayload(
  session: WaiterCartSession,
): CreateWaiterOrderRequest {
  const items: OrderItemInput[] = session.items.map((line) => {
    const trimmedNotes = line.notes.trim();
    return {
      menu_item_id: line.menu_item_id,
      quantity: line.quantity,
      ...(trimmedNotes ? { notes: trimmedNotes } : {}),
    };
  });

  return {
    table_id: session.tableId,
    items,
  };
}

/**
 * Apply an inbound `stock_updated` WebSocket event to Waiter menu state immutably.
 */
export function applyStockUpdatedToMenu(
  items: readonly MenuItemDto[],
  event: StockUpdatedEvent,
): MenuItemDto[] {
  const index = items.findIndex((item) => item.id === event.menu_item_id);
  if (index === -1) {
    return items as MenuItemDto[];
  }

  const next = [...items];
  const current = next[index];
  const nextIsSoldOut = event.is_sold_out || event.stock_qty <= 0;
  const nextIsAvailable =
    event.stock_qty > 0 ? !event.is_sold_out : current.is_available;
  next[index] = {
    ...current,
    stock_qty: event.stock_qty,
    is_available: nextIsAvailable,
    is_sold_out: nextIsSoldOut,
    updated_at: event.timestamp,
  };
  return next;
}

/**
 * Force an item to sold-out locally when `POST /api/v1/orders` returns HTTP 400 sold-out detail.
 */
export function markMenuItemSoldOutById(
  items: readonly MenuItemDto[],
  menuItemId: string,
  timestamp: string = new Date().toISOString(),
): MenuItemDto[] {
  const index = items.findIndex((item) => item.id === menuItemId);
  if (index === -1) {
    return items as MenuItemDto[];
  }

  const next = [...items];
  next[index] = {
    ...next[index],
    stock_qty: 0,
    is_sold_out: true,
    updated_at: timestamp,
  };
  return next;
}

/**
 * Identify cart lines that are sold out or exceed remaining live stock.
 */
export function findCartSoldOutConflicts(
  session: WaiterCartSession,
  menuItems: readonly MenuItemDto[],
): MenuItemDto[] {
  const menuMap = new Map<string, MenuItemDto>();
  for (const item of menuItems) {
    menuMap.set(item.id, item);
  }

  const conflicts: MenuItemDto[] = [];
  for (const line of session.items) {
    const liveItem = menuMap.get(line.menu_item_id);
    if (!liveItem) continue;
    if (isWaiterMenuItemSoldOut(liveItem) || line.quantity > liveItem.stock_qty) {
      conflicts.push(liveItem);
    }
  }
  return conflicts;
}

/**
 * Format the FR-1 / US-1 live Ready banner text (`Table X order is Ready`).
 */
export function formatTableReadyBannerText(tableNumber: number): string {
  return `Table ${tableNumber} order is Ready`;
}
