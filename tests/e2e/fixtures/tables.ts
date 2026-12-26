import type { APIRequestContext } from "@playwright/test";

export type TableStatus = "empty" | "occupied" | "awaiting_order";

export interface TableDto {
  id: string;
  table_number: number;
  name: string;
  capacity: number;
  status: TableStatus;
  qr_version: number;
  updated_at: string;
}

export interface TableQrTokenDto {
  table_id: string;
  table_number: number;
  table_name: string;
  qr_version: number;
  qr_token: string;
  qr_path: string;
  expires_at: string;
}

export interface SeedTableSpec {
  table_number: number;
  name: string;
  capacity: number;
}

export interface SeededTableResult {
  table: TableDto;
  created: boolean;
  reset: boolean;
  qrToken?: TableQrTokenDto;
}

export interface MenuItemDto {
  id: string;
  name: string;
  category: string;
  description: string | null;
  price: string;
  currency: string;
  stock_qty: number;
  is_available: boolean;
  is_sold_out: boolean;
  updated_at: string;
}

/**
 * Dedicated table numbers well above the 12 seeded tables per tenant in `scripts/seed.py`.
 */
export const DEFAULT_E2E_TEST_TABLES: readonly SeedTableSpec[] = [
  { table_number: 91, name: "E2E Table 91", capacity: 4 },
  { table_number: 92, name: "E2E Table 92", capacity: 2 },
] as const;

function bearerHeaders(accessToken: string): Record<string, string> {
  return {
    Authorization: `Bearer ${accessToken}`,
  };
}

/**
 * List all dining tables visible to the authenticated tenant via `GET /api/v1/tables`.
 */
export async function listTables(
  request: APIRequestContext,
  accessToken: string,
): Promise<TableDto[]> {
  const response = await request.get("/api/v1/tables", {
    headers: bearerHeaders(accessToken),
  });
  if (!response.ok()) {
    const body = (await response.text()).slice(0, 300);
    throw new Error(
      `E2E listTables failed (HTTP ${response.status()}): ${body}`,
    );
  }
  const payload = (await response.json()) as { items: TableDto[] };
  return payload.items;
}

/**
 * Reset a dining table back to `"empty"` via `PATCH /api/v1/tables/{id}`.
 */
export async function resetTableToEmpty(
  request: APIRequestContext,
  accessToken: string,
  tableId: string,
): Promise<TableDto> {
  const response = await request.patch(`/api/v1/tables/${tableId}`, {
    headers: bearerHeaders(accessToken),
    data: { status: "empty" },
  });
  if (!response.ok()) {
    const body = (await response.text()).slice(0, 300);
    throw new Error(
      `E2E resetTableToEmpty failed for ${tableId} (HTTP ${response.status()}): ${body}`,
    );
  }
  return (await response.json()) as TableDto;
}

/**
 * Fetch the active rotatable QR token for a table via `GET /api/v1/tables/{id}/qr-token`.
 */
export async function getTableQrToken(
  request: APIRequestContext,
  accessToken: string,
  tableId: string,
): Promise<TableQrTokenDto> {
  const response = await request.get(`/api/v1/tables/${tableId}/qr-token`, {
    headers: bearerHeaders(accessToken),
  });
  if (!response.ok()) {
    const body = (await response.text()).slice(0, 300);
    throw new Error(
      `E2E getTableQrToken failed for ${tableId} (HTTP ${response.status()}): ${body}`,
    );
  }
  return (await response.json()) as TableQrTokenDto;
}

/**
 * Idempotently ensure a test dining table exists (handles `409 Conflict`) and
 * optionally resets its status to `"empty"`.
 */
