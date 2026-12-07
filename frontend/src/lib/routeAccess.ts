import type { UserRole } from "../types/api";

export type StaffRoutePath = "/waiter" | "/kds" | "/cashier" | "/manager";

export const STAFF_ROUTE_ROLES: Record<StaffRoutePath, readonly UserRole[]> = {
  "/waiter": ["waiter", "manager"],
  "/kds": ["chef", "manager"],
  "/cashier": ["cashier", "manager"],
  "/manager": ["manager"],
};

export const ROLE_HOME_ROUTES: Record<UserRole, StaffRoutePath> = {
  waiter: "/waiter",
  chef: "/kds",
  cashier: "/cashier",
  manager: "/manager",
};

const STAFF_ROUTE_ORDER: readonly StaffRoutePath[] = [
  "/waiter",
  "/kds",
  "/cashier",
  "/manager",
];

function matchStaffRoute(pathname: string): StaffRoutePath | null {
  const normalized = pathname.split("?")[0]?.split("#")[0]?.trim() ?? "";
  for (const route of STAFF_ROUTE_ORDER) {
    if (normalized === route || normalized.startsWith(`${route}/`)) {
      return route;
    }
  }
  return null;
}

/**
 * Return true only when `pathname` maps to a known staff portal route
 * authorized for `role`.
 */
export function canRoleAccessRoute(role: UserRole, pathname: string): boolean {
  const matched = matchStaffRoute(pathname);
  if (!matched) return false;
  return STAFF_ROUTE_ROLES[matched].includes(role);
}

/**
 * Resolve post-login destination, preserving deep links authorized for `role`
 * and falling back to the role's default landing route otherwise.
 */
export function resolvePostLoginRedirect(
  role: UserRole,
  requestedPath?: string | null,
): string {
  if (requestedPath && canRoleAccessRoute(role, requestedPath)) {
    return requestedPath;
  }
  return ROLE_HOME_ROUTES[role];
}

/**
 * Return all staff portal routes accessible by `role` in canonical order.
 */
export function getAllowedStaffRoutes(
  role: UserRole,
): readonly StaffRoutePath[] {
  return STAFF_ROUTE_ORDER.filter((route) =>
    STAFF_ROUTE_ROLES[route].includes(role),
  );
}
