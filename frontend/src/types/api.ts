export type UserRole = "waiter" | "chef" | "cashier" | "manager";

export type TableStatus = "empty" | "occupied" | "awaiting_order";

export type OrderStatus =
  | "pending"
  | "preparing"
  | "ready"
  | "delivered"
  | "cancelled"
  | "paid";

export type OrderSource = "waiter" | "qr";

export type PaymentMethod = "cash" | "card";

export type WsChannel = "kds" | "tables";

export type AuditAction =
  | "LOGIN_SUCCEEDED"
  | "LOGIN_FAILED"
  | "USER_CREATED"
  | "USER_ANONYMIZED"
  | "STOCK_UPDATED"
  | "QR_TOKEN_ROTATED"
  | "ORDER_CREATED"
  | "ORDER_READY"
  | "ORDER_DELIVERED"
  | "ORDER_CANCELLED"
  | "BILL_CLOSED";

export const ROLE_HOME_ROUTE: Record<UserRole, string> = {
  waiter: "/waiter",
  chef: "/kds",
  cashier: "/cashier",
  manager: "/manager",
};

// ---------------------------------------------------------------------------
// §1 & §3.1 Health, Readiness & Error Payloads
// ---------------------------------------------------------------------------

export interface ServiceHealthResponse {
  status: string;
  service: string;
}

export interface ServiceReadyResponse {
  status: string;
  service: string;
  checks: {
    postgres?: boolean;
    redis?: boolean;
  };
}

export interface BlockingOrder {
  order_id: string;
  status: "pending" | "preparing";
  created_at: string;
}

export interface ApiErrorPayload {
  detail?: string;
  menu_item_id?: string;
  blocking_order_ids?: string[];
  blocking_orders?: BlockingOrder[];
  [key: string]: unknown;
}

// ---------------------------------------------------------------------------
// §3 Auth & Staff RBAC API (`auth-service`)
// ---------------------------------------------------------------------------

export interface AuthUser {
  id: string;
  tenant_id: string;
  tenant_slug: string;
  tenant_name: string;
  full_name: string;
  email: string;
  role: UserRole;
  is_active?: boolean;
}

export interface LoginRequest {
  tenant_slug: string;
  email: string;
  password: string;
}

export interface LoginResponse {
  access_token: string;
  refresh_token: string;
  token_type: "bearer";
  expires_in: number;
  user: AuthUser;
}

export interface RefreshRequest {
  refresh_token: string;
}

export interface RefreshResponse {
  access_token: string;
  refresh_token: string;
  token_type: "bearer";
  expires_in: number;
}

export interface LogoutRequest {
  refresh_token?: string;
}

export interface StaffUserSummary {
  id: string;
  full_name: string;
  email: string;
  role: UserRole;
  is_active: boolean;
  created_at: string;
}

export interface StaffUserListResponse {
  items: StaffUserSummary[];
}

export interface CreateStaffUserRequest {
  full_name: string;
  email: string;
  role: UserRole;
  password: string;
}

export interface DeactivateStaffUserResponse {
  id: string;
  is_active: boolean;
  detail: string;
  full_name?: string;
  email?: string;
  message?: string;
}

// ---------------------------------------------------------------------------
// §4 Menu, Stock, Tables & Audit Logs (`menu-stock-service`)
// ---------------------------------------------------------------------------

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

export interface MenuListResponse {
  items: MenuItemDto[];
}

export interface CreateMenuItemRequest {
  name: string;
  category: string;
  description?: string | null;
  price: string;
  stock_qty: number;
  is_available?: boolean;
}

export interface UpdateMenuItemRequest {
  name?: string;
  category?: string;
  description?: string | null;
  price?: string;
  is_available?: boolean;
}

export interface UpdateMenuStockRequest {
  stock_qty: number;
  reason?: string | null;
}

export interface UpdateMenuStockResponse {
  id: string;
  name: string;
  stock_qty: number;
  is_available: boolean;
  is_sold_out: boolean;
  updated_at: string;
}

export interface TableDto {
  id: string;
  table_number: number;
  name: string;
  capacity: number;
  status: TableStatus;
  qr_version: number;
  updated_at: string;
}

export interface TableListResponse {
  items: TableDto[];
}

export interface CreateTableRequest {
  table_number: number;
  name: string;
  capacity: number;
}

export interface UpdateTableRequest {
  name?: string;
  capacity?: number;
  status?: TableStatus;
}

export interface TableQrTokenResponse {
  table_id: string;
  table_number: number;
  table_name: string;
  qr_version: number;
  qr_token: string;
  qr_path: string;
  expires_at: string;
}

export interface AuditLogEntry {
  id: string;
  tenant_id: string;
  user_id: string | null;
  action: AuditAction | string;
  entity_type: string;
  entity_id: string | null;
  metadata: Record<string, unknown>;
  created_at: string;
}

