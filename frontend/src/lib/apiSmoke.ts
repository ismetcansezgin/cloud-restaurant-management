import type {
  AuditLogQueryParams,
  BillHistoryQueryParams,
  MenuQueryParams,
  OrderSource,
  OrderStatus,
  PaymentMethod,
  RevenueReportQueryParams,
  TableStatus,
  UserRole,
} from "../types/api";

export type HttpMethod = "GET" | "POST" | "PATCH" | "DELETE" | "WS";

export type BackendServiceName =
  | "auth-service"
  | "menu-stock-service"
  | "order-service"
  | "billing-reports-service"
  | "realtime-gateway";

export interface EndpointContractSpec {
  id: string;
  service: BackendServiceName;
  method: HttpMethod;
  path: string;
  allowedRoles: readonly string[];
}

export type DtoValidationResult =
  | { ok: true }
  | { ok: false; errors: string[] };

export const BACKEND_HEALTH_PROBES: readonly {
  service: BackendServiceName;
  path: string;
}[] = [
  { service: "auth-service", path: "/api/v1/auth/healthz" },
  { service: "menu-stock-service", path: "/api/v1/menu/healthz" },
  { service: "order-service", path: "/api/v1/orders/healthz" },
  { service: "billing-reports-service", path: "/api/v1/bills/healthz" },
  { service: "realtime-gateway", path: "/ws/healthz" },
] as const;

