import type {
  CreateQrOrderRequest,
  OrderItemInput,
  OrderItemOut,
  OrderResponse,
  OrderStatus,
  QrMenuItemDto,
  QrMenuResponse,
  QrOrderStatusResponse,
} from "../types/api";

export const QR_SOLD_OUT_MESSAGE = "This item is currently sold out";
export const QR_ORDER_CONFIRMED_MESSAGE =
  "Your order has been sent to the kitchen";
export const QR_INVALID_TOKEN_MESSAGE =
  "This table QR code is invalid or has expired. Please ask your waiter for assistance.";
export const QR_RATE_LIMIT_MESSAGE =
  "Too many QR requests. Please wait a moment and try again.";
export const QR_NETWORK_ERROR_MESSAGE =
  "We couldn't reach the restaurant right now. Please check your connection and try again.";
export const QR_DEMO_TOKEN = "demo-token";
export const QR_STATUS_POLL_INTERVAL_MS = 4_000;
export const QR_MAX_NOTE_LENGTH = 250;
export const QR_MAX_CART_LINES = 50;
export const QR_CATEGORY_ALL = "All";

export type QrErrorKind =
  | "invalid_token"
  | "rate_limited"
  | "sold_out"
  | "network"
  | "unknown";

export interface QrFriendlyError {
  kind: QrErrorKind;
  title: string;
  message: string;
  canRetry: boolean;
  soldOutItemId?: string | null;
}

export interface QrTrackedOrder {
  order_id: string;
  status: OrderStatus;
  items: OrderItemOut[];
  subtotal: string;
  currency: string;
  created_at: string;
  updated_at: string;
}

export interface QrOrderStatusMeta {
  label: string;
  description: string;
  badgeVariant: "neutral" | "info" | "warning" | "success" | "danger";
  stepIndex: number;
  isTerminal: boolean;
}

export interface QrCartItem {
  menu_item_id: string;
  name: string;
  price: string;
  quantity: number;
  notes: string;
}

export interface QrCartSummary {
  itemCount: number;
  lineCount: number;
  subtotalCents: number;
  subtotal: string;
  currency: string;
}

export interface QrCartMutationResult {
  items: QrCartItem[];
  error: string | null;
}

export const PREVIEW_QR_MENU: QrMenuResponse = {
  tenant_name: "Bistro Istanbul",
  table_id: "00000000-0000-4000-8000-000000000105",
  table_number: 5,
  table_name: "Table 5",
  currency: "TRY",
  items: [
    {
      id: "00000000-0000-4000-8000-000000000201",
      name: "Adana Kebap",
      category: "Main Course",
      description: "Charcoal-grilled spiced minced lamb kebab with lavash.",
      price: "180.00",
      is_sold_out: false,
    },
    {
      id: "00000000-0000-4000-8000-000000000202",
      name: "Iskender Kebap",
      category: "Main Course",
      description: "Sliced doner over pita bread with tomato sauce and butter.",
      price: "225.00",
      is_sold_out: false,
    },
    {
      id: "00000000-0000-4000-8000-000000000203",
      name: "Kuzu Tandir",
      category: "Main Course",
      description: "Slow-roasted lamb shoulder with seasoned rice pilaf.",
      price: "290.00",
      is_sold_out: true,
    },
    {
      id: "00000000-0000-4000-8000-000000000204",
      name: "Mercimek Corbasi",
      category: "Soup",
      description: "Traditional red lentil soup with lemon and chili butter.",
      price: "85.00",
      is_sold_out: false,
    },
    {
      id: "00000000-0000-4000-8000-000000000205",
      name: "Ezogelin Corbasi",
      category: "Soup",
      description: "Hearty lentil and bulgur soup finished with dried mint.",
      price: "90.00",
      is_sold_out: false,
    },
    {
      id: "00000000-0000-4000-8000-000000000206",
      name: "Coban Salata",
      category: "Sides",
      description: "Fresh diced tomato, cucumber, pepper, onion, and sumac.",
      price: "75.00",
      is_sold_out: false,
    },
    {
      id: "00000000-0000-4000-8000-000000000207",
      name: "Patates Kizartmasi",
      category: "Sides",
      description: "Crispy hand-cut fries tossed with oregano.",
      price: "65.00",
      is_sold_out: false,
    },
    {
      id: "00000000-0000-4000-8000-000000000208",
      name: "Ayran",
      category: "Drinks",
      description: "Chilled house-churned yogurt drink.",
      price: "30.00",
      is_sold_out: false,
    },
    {
      id: "00000000-0000-4000-8000-000000000209",
      name: "Turkish Tea",
      category: "Drinks",
      description: "Freshly brewed Black Sea tea served in tulip glass.",
      price: "25.00",
      is_sold_out: false,
    },
    {
      id: "00000000-0000-4000-8000-000000000210",
      name: "Fistikli Baklava",
      category: "Dessert",
      description: "Crispy phyllo pastry layered with Antep pistachios.",
      price: "145.00",
      is_sold_out: false,
    },
  ],
};

