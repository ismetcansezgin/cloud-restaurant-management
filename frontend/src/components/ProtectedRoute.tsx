import type { ReactNode } from "react";
import { Navigate, useLocation } from "react-router-dom";
import { getAuthenticatedUser, getRoleHomeRoute } from "@/lib/auth";
import type { UserRole } from "@/types/api";

interface ProtectedRouteProps {
  allowedRoles: readonly UserRole[];
  children: ReactNode;
}

/**
 * Enforces staff authentication and role-based route access (`FR-8`).
 */
export function ProtectedRoute({
  allowedRoles,
  children,
}: ProtectedRouteProps) {
  const location = useLocation();
  const user = getAuthenticatedUser();

  if (!user) {
    return <Navigate to="/login" replace state={{ from: location.pathname }} />;
  }

  if (!allowedRoles.includes(user.role)) {
    const homeRoute = getRoleHomeRoute(user.role);
    return (
      <Navigate
        to={homeRoute}
        replace
        state={{
          accessDeniedNotice: `Redirected to ${homeRoute}: role "${user.role}" cannot access ${location.pathname}.`,
        }}
      />
    );
  }

  return <>{children}</>;
}