export const BACKEND_ENDPOINT_CATALOG: readonly EndpointContractSpec[] = [
  // auth-service
  {
    id: "auth.healthz",
    service: "auth-service",
    method: "GET",
    path: "/api/v1/auth/healthz",
    allowedRoles: ["public"],
  },
  {
    id: "auth.login",
    service: "auth-service",
    method: "POST",
    path: "/api/v1/auth/login",
    allowedRoles: ["public"],
  },
  {
    id: "auth.refresh",
    service: "auth-service",
    method: "POST",
    path: "/api/v1/auth/refresh",
    allowedRoles: ["public"],
  },
  {
    id: "auth.me",
    service: "auth-service",
    method: "GET",
    path: "/api/v1/auth/me",
    allowedRoles: ["waiter", "chef", "cashier", "manager"],
  },
  {
    id: "auth.logout",
    service: "auth-service",
    method: "POST",
    path: "/api/v1/auth/logout",
    allowedRoles: ["waiter", "chef", "cashier", "manager"],
  },
  {
    id: "auth.users.list",
    service: "auth-service",
    method: "GET",
    path: "/api/v1/auth/users",
    allowedRoles: ["manager"],
  },
  {
    id: "auth.users.create",
    service: "auth-service",
    method: "POST",
    path: "/api/v1/auth/users",
    allowedRoles: ["manager"],
  },
  {
    id: "auth.users.deactivate",
    service: "auth-service",
    method: "DELETE",
    path: "/api/v1/auth/users/{user_id}",
    allowedRoles: ["manager"],
  },

  // menu-stock-service
  {
    id: "menu.healthz",
    service: "menu-stock-service",
    method: "GET",
    path: "/api/v1/menu/healthz",
    allowedRoles: ["public"],
  },
  {
    id: "menu.list",
    service: "menu-stock-service",
    method: "GET",
    path: "/api/v1/menu",
    allowedRoles: ["waiter", "chef", "cashier", "manager"],
  },
  {
    id: "menu.create",
    service: "menu-stock-service",
    method: "POST",
    path: "/api/v1/menu",
    allowedRoles: ["manager"],
  },
  {
    id: "menu.update",
    service: "menu-stock-service",
    method: "PATCH",
    path: "/api/v1/menu/{item_id}",
    allowedRoles: ["manager"],
  },
  {
    id: "menu.updateStock",
    service: "menu-stock-service",
    method: "PATCH",
    path: "/api/v1/menu/{item_id}/stock",
    allowedRoles: ["manager"],
  },
  {
    id: "tables.list",
    service: "menu-stock-service",
    method: "GET",
    path: "/api/v1/tables",
    allowedRoles: ["waiter", "cashier", "manager"],
  },
  {
    id: "tables.create",
    service: "menu-stock-service",
    method: "POST",
    path: "/api/v1/tables",
    allowedRoles: ["manager"],
  },
  {
    id: "tables.update",
    service: "menu-stock-service",
    method: "PATCH",
    path: "/api/v1/tables/{table_id}",
    allowedRoles: ["waiter", "manager"],
  },
  {
    id: "tables.qrToken",
    service: "menu-stock-service",
    method: "GET",
    path: "/api/v1/tables/{table_id}/qr-token",
    allowedRoles: ["waiter", "manager"],
  },
  {
    id: "tables.qrTokenRotate",
    service: "menu-stock-service",
    method: "POST",
    path: "/api/v1/tables/{table_id}/qr-token/rotate",
    allowedRoles: ["manager"],
  },
  {
    id: "audit.list",
    service: "menu-stock-service",
    method: "GET",
    path: "/api/v1/audit-logs",
    allowedRoles: ["manager"],
  },

  // order-service
  {
    id: "orders.healthz",
    service: "order-service",
    method: "GET",
    path: "/api/v1/orders/healthz",
    allowedRoles: ["public"],
  },
  {
    id: "orders.create",
    service: "order-service",
    method: "POST",
    path: "/api/v1/orders",
    allowedRoles: ["waiter", "manager"],
  },
  {
    id: "orders.kds",
    service: "order-service",
    method: "GET",
    path: "/api/v1/orders/kds",
    allowedRoles: ["chef", "manager"],
  },
  {
    id: "orders.preparing",
    service: "order-service",
    method: "PATCH",
    path: "/api/v1/orders/{order_id}/preparing",
    allowedRoles: ["chef", "manager"],
  },
  {
    id: "orders.ready",
    service: "order-service",
    method: "PATCH",
    path: "/api/v1/orders/{order_id}/ready",
    allowedRoles: ["chef", "manager"],
  },
  {
    id: "orders.delivered",
    service: "order-service",
    method: "PATCH",
    path: "/api/v1/orders/{order_id}/delivered",
    allowedRoles: ["waiter", "chef", "manager"],
  },
  {
    id: "orders.cancel",
    service: "order-service",
    method: "PATCH",
    path: "/api/v1/orders/{order_id}/cancel",
    allowedRoles: ["waiter", "manager"],
  },
  {
    id: "qr.menu",
    service: "order-service",
    method: "GET",
    path: "/api/v1/qr/{token}/menu",
    allowedRoles: ["public"],
  },
  {
    id: "qr.createOrder",
    service: "order-service",
    method: "POST",
    path: "/api/v1/qr/{token}/orders",
    allowedRoles: ["public"],
  },
  {
    id: "qr.orderStatus",
    service: "order-service",
    method: "GET",
    path: "/api/v1/qr/{token}/orders/{order_id}",
    allowedRoles: ["public"],
  },

  // billing-reports-service
  {
    id: "bills.healthz",
    service: "billing-reports-service",
    method: "GET",
    path: "/api/v1/bills/healthz",
    allowedRoles: ["public"],
  },
  {
    id: "bills.active",
    service: "billing-reports-service",
    method: "GET",
    path: "/api/v1/bills/active",
    allowedRoles: ["cashier", "manager"],
  },
  {
    id: "bills.tablePreview",
    service: "billing-reports-service",
    method: "GET",
    path: "/api/v1/bills/table/{table_id}",
    allowedRoles: ["cashier", "waiter", "manager"],
  },
  {
    id: "bills.close",
    service: "billing-reports-service",
    method: "POST",
    path: "/api/v1/bills/close",
    allowedRoles: ["cashier"],
  },
  {
    id: "bills.history",
    service: "billing-reports-service",
    method: "GET",
    path: "/api/v1/bills/history",
    allowedRoles: ["cashier", "manager"],
  },
  {
    id: "bills.getById",
    service: "billing-reports-service",
    method: "GET",
    path: "/api/v1/bills/{bill_id}",
    allowedRoles: ["cashier", "manager"],
  },
  {
    id: "reports.revenue",
    service: "billing-reports-service",
    method: "GET",
    path: "/api/v1/reports/revenue",
    allowedRoles: ["manager"],
  },

  // realtime-gateway
  {
    id: "ws.healthz",
    service: "realtime-gateway",
    method: "GET",
    path: "/ws/healthz",
    allowedRoles: ["public"],
  },
  {
    id: "ws.stream",
    service: "realtime-gateway",
    method: "WS",
    path: "/ws",
    allowedRoles: ["waiter", "chef", "cashier", "manager"],
  },
] as const;

