export type StaffRole = "waiter" | "chef" | "cashier" | "manager";

export interface SeededAccount {
  role: StaffRole;
  email: string;
  homeRoute: "/waiter" | "/kds" | "/cashier" | "/manager";
}

export const E2E_BASE_URL = (
  process.env.E2E_BASE_URL ||
  process.env.LIVE_TLS_BASE_URL ||
  "https://localhost"
).replace(/\/+$/, "");

export const E2E_LIVE_STACK_ENABLED =
  process.env.E2E_LIVE_STACK === "true" ||
  Boolean(process.env.LIVE_TLS_BASE_URL?.trim());

export const E2E_DEFAULT_TENANT_SLUG =
  process.env.E2E_TENANT_SLUG || "bistro-istanbul";

export const E2E_SECONDARY_TENANT_SLUG =
  process.env.E2E_SECONDARY_TENANT_SLUG || "aegean-kitchen";

export const E2E_DEFAULT_PASSWORD =
  process.env.SEED_DEFAULT_PASSWORD || "DemoPass123!";

export const E2E_SEEDED_ACCOUNTS: Record<StaffRole, SeededAccount> = {
  waiter: {
    role: "waiter",
    email: "waiter@bistro.local",
    homeRoute: "/waiter",
  },
  chef: {
    role: "chef",
    email: "chef@bistro.local",
    homeRoute: "/kds",
  },
  cashier: {
    role: "cashier",
    email: "cashier@bistro.local",
    homeRoute: "/cashier",
  },
  manager: {
    role: "manager",
    email: "manager@bistro.local",
    homeRoute: "/manager",
  },
};

export const E2E_PORTAL_ROUTES = [
  "/login",
  "/waiter",
  "/kds",
  "/qr/demo-token",
  "/cashier",
  "/manager",
] as const;
