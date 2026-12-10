import type { ReactNode } from "react";
import { Navigate, Outlet, useLocation } from "react-router-dom";
import { LoadingState } from "@/components/ui";
import { useAuth } from "@/context/AuthContext";
import { evaluateProtectedRoute } from "@/lib/authState";
import type { UserRole } from "@/types/api";

export interface ProtectedRouteProps {
  allowedRoles: readonly UserRole[];
  children?: ReactNode;
}

/**
 * Enforces staff authentication and role-based route access (`FR-8`) via `AuthContext`.
 */
export function ProtectedRoute({
  allowedRoles,
  children,
}: ProtectedRouteProps) {
  const location = useLocation();
  const { status, user } = useAuth();

  const guard = evaluateProtectedRoute(
    { status, user },
    allowedRoles,
    location.pathname,
  );

  switch (guard.decision) {
    case "loading":
      return <LoadingState label="Verifying your session..." />;
    case "redirect_login":
      return (
        <Navigate
          to="/login"
          replace
          state={{ from: guard.from }}
        />
      );
    case "redirect_home":
      return (
        <Navigate
          to={guard.target}
          replace
          state={{ accessDeniedNotice: guard.notice }}
        />
      );
    case "allow":
      return <>{children ?? <Outlet />}</>;
  }
}