export interface AuditLogListResponse {
  total: number;
  items: AuditLogEntry[];
}

export interface AuditLogQueryParams {
  action?: string;
  from?: string;
  to?: string;
  limit?: number;
  offset?: number;
  format?: "json" | "csv";
}

// ---------------------------------------------------------------------------
// §5 Order, Customer QR, KDS & Realtime WebSocket (`order-service`, `realtime-gateway`)
// ---------------------------------------------------------------------------

export interface OrderItemInput {
  menu_item_id: string;
  quantity: number;
  notes?: string | null;
}

export interface CreateWaiterOrderRequest {
  table_id: string;
  items: OrderItemInput[];
}

export interface OrderItemOut {
  menu_item_id: string;
  name: string;
  quantity: number;
  unit_price: string;
  line_total: string;
  notes?: string | null;
}

export interface OrderResponse {
  order_id: string;
  tenant_id: string;
  table_id: string;
  table_number: number;
  table_name: string;
  source: OrderSource;
  status: OrderStatus;
  items: OrderItemOut[];
  subtotal: string;
  currency: string;
  message: string;
  created_at: string;
}

export interface QrMenuItemDto {
  id: string;
  name: string;
  category: string;
  description: string | null;
  price: string;
  is_sold_out: boolean;
}

export interface QrMenuResponse {
  tenant_name: string;
  table_id: string;
  table_number: number;
  table_name: string;
  currency: string;
  items: QrMenuItemDto[];
}

export interface CreateQrOrderRequest {
  items: OrderItemInput[];
}

export interface QrOrderStatusResponse {
  order_id: string;
  status: OrderStatus;
  items: OrderItemOut[];
  updated_at: string;
}

export interface KdsOrderItemDto {
  menu_item_id: string;
  name: string;
  quantity: number;
  notes?: string | null;
}

export interface KdsOrderDto {
  order_id: string;
  table_id: string;
  table_number: number;
  table_name: string;
  source: OrderSource;
  status: Extract<OrderStatus, "pending" | "preparing">;
  items: KdsOrderItemDto[];
  created_at: string;
}

export interface KdsQueueResponse {
  orders: KdsOrderDto[];
}

export interface OrderStatusTransitionResponse {
  order_id: string;
  status: OrderStatus;
  table_status?: TableStatus | null;
  updated_at: string;
}

export interface CancelOrderRequest {
  reason: string;
}

export interface NewOrderEvent {
  event: "new_order";
  tenant_id: string;
  order_id: string;
  table_id: string;
  table_number: number;
  table_name: string;
  source: OrderSource;
  status: Extract<OrderStatus, "pending">;
  items: KdsOrderItemDto[];
  created_at: string;
}

export interface OrderPreparingEvent {
  event: "order_preparing";
  tenant_id: string;
  order_id: string;
  table_id: string;
  table_number: number;
  table_name: string;
  status: Extract<OrderStatus, "preparing">;
  timestamp: string;
}

export interface OrderReadyEvent {
  event: "order_ready";
  tenant_id: string;
  order_id: string;
  table_id: string;
  table_number: number;
  table_name: string;
  status: Extract<OrderStatus, "ready">;
  timestamp: string;
}

export interface OrderCancelledEvent {
  event: "order_cancelled";
  tenant_id: string;
  order_id: string;
  table_id: string;
  table_number: number;
  reason: string;
  timestamp: string;
}

export interface TableStatusChangedEvent {
  event: "table_status_changed";
  tenant_id: string;
  table_id: string;
  table_number: number;
  status: TableStatus;
  timestamp: string;
}

export interface StockUpdatedEvent {
  event: "stock_updated";
  tenant_id: string;
  menu_item_id: string;
  stock_qty: number;
  is_sold_out: boolean;
  timestamp: string;
}

export type RealtimeEvent =
  | NewOrderEvent
  | OrderPreparingEvent
  | OrderReadyEvent
  | OrderCancelledEvent
  | TableStatusChangedEvent
  | StockUpdatedEvent;

export interface WsPingMessage {
  type: "ping";
}

export interface WsPongMessage {
  type: "pong";
  timestamp: string;
}

export interface WsResyncRequiredMessage {
  type: "resync_required";
  reason?: string;
  timestamp?: string;
}

export interface WsServerShutdownMessage {
  type: "server_shutdown";
  reason?: string;
  reconnect?: boolean;
  timestamp?: string;
}

export type RealtimeEventType = RealtimeEvent["event"];

export interface RealtimeEventMap {
  new_order: NewOrderEvent;
  order_preparing: OrderPreparingEvent;
  order_ready: OrderReadyEvent;
  order_cancelled: OrderCancelledEvent;
  table_status_changed: TableStatusChangedEvent;
  stock_updated: StockUpdatedEvent;
}

export interface WsConnectedMessage {
  type: "connected";
  tenant_id: string;
  channels: WsChannel[];
}

