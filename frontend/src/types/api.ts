export type UserRole = "waiter" | "chef" | "cashier" | "manager";

export type TableStatus = "empty" | "occupied" | "awaiting_order";

export type OrderStatus =
  | "pending"
  | "preparing"
  | "ready"
  | "delivered"
  | "cancelled"
  | "paid";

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

export interface RefreshResponse {
  access_token: string;
  refresh_token: string;
  token_type: "bearer";
  expires_in: number;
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

export const ROLE_HOME_ROUTE: Record<UserRole, string> = {
  waiter: "/waiter",
  chef: "/kds",
  cashier: "/cashier",
  manager: "/manager",
};