const USER_ROLES = new Set<UserRole>(["waiter", "chef", "cashier", "manager"]);
const TABLE_STATUSES = new Set<TableStatus>([
  "empty",
  "occupied",
  "awaiting_order",
]);
const ORDER_SOURCES = new Set<OrderSource>(["waiter", "qr"]);
const ORDER_STATUSES = new Set<OrderStatus>([
  "pending",
  "preparing",
  "ready",
  "delivered",
  "cancelled",
  "paid",
]);
const PAYMENT_METHODS = new Set<PaymentMethod>(["cash", "card"]);
const MONEY_REGEX = /^\d+\.\d{2}$/;

/**
 * Generate an RFC-4122 v4 UUID for `Idempotency-Key` headers (`NFR-8`).
 */
export function generateIdempotencyKey(): string {
  const randomUuid = globalThis.crypto?.randomUUID?.();
  if (typeof randomUuid === "string" && randomUuid.length > 0) {
    return randomUuid;
  }

  const bytes = new Uint8Array(16);
  if (globalThis.crypto?.getRandomValues) {
    globalThis.crypto.getRandomValues(bytes);
  } else {
    for (let i = 0; i < bytes.length; i += 1) {
      bytes[i] = Math.floor(Math.random() * 256);
    }
  }
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0"));
  return `${hex.slice(0, 4).join("")}-${hex.slice(4, 6).join("")}-${hex.slice(6, 8).join("")}-${hex.slice(8, 10).join("")}-${hex.slice(10, 16).join("")}`;
}

/**
 * Build query parameters for `GET /api/v1/menu` omitting empty values.
 */
export function buildMenuQueryParams(
  params: MenuQueryParams = {},
): Record<string, string | boolean> {
  const query: Record<string, string | boolean> = {};
  const category = params.category?.trim();
  if (category) {
    query.category = category;
  }
  if (typeof params.available_only === "boolean") {
    query.available_only = params.available_only;
  }
  return query;
}

/**
 * Build query parameters for `GET /api/v1/audit-logs`.
 */
export function buildAuditLogQueryParams(
  params: AuditLogQueryParams = {},
): Record<string, string | number> {
  const query: Record<string, string | number> = {};
  if (params.action?.trim()) query.action = params.action.trim();
  if (params.from?.trim()) query.from = params.from.trim();
  if (params.to?.trim()) query.to = params.to.trim();
  if (typeof params.limit === "number" && Number.isFinite(params.limit)) {
    query.limit = Math.max(1, Math.floor(params.limit));
  }
  if (typeof params.offset === "number" && Number.isFinite(params.offset)) {
    query.offset = Math.max(0, Math.floor(params.offset));
  }
  if (params.format === "json" || params.format === "csv") {
    query.format = params.format;
  }
  return query;
}

/**
 * Build query parameters for `GET /api/v1/bills/history`.
 */
export function buildBillHistoryQueryParams(
  params: BillHistoryQueryParams = {},
): Record<string, string | number> {
  const query: Record<string, string | number> = {};
  if (params.from?.trim()) query.from = params.from.trim();
  if (params.to?.trim()) query.to = params.to.trim();
  if (typeof params.limit === "number" && Number.isFinite(params.limit)) {
    query.limit = Math.max(1, Math.floor(params.limit));
  }
  if (typeof params.offset === "number" && Number.isFinite(params.offset)) {
    query.offset = Math.max(0, Math.floor(params.offset));
  }
  return query;
}

