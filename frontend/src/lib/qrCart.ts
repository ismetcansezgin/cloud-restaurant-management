import type {
  CreateQrOrderRequest,
  OrderItemInput,
  QrMenuItemDto,
  QrMenuResponse,
} from "../types/api";

export const QR_SOLD_OUT_MESSAGE = "This item is currently sold out";
export const QR_ORDER_CONFIRMED_MESSAGE =
  "Your order has been sent to the kitchen";
export const QR_MAX_NOTE_LENGTH = 250;
export const QR_MAX_CART_LINES = 50;
export const QR_CATEGORY_ALL = "All";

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