export type WsInboundMessage =
  | RealtimeEvent
  | WsConnectedMessage
  | WsPongMessage
  | WsResyncRequiredMessage
  | WsServerShutdownMessage;

// ---------------------------------------------------------------------------
// §6 Billing & Revenue Reports API (`billing-reports-service`)
// ---------------------------------------------------------------------------

export interface ActiveTableBillSummary {
  table_id: string;
  table_number: number;
  table_name: string;
  table_status: TableStatus;
  open_order_count: number;
  unready_order_count: number;
  can_close: boolean;
  subtotal: string;
  tax_rate: string;
  tax_amount: string;
  grand_total: string;
  currency: string;
  last_order_at: string;
}

export interface ActiveBillsResponse {
  tables: ActiveTableBillSummary[];
}

export interface BillOrderSummary {
  order_id: string;
  source: OrderSource;
  status: OrderStatus;
  created_at: string;
}

export interface BillLineItem {
  menu_item_id: string;
  name: string;
  quantity: number;
  unit_price: string;
  line_total: string;
}

export interface TableBillPreviewResponse {
  table_id: string;
  table_number: number;
  table_name: string;
  table_status: TableStatus;
  can_close: boolean;
  blocking_orders: BlockingOrder[];
  orders: BillOrderSummary[];
  items: BillLineItem[];
  subtotal: string;
  tax_rate: string;
  tax_amount: string;
  grand_total: string;
  currency: string;
}

export interface CloseBillRequest {
  table_id: string;
  payment_method: PaymentMethod;
}

export interface ClosedBillResponse {
  bill_id: string;
  tenant_id: string;
  table_id: string;
  table_number: number;
  table_name: string;
  cashier_user_id: string;
  payment_method: PaymentMethod;
  items: BillLineItem[];
  subtotal: string;
  tax_rate: string;
  tax_amount: string;
  grand_total: string;
  currency: string;
  closed_order_ids: string[];
  closed_at: string;
}

export interface BillHistoryItem {
  bill_id: string;
  table_number: number;
  table_name: string;
  payment_method: PaymentMethod;
  subtotal: string;
  tax_amount: string;
  grand_total: string;
  currency: string;
  cashier_user_id: string;
  closed_at: string;
}

export interface BillHistoryResponse {
  total: number;
  items: BillHistoryItem[];
}

export interface PaymentBreakdown {
  cash: string;
  card: string;
}

export interface RevenueSummary {
  total_revenue: string;
  total_subtotal: string;
  total_tax: string;
  closed_bill_count: number;
  average_bill_value: string;
  payment_breakdown: PaymentBreakdown;
}

export interface DailyRevenuePoint {
  date: string;
  revenue: string;
  bill_count: number;
}

export interface TopSellingItem {
  menu_item_id: string;
  name: string;
  quantity_sold: number;
  total_revenue: string;
}

export interface RevenueReportResponse {
  from: string;
  to: string;
  currency: string;
  summary: RevenueSummary;
  daily_series: DailyRevenuePoint[];
  top_items: TopSellingItem[];
}

export interface MenuQueryParams {
  category?: string;
  available_only?: boolean;
}

export interface BillHistoryQueryParams {
  from?: string;
  to?: string;
  limit?: number;
  offset?: number;
}

export interface RevenueReportQueryParams {
  from?: string;
  to?: string;
  top_limit?: number;
}

export interface SoldOutErrorPayload {
  detail: string;
  menu_item_id: string;
}

export interface UnreadyOrdersErrorPayload {
  detail: string;
  blocking_order_ids: string[];
  blocking_orders: BlockingOrder[];
}

// ---------------------------------------------------------------------------
// §7 Realtime Snapshot Resync (`GET /api/v1/orders/snapshot`)
// ---------------------------------------------------------------------------

export interface SnapshotTableDto {
  id: string;
  table_number: number;
  name: string;
  capacity: number;
  status: TableStatus;
  qr_version: number;
  active_order_count: number;
  ready_order_count: number;
  unready_order_count: number;
  updated_at: string;
}

export interface SnapshotMenuItemDto {
  id: string;
  name: string;
  category: string;
  description: string | null;
  price: string;
  stock_qty: number;
  is_available: boolean;
  is_sold_out: boolean;
  updated_at: string;
}

export interface SnapshotOrderDto {
  order_id: string;
  table_id: string;
  table_number: number;
  table_name: string;
  source: OrderSource;
  status: OrderStatus;
  items: KdsOrderItemDto[];
  created_at: string;
}

export interface RealtimeSnapshotResponse {
  tenant_id: string;
  role: UserRole;
  channels: WsChannel[];
  synced_at: string;
  tables: SnapshotTableDto[];
  menu_items: SnapshotMenuItemDto[];
  kds_orders: SnapshotOrderDto[];
  ready_orders: SnapshotOrderDto[];
}