/**
 * Build query parameters for `GET /api/v1/reports/revenue`.
 */
export function buildRevenueReportQueryParams(
  params: RevenueReportQueryParams = {},
): Record<string, string | number> {
  const query: Record<string, string | number> = {};
  if (params.from?.trim()) query.from = params.from.trim();
  if (params.to?.trim()) query.to = params.to.trim();
  if (
    typeof params.top_limit === "number" &&
    Number.isFinite(params.top_limit)
  ) {
    query.top_limit = Math.max(1, Math.min(50, Math.floor(params.top_limit)));
  }
  return query;
}

/**
 * Check whether a value is serialized as a 2-decimal money string (e.g. `"180.00"`).
 */
export function isDecimalMoneyString(value: unknown): value is string {
  return typeof value === "string" && MONEY_REGEX.test(value);
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function finishValidation(errors: string[]): DtoValidationResult {
  return errors.length === 0 ? { ok: true } : { ok: false, errors };
}

function reqString(
  obj: Record<string, unknown>,
  field: string,
  errors: string[],
): void {
  if (typeof obj[field] !== "string" || obj[field].length === 0) {
    errors.push(`Expected non-empty string for '${field}'`);
  }
}

function reqBoolean(
  obj: Record<string, unknown>,
  field: string,
  errors: string[],
): void {
  if (typeof obj[field] !== "boolean") {
    errors.push(`Expected boolean for '${field}'`);
  }
}

function reqInt(
  obj: Record<string, unknown>,
  field: string,
  errors: string[],
): void {
  const v = obj[field];
  if (typeof v !== "number" || !Number.isInteger(v)) {
    errors.push(`Expected integer for '${field}'`);
  }
}

function reqMoney(
  obj: Record<string, unknown>,
  field: string,
  errors: string[],
): void {
  if (!isDecimalMoneyString(obj[field])) {
    errors.push(`Expected 2-decimal money string for '${field}'`);
  }
}

function reqEnum<T extends string>(
  obj: Record<string, unknown>,
  field: string,
  allowed: ReadonlySet<T>,
  errors: string[],
): void {
  if (typeof obj[field] !== "string" || !allowed.has(obj[field] as T)) {
    errors.push(
      `Invalid enum value for '${field}': ${String(obj[field] ?? "undefined")}`,
    );
  }
}

function checkBillLineItems(
  value: unknown,
  prefix: string,
  errors: string[],
): void {
  if (!Array.isArray(value)) {
    errors.push(`Expected array for '${prefix}'`);
    return;
  }
  value.forEach((item, idx) => {
    if (!isRecord(item)) {
      errors.push(`Expected object at '${prefix}[${idx}]'`);
      return;
    }
    reqString(item, "menu_item_id", errors);
    reqString(item, "name", errors);
    reqInt(item, "quantity", errors);
    reqMoney(item, "unit_price", errors);
    reqMoney(item, "line_total", errors);
  });
}

export function validateAuthUserDto(data: unknown): DtoValidationResult {
  const errors: string[] = [];
  if (!isRecord(data)) {
    return { ok: false, errors: ["AuthUser must be an object"] };
  }
  reqString(data, "id", errors);
  reqString(data, "tenant_id", errors);
  reqString(data, "tenant_slug", errors);
  reqString(data, "tenant_name", errors);
  reqString(data, "full_name", errors);
  reqString(data, "email", errors);
  reqEnum(data, "role", USER_ROLES, errors);
  return finishValidation(errors);
}

export function validateMenuItemDto(data: unknown): DtoValidationResult {
  const errors: string[] = [];
  if (!isRecord(data)) {
    return { ok: false, errors: ["MenuItemDto must be an object"] };
  }
  reqString(data, "id", errors);
  reqString(data, "name", errors);
  reqString(data, "category", errors);
  reqMoney(data, "price", errors);
  reqString(data, "currency", errors);
  reqInt(data, "stock_qty", errors);
  reqBoolean(data, "is_available", errors);
  reqBoolean(data, "is_sold_out", errors);
  reqString(data, "updated_at", errors);
  return finishValidation(errors);
}

export function validateTableDto(data: unknown): DtoValidationResult {
  const errors: string[] = [];
  if (!isRecord(data)) {
    return { ok: false, errors: ["TableDto must be an object"] };
  }
  reqString(data, "id", errors);
  reqInt(data, "table_number", errors);
  reqString(data, "name", errors);
  reqInt(data, "capacity", errors);
  reqEnum(data, "status", TABLE_STATUSES, errors);
  reqInt(data, "qr_version", errors);
  reqString(data, "updated_at", errors);
  return finishValidation(errors);
}

export function validateTableQrTokenDto(data: unknown): DtoValidationResult {
  const errors: string[] = [];
  if (!isRecord(data)) {
    return { ok: false, errors: ["TableQrTokenResponse must be an object"] };
  }
  reqString(data, "table_id", errors);
  reqInt(data, "table_number", errors);
  reqString(data, "table_name", errors);
  reqInt(data, "qr_version", errors);
  reqString(data, "qr_token", errors);
  reqString(data, "qr_path", errors);
  reqString(data, "expires_at", errors);
  return finishValidation(errors);
}

export function validateOrderResponseDto(data: unknown): DtoValidationResult {
  const errors: string[] = [];
  if (!isRecord(data)) {
    return { ok: false, errors: ["OrderResponse must be an object"] };
  }
  reqString(data, "order_id", errors);
  reqString(data, "tenant_id", errors);
  reqString(data, "table_id", errors);
  reqInt(data, "table_number", errors);
  reqString(data, "table_name", errors);
  reqEnum(data, "source", ORDER_SOURCES, errors);
  reqEnum(data, "status", ORDER_STATUSES, errors);
  checkBillLineItems(data.items, "items", errors);
  reqMoney(data, "subtotal", errors);
  reqString(data, "currency", errors);
  reqString(data, "message", errors);
  reqString(data, "created_at", errors);
  return finishValidation(errors);
}

export function validateQrMenuResponseDto(data: unknown): DtoValidationResult {
  const errors: string[] = [];
  if (!isRecord(data)) {
    return { ok: false, errors: ["QrMenuResponse must be an object"] };
  }
  reqString(data, "tenant_name", errors);
  reqString(data, "table_id", errors);
  reqInt(data, "table_number", errors);
  reqString(data, "table_name", errors);
  reqString(data, "currency", errors);
  if (!Array.isArray(data.items)) {
    errors.push("Expected array for 'items'");
  } else {
    data.items.forEach((item, idx) => {
      if (!isRecord(item)) {
        errors.push(`Expected object at 'items[${idx}]'`);
        return;
      }
      if ("stock_qty" in item) {
        errors.push(
          `QrMenuItemDto at 'items[${idx}]' must not expose internal 'stock_qty'`,
        );
      }
      reqString(item, "id", errors);
      reqString(item, "name", errors);
      reqString(item, "category", errors);
      reqMoney(item, "price", errors);
      reqBoolean(item, "is_sold_out", errors);
    });
  }
  return finishValidation(errors);
}

export function validateKdsQueueResponseDto(
  data: unknown,
): DtoValidationResult {
  const errors: string[] = [];
  if (!isRecord(data)) {
    return { ok: false, errors: ["KdsQueueResponse must be an object"] };
  }
  if (!Array.isArray(data.orders)) {
    errors.push("Expected array for 'orders'");
    return finishValidation(errors);
  }
  data.orders.forEach((order, idx) => {
    if (!isRecord(order)) {
      errors.push(`Expected object at 'orders[${idx}]'`);
      return;
    }
    reqString(order, "order_id", errors);
    reqString(order, "table_id", errors);
    reqInt(order, "table_number", errors);
    reqString(order, "table_name", errors);
    reqEnum(order, "source", ORDER_SOURCES, errors);
    if (order.status !== "pending" && order.status !== "preparing") {
      errors.push(
        `Invalid active KDS status at 'orders[${idx}]': ${String(order.status)}`,
      );
    }
    if (!Array.isArray(order.items)) {
      errors.push(`Expected array for 'orders[${idx}].items'`);
    } else {
      order.items.forEach((line, lineIdx) => {
        if (!isRecord(line)) {
          errors.push(`Expected object at 'orders[${idx}].items[${lineIdx}]'`);
          return;
        }
        reqString(line, "menu_item_id", errors);
        reqString(line, "name", errors);
        reqInt(line, "quantity", errors);
      });
    }
    reqString(order, "created_at", errors);
  });
  return finishValidation(errors);
}

export function validateOrderStatusTransitionDto(
  data: unknown,
): DtoValidationResult {
  const errors: string[] = [];
  if (!isRecord(data)) {
    return {
      ok: false,
      errors: ["OrderStatusTransitionResponse must be an object"],
    };
  }
  reqString(data, "order_id", errors);
  reqEnum(data, "status", ORDER_STATUSES, errors);
  if (
    data.table_status !== undefined &&
    data.table_status !== null &&
    !TABLE_STATUSES.has(data.table_status as TableStatus)
  ) {
    errors.push(
      `Invalid table_status value: ${String(data.table_status)}`,
    );
  }
  reqString(data, "updated_at", errors);
  return finishValidation(errors);
}

export function validateActiveBillsResponseDto(
  data: unknown,
): DtoValidationResult {
  const errors: string[] = [];
  if (!isRecord(data)) {
    return { ok: false, errors: ["ActiveBillsResponse must be an object"] };
  }
  if (!Array.isArray(data.tables)) {
    errors.push("Expected array for 'tables'");
    return finishValidation(errors);
  }
  data.tables.forEach((row, idx) => {
    if (!isRecord(row)) {
      errors.push(`Expected object at 'tables[${idx}]'`);
      return;
    }
    reqString(row, "table_id", errors);
    reqInt(row, "table_number", errors);
    reqString(row, "table_name", errors);
    reqEnum(row, "table_status", TABLE_STATUSES, errors);
    reqInt(row, "open_order_count", errors);
    reqInt(row, "unready_order_count", errors);
    reqBoolean(row, "can_close", errors);
    reqMoney(row, "subtotal", errors);
    if (typeof row.tax_rate !== "string" || row.tax_rate.length === 0) {
      errors.push(`Expected decimal string for 'tables[${idx}].tax_rate'`);
    }
    reqMoney(row, "tax_amount", errors);
    reqMoney(row, "grand_total", errors);
    reqString(row, "currency", errors);
    reqString(row, "last_order_at", errors);
  });
  return finishValidation(errors);
}

export function validateTableBillPreviewDto(
  data: unknown,
): DtoValidationResult {
  const errors: string[] = [];
  if (!isRecord(data)) {
    return { ok: false, errors: ["TableBillPreviewResponse must be an object"] };
  }
  reqString(data, "table_id", errors);
  reqInt(data, "table_number", errors);
  reqString(data, "table_name", errors);
  reqEnum(data, "table_status", TABLE_STATUSES, errors);
  reqBoolean(data, "can_close", errors);
  if (!Array.isArray(data.blocking_orders)) {
    errors.push("Expected array for 'blocking_orders'");
  }
  if (!Array.isArray(data.orders)) {
    errors.push("Expected array for 'orders'");
  }
  checkBillLineItems(data.items, "items", errors);
  reqMoney(data, "subtotal", errors);
  if (typeof data.tax_rate !== "string" || data.tax_rate.length === 0) {
    errors.push("Expected string for 'tax_rate'");
  }
  reqMoney(data, "tax_amount", errors);
  reqMoney(data, "grand_total", errors);
  reqString(data, "currency", errors);
  return finishValidation(errors);
}

export function validateClosedBillResponseDto(
  data: unknown,
): DtoValidationResult {
  const errors: string[] = [];
  if (!isRecord(data)) {
    return { ok: false, errors: ["ClosedBillResponse must be an object"] };
  }
  reqString(data, "bill_id", errors);
  reqString(data, "tenant_id", errors);
  reqString(data, "table_id", errors);
  reqInt(data, "table_number", errors);
  reqString(data, "table_name", errors);
  reqString(data, "cashier_user_id", errors);
  reqEnum(data, "payment_method", PAYMENT_METHODS, errors);
  checkBillLineItems(data.items, "items", errors);
  reqMoney(data, "subtotal", errors);
  if (typeof data.tax_rate !== "string" || data.tax_rate.length === 0) {
    errors.push("Expected string for 'tax_rate'");
  }
  reqMoney(data, "tax_amount", errors);
  reqMoney(data, "grand_total", errors);
  reqString(data, "currency", errors);
  if (!Array.isArray(data.closed_order_ids)) {
    errors.push("Expected array for 'closed_order_ids'");
  }
  reqString(data, "closed_at", errors);
  return finishValidation(errors);
}

export function validateRevenueReportDto(data: unknown): DtoValidationResult {
  const errors: string[] = [];
  if (!isRecord(data)) {
    return { ok: false, errors: ["RevenueReportResponse must be an object"] };
  }
  reqString(data, "from", errors);
  reqString(data, "to", errors);
  reqString(data, "currency", errors);

  if (!isRecord(data.summary)) {
    errors.push("Expected object for 'summary'");
  } else {
    reqMoney(data.summary, "total_revenue", errors);
    reqMoney(data.summary, "total_subtotal", errors);
    reqMoney(data.summary, "total_tax", errors);
    reqInt(data.summary, "closed_bill_count", errors);
    reqMoney(data.summary, "average_bill_value", errors);
    if (!isRecord(data.summary.payment_breakdown)) {
      errors.push("Expected object for 'summary.payment_breakdown'");
    } else {
      reqMoney(data.summary.payment_breakdown, "cash", errors);
      reqMoney(data.summary.payment_breakdown, "card", errors);
    }
  }

  if (!Array.isArray(data.daily_series)) {
    errors.push("Expected array for 'daily_series'");
  } else {
    data.daily_series.forEach((pt, idx) => {
      if (!isRecord(pt)) {
        errors.push(`Expected object at 'daily_series[${idx}]'`);
        return;
      }
      reqString(pt, "date", errors);
      reqMoney(pt, "revenue", errors);
      reqInt(pt, "bill_count", errors);
    });
  }

  if (!Array.isArray(data.top_items)) {
    errors.push("Expected array for 'top_items'");
  } else {
    data.top_items.forEach((top, idx) => {
      if (!isRecord(top)) {
        errors.push(`Expected object at 'top_items[${idx}]'`);
        return;
      }
      reqString(top, "menu_item_id", errors);
      reqString(top, "name", errors);
      reqInt(top, "quantity_sold", errors);
      reqMoney(top, "total_revenue", errors);
    });
  }

  return finishValidation(errors);
}

export function validateAuditLogListDto(data: unknown): DtoValidationResult {
  const errors: string[] = [];
  if (!isRecord(data)) {
    return { ok: false, errors: ["AuditLogListResponse must be an object"] };
  }
  reqInt(data, "total", errors);
  if (!Array.isArray(data.items)) {
    errors.push("Expected array for 'items'");
    return finishValidation(errors);
  }
  data.items.forEach((entry, idx) => {
    if (!isRecord(entry)) {
      errors.push(`Expected object at 'items[${idx}]'`);
      return;
    }
    reqString(entry, "id", errors);
    reqString(entry, "tenant_id", errors);
    if (entry.user_id !== null && typeof entry.user_id !== "string") {
      errors.push(`Expected string or null for 'items[${idx}].user_id'`);
    }
    reqString(entry, "action", errors);
    reqString(entry, "entity_type", errors);
    if (entry.entity_id !== null && typeof entry.entity_id !== "string") {
      errors.push(`Expected string or null for 'items[${idx}].entity_id'`);
    }
    if (!isRecord(entry.metadata)) {
      errors.push(`Expected object for 'items[${idx}].metadata'`);
    }
    reqString(entry, "created_at", errors);
  });
  return finishValidation(errors);
}