/**
 * Parse a decimal currency string (e.g. `"180.00"`) into integer minor units without float drift.
 */
export function parsePriceToCents(price: string): number {
  const trimmed = price.trim();
  const match = /^(\d+)(?:\.(\d+))?$/.exec(trimmed);
  if (!match) {
    return 0;
  }
  const whole = Number.parseInt(match[1], 10);
  const fracRaw = match[2] ?? "";
  const frac = Number.parseInt(fracRaw.padEnd(2, "0").slice(0, 2), 10);
  const total = whole * 100 + frac;
  return Number.isSafeInteger(total) ? total : 0;
}

/**
 * Format non-negative integer cents into a fixed 2-decimal currency string.
 */
export function formatCentsToDecimal(cents: number): string {
  const safeCents = Number.isFinite(cents)
    ? Math.max(0, Math.round(cents))
    : 0;
  const whole = Math.floor(safeCents / 100);
  const frac = String(safeCents % 100).padStart(2, "0");
  return `${whole}.${frac}`;
}

/**
 * Format a frozen decimal price string together with its ISO currency code.
 */
export function formatQrPrice(price: string, currency: string = "TRY"): string {
  const normalized = formatCentsToDecimal(parsePriceToCents(price));
  const trimmedCurrency = currency.trim() || "TRY";
  return `${normalized} ${trimmedCurrency}`;
}

/**
 * Extract unique menu categories prefixed by `"All"` in display order.
 */
export function extractQrMenuCategories(
  items: readonly QrMenuItemDto[],
): string[] {
  const seen = new Set<string>();
  const categories: string[] = [QR_CATEGORY_ALL];
  for (const item of items) {
    const trimmed = item.category.trim();
    if (trimmed && trimmed !== QR_CATEGORY_ALL && !seen.has(trimmed)) {
      seen.add(trimmed);
      categories.push(trimmed);
    }
  }
  return categories;
}

/**
 * Filter Customer QR menu items by category, search query, and sold-out toggle.
 */
export function filterQrMenuItems(
  items: readonly QrMenuItemDto[],
  options: {
    category?: string;
    search?: string;
    hideSoldOut?: boolean;
  } = {},
): QrMenuItemDto[] {
  const category = options.category ?? QR_CATEGORY_ALL;
  const query = options.search?.trim().toLowerCase() ?? "";
  const hideSoldOut = Boolean(options.hideSoldOut);

  return items.filter((item) => {
    if (hideSoldOut && item.is_sold_out) {
      return false;
    }
    if (category !== QR_CATEGORY_ALL && item.category !== category) {
      return false;
    }
    if (!query) {
      return true;
    }

    const haystack = [item.name, item.category, item.description ?? ""]
      .join(" ")
      .toLowerCase();
    return haystack.includes(query);
  });
}

/**
 * Add an item to the Customer QR cart immutably while blocking sold-out items (`FR-6`).
 */
export function addItemToQrCart(
  cart: readonly QrCartItem[],
  item: QrMenuItemDto,
  quantity: number = 1,
): QrCartMutationResult {
  if (item.is_sold_out) {
    return {
      items: [...cart],
      error: QR_SOLD_OUT_MESSAGE,
    };
  }

  const addQty = Number.isFinite(quantity)
    ? Math.max(1, Math.floor(quantity))
    : 1;

  const existingIndex = cart.findIndex(
    (line) => line.menu_item_id === item.id,
  );
  if (existingIndex !== -1) {
    const next = [...cart];
    const current = next[existingIndex];
    next[existingIndex] = {
      ...current,
      name: item.name,
      price: item.price,
      quantity: current.quantity + addQty,
    };
    return { items: next, error: null };
  }

  if (cart.length >= QR_MAX_CART_LINES) {
    return {
      items: [...cart],
      error: `Cart limit of ${QR_MAX_CART_LINES} distinct items reached.`,
    };
  }

  return {
    items: [
      ...cart,
      {
        menu_item_id: item.id,
        name: item.name,
        price: item.price,
        quantity: addQty,
        notes: "",
      },
    ],
    error: null,
  };
}

/**
 * Update cart item quantity immutably; removes the line when `nextQuantity <= 0`.
 */
export function updateQrCartItemQuantity(
  cart: readonly QrCartItem[],
  menuItemId: string,
  nextQuantity: number,
): QrCartItem[] {
  const safeQty = Number.isFinite(nextQuantity) ? Math.floor(nextQuantity) : 0;
  if (safeQty <= 0) {
    return removeQrCartItem(cart, menuItemId);
  }

  let changed = false;
  const next = cart.map((line) => {
    if (line.menu_item_id !== menuItemId) {
      return line;
    }
    changed = true;
    return { ...line, quantity: safeQty };
  });

  return changed ? next : [...cart];
}