export async function ensureTestTable(
  request: APIRequestContext,
  accessToken: string,
  spec: SeedTableSpec,
  options?: { resetStatus?: boolean },
): Promise<SeededTableResult> {
  const existingTables = await listTables(request, accessToken);
  let table = existingTables.find((t) => t.table_number === spec.table_number);
  let created = false;

  if (!table) {
    const createRes = await request.post("/api/v1/tables", {
      headers: bearerHeaders(accessToken),
      data: {
        table_number: spec.table_number,
        name: spec.name,
        capacity: spec.capacity,
      },
    });

    if (createRes.status() === 409) {
      const refreshed = await listTables(request, accessToken);
      table = refreshed.find((t) => t.table_number === spec.table_number);
      if (!table) {
        throw new Error(
          `E2E ensureTestTable received 409 for table_number=${spec.table_number} but could not find it on re-fetch`,
        );
      }
    } else if (!createRes.ok()) {
      const body = (await createRes.text()).slice(0, 300);
      throw new Error(
        `E2E ensureTestTable failed for table_number=${spec.table_number} (HTTP ${createRes.status()}): ${body}`,
      );
    } else {
      table = (await createRes.json()) as TableDto;
      created = true;
    }
  }

  let reset = false;
  if (options?.resetStatus !== false && table.status !== "empty") {
    table = await resetTableToEmpty(request, accessToken, table.id);
    reset = true;
  }

  return { table, created, reset };
}

/**
 * Idempotently seed a list of E2E dining tables and optionally resolve QR tokens.
 */
export async function seedTestTables(
  request: APIRequestContext,
  accessToken: string,
  specs: readonly SeedTableSpec[] = DEFAULT_E2E_TEST_TABLES,
  options?: { resetStatus?: boolean; includeQrTokens?: boolean },
): Promise<SeededTableResult[]> {
  const results: SeededTableResult[] = [];
  for (const spec of specs) {
    const result = await ensureTestTable(request, accessToken, spec, {
      resetStatus: options?.resetStatus,
    });
    if (options?.includeQrTokens !== false) {
      result.qrToken = await getTableQrToken(
        request,
        accessToken,
        result.table.id,
      );
    }
    results.push(result);
  }
  return results;
}

/**
 * Ensure a menu item by name has at least `minStock` units available via
 * `GET /api/v1/menu` and `PATCH /api/v1/menu/{id}/stock`.
 */
export async function ensureMenuItemStock(
  request: APIRequestContext,
  accessToken: string,
  params: { name: string; minStock?: number; targetStock?: number },
): Promise<MenuItemDto> {
  const minStock = params.minStock ?? 5;
  const targetStock = params.targetStock ?? Math.max(minStock, 20);

  const listRes = await request.get("/api/v1/menu", {
    headers: bearerHeaders(accessToken),
  });
  if (!listRes.ok()) {
    const body = (await listRes.text()).slice(0, 300);
    throw new Error(
      `E2E ensureMenuItemStock failed to list menu (HTTP ${listRes.status()}): ${body}`,
    );
  }

  const payload = (await listRes.json()) as { items: MenuItemDto[] };
  const targetName = params.name.trim().toLowerCase();
  const item = payload.items.find(
    (candidate) => candidate.name.trim().toLowerCase() === targetName,
  );
  if (!item) {
    throw new Error(`E2E ensureMenuItemStock could not find item "${params.name}"`);
  }

  if (item.stock_qty >= minStock && !item.is_sold_out) {
    return item;
  }

  const patchRes = await request.patch(`/api/v1/menu/${item.id}/stock`, {
    headers: bearerHeaders(accessToken),
    data: {
      stock_qty: targetStock,
      reason: "E2E fixture replenishment",
    },
  });
  if (!patchRes.ok()) {
    const body = (await patchRes.text()).slice(0, 300);
    throw new Error(
      `E2E ensureMenuItemStock failed to update stock for ${item.id} (HTTP ${patchRes.status()}): ${body}`,
    );
  }

  const updated = (await patchRes.json()) as Partial<MenuItemDto>;
  return {
    ...item,
    ...updated,
  };
}