/**
 * Update per-item kitchen note clamped to frozen API max length (`250` chars).
 */
export function updateQrCartItemNotes(
  cart: readonly QrCartItem[],
  menuItemId: string,
  notes: string,
): QrCartItem[] {
  const clamped = notes.slice(0, QR_MAX_NOTE_LENGTH);
  let changed = false;
  const next = cart.map((line) => {
    if (line.menu_item_id !== menuItemId) {
      return line;
    }
    changed = true;
    return { ...line, notes: clamped };
  });

  return changed ? next : [...cart];
}

/**
 * Remove an item line from the Customer QR cart immutably.
 */
export function removeQrCartItem(
  cart: readonly QrCartItem[],
  menuItemId: string,
): QrCartItem[] {
  return cart.filter((line) => line.menu_item_id !== menuItemId);
}

/**
 * Aggregate item quantities and exact minor-unit subtotal across all cart lines.
 */
export function computeQrCartSummary(
  cart: readonly QrCartItem[],
  currency: string = "TRY",
): QrCartSummary {
  let itemCount = 0;
  let subtotalCents = 0;

  for (const line of cart) {
    if (line.quantity > 0) {
      itemCount += line.quantity;
      subtotalCents += parsePriceToCents(line.price) * line.quantity;
    }
  }

  return {
    itemCount,
    lineCount: cart.length,
    subtotalCents,
    subtotal: formatCentsToDecimal(subtotalCents),
    currency: currency.trim() || "TRY",
  };
}

/**
 * Convert UI cart lines into a frozen `CreateQrOrderRequest` body (`docs/api-contract.md` §5.5).
 */
export function buildQrOrderPayload(
  cart: readonly QrCartItem[],
): CreateQrOrderRequest {
  const items: OrderItemInput[] = cart
    .filter((line) => line.quantity >= 1)
    .map((line) => {
      const trimmedNote = line.notes.trim().slice(0, QR_MAX_NOTE_LENGTH);
      if (trimmedNote.length > 0) {
        return {
          menu_item_id: line.menu_item_id,
          quantity: line.quantity,
          notes: trimmedNote,
        };
      }
      return {
        menu_item_id: line.menu_item_id,
        quantity: line.quantity,
      };
    });

  return { items };
}

/**
 * Return `true` only when the route token matches the offline viewport demo token (`demo-token`).
 */
export function isQrDemoToken(token: string | undefined | null): boolean {
  return (token ?? "").trim() === QR_DEMO_TOKEN;
}

/**
 * Map HTTP / network error codes to sanitized, guest-friendly QR error states.
 * Never leaks raw error messages, internal details, or stack traces.
 */
export function classifyQrError(
  status: number,
  detail?: string | null,
  soldOutItemId?: string | null,
): QrFriendlyError {
  const isSoldOutStatus =
    status === 409 ||
    (status === 400 &&
      (Boolean(soldOutItemId) ||
        (detail ?? "").toLowerCase().includes("sold out")));
  if (isSoldOutStatus) {
    return {
      kind: "sold_out",
      title: "Item currently sold out",
      message: QR_SOLD_OUT_MESSAGE,
      canRetry: false,
      soldOutItemId: soldOutItemId ?? null,
    };
  }
  if (status === 400 || status === 401 || status === 403 || status === 404) {
    return {
      kind: "invalid_token",
      title: "Invalid or expired table QR code",
      message: QR_INVALID_TOKEN_MESSAGE,
      canRetry: false,
    };
  }
  if (status === 429) {
    return {
      kind: "rate_limited",
      title: "Too many requests",
      message: QR_RATE_LIMIT_MESSAGE,
      canRetry: true,
    };
  }
  if (status === 0 || status >= 500) {
    return {
      kind: "network",
      title: "Menu temporarily unavailable",
      message: QR_NETWORK_ERROR_MESSAGE,
      canRetry: true,
    };
  }
  return {
    kind: "unknown",
    title: "Unable to complete request",
    message: QR_NETWORK_ERROR_MESSAGE,
    canRetry: true,
  };
}

/**
 * Describe each customer-facing order status with badge variant, progress step, and terminal flag.
 */
export function getQrOrderStatusMeta(status: OrderStatus): QrOrderStatusMeta {
  switch (status) {
    case "pending":
      return {
        label: "Sent to Kitchen",
        description: "Your order is waiting in the kitchen queue.",
        badgeVariant: "info",
        stepIndex: 0,
        isTerminal: false,
      };
    case "preparing":
      return {
        label: "Preparing",
        description: "The kitchen is preparing your dishes now.",
        badgeVariant: "warning",
        stepIndex: 1,
        isTerminal: false,
      };
    case "ready":
      return {
        label: "Ready to Serve",
        description: "Your order is ready and on its way to your table.",
        badgeVariant: "success",
        stepIndex: 2,
        isTerminal: false,
      };
    case "delivered":
      return {
        label: "Delivered",
        description: "Served to your table. Enjoy your meal!",
        badgeVariant: "success",
        stepIndex: 3,
        isTerminal: true,
      };
    case "paid":
      return {
        label: "Paid",
        description: "Bill settled. Thank you for dining with us!",
        badgeVariant: "neutral",
        stepIndex: 3,
        isTerminal: true,
      };
    case "cancelled":
      return {
        label: "Cancelled",
        description: "This order was cancelled. Ask your waiter for help.",
        badgeVariant: "danger",
        stepIndex: -1,
        isTerminal: true,
      };
  }
}

/**
 * Return `true` if any tracked QR order is still active (non-terminal).
 */
export function shouldPollQrOrders(
  orders: readonly Pick<QrTrackedOrder, "status">[],
): boolean {
  return orders.some((order) => !getQrOrderStatusMeta(order.status).isTerminal);
}

/**
 * Build a tracked customer order entry from a freshly created `OrderResponse`.
 */
export function createTrackedOrderFromResponse(
  response: OrderResponse,
): QrTrackedOrder {
  return {
    order_id: response.order_id,
    status: response.status,
    items: response.items.map((item) => ({ ...item })),
    subtotal: response.subtotal,
    currency: response.currency,
    created_at: response.created_at,
    updated_at: response.created_at,
  };
}

/**
 * Merge a polled `QrOrderStatusResponse` immutably and recompute exact minor-unit subtotal.
 * Returns the original array reference when `order_id` is not found.
 */
export function mergeQrOrderStatusUpdate(
  orders: readonly QrTrackedOrder[],
  update: QrOrderStatusResponse,
): QrTrackedOrder[] {
  const index = orders.findIndex((order) => order.order_id === update.order_id);
  if (index === -1) {
    return orders as QrTrackedOrder[];
  }

  let subtotalCents = 0;
  const nextItems = update.items.map((item) => {
    subtotalCents += parsePriceToCents(item.line_total);
    return { ...item };
  });

  const next = [...orders];
  next[index] = {
    ...orders[index],
    status: update.status,
    items: nextItems,
    subtotal: formatCentsToDecimal(subtotalCents),
    updated_at: update.updated_at,
  };
  return next;
}

/**
 * Immutably mark a menu item as sold out after a `409` stock conflict.
 */
export function markQrMenuItemSoldOut(
  menu: QrMenuResponse | null,
  menuItemId: string,
): QrMenuResponse | null {
  if (!menu) {
    return menu;
  }
  const index = menu.items.findIndex((item) => item.id === menuItemId);
  if (index === -1 || menu.items[index].is_sold_out) {
    return menu;
  }
  const nextItems = [...menu.items];
  nextItems[index] = { ...menu.items[index], is_sold_out: true };
  return { ...menu, items: nextItems };
}

/**
 * Remove any cart lines whose menu item is now sold out and report their names.
 */
export function pruneSoldOutItemsFromQrCart(
  cart: readonly QrCartItem[],
  menuItems: readonly QrMenuItemDto[],
): { items: QrCartItem[]; removedNames: string[] } {
  const soldOutIds = new Set<string>();
  for (const item of menuItems) {
    if (item.is_sold_out) {
      soldOutIds.add(item.id);
    }
  }
  if (soldOutIds.size === 0 || cart.length === 0) {
    return { items: cart as QrCartItem[], removedNames: [] };
  }

  const kept: QrCartItem[] = [];
  const removedNames: string[] = [];
  for (const line of cart) {
    if (soldOutIds.has(line.menu_item_id)) {
      removedNames.push(line.name);
    } else {
      kept.push(line);
    }
  }

  if (removedNames.length === 0) {
    return { items: cart as QrCartItem[], removedNames: [] };
  }
  return { items: kept, removedNames };
}

/**
 * Hash a table QR token into a deterministic, short `sessionStorage` key
 * so raw signed JWT tokens are never persisted as storage keys.
 */
export function buildQrTrackedOrdersStorageKey(token: string): string {
  const input = token.trim();
  let hash = 0x811c9dc5;
  for (let i = 0; i < input.length; i += 1) {
    hash ^= input.charCodeAt(i);
    hash = Math.imul(hash, 0x01000193);
  }
  const hex = (hash >>> 0).toString(16).padStart(8, "0");
  return `crm_qr_orders_${hex}`;
}
