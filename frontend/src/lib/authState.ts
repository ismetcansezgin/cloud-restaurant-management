import type { AuthUser, UserRole } from "../types/api";

export type AuthStatus = "initializing" | "authenticated" | "unauthenticated";

export interface AuthState {
  status: AuthStatus;
  user: AuthUser | null;
}

export type AuthAction =
  | { type: "BOOTSTRAP_COMPLETE"; user: AuthUser | null }
  | { type: "LOGIN_SUCCESS"; user: AuthUser }
  | { type: "PROFILE_UPDATED"; user: AuthUser }
  | { type: "LOGOUT" };

export type ProtectedRouteDecision =
  | { decision: "loading" }
  | { decision: "redirect_login"; from: string }
  | { decision: "redirect_home"; target: string; notice: string }
  | { decision: "allow" };

const ROLE_HOME_MAP: Record<UserRole, string> = {
  waiter: "/waiter",
  chef: "/kds",
  cashier: "/cashier",
  manager: "/manager",
};

/**
 * Derive initial AuthContext state synchronously from persisted storage.
 */
export function createInitialAuthState(
  cachedUser: AuthUser | null,
  hasAccessToken: boolean,
): AuthState {
  if (hasAccessToken) {
    return { status: "initializing", user: cachedUser };
  }
  return { status: "unauthenticated", user: null };
}

/**
 * Pure state transition reducer for AuthContext session lifecycle.
 */
export function authReducer(
  _state: AuthState,
  action: AuthAction,
): AuthState {
  switch (action.type) {
    case "BOOTSTRAP_COMPLETE":
      return action.user
        ? { status: "authenticated", user: action.user }
        : { status: "unauthenticated", user: null };
    case "LOGIN_SUCCESS":
    case "PROFILE_UPDATED":
      return { status: "authenticated", user: action.user };
    case "LOGOUT":
      return { status: "unauthenticated", user: null };
  }
}

/**
 * Return true when `user` holds at least one role in `allowedRoles`.
 */
export function hasAnyRole(
  user: AuthUser | null,
  allowedRoles: readonly UserRole[],
): boolean {
  if (!user) return false;
  return allowedRoles.includes(user.role);
}

/**
 * Evaluate route guard outcome from current auth state, allowed roles, and pathname.
 */
export function evaluateProtectedRoute(
  state: AuthState,
  allowedRoles: readonly UserRole[],
  pathname: string,
): ProtectedRouteDecision {
  if (state.status === "initializing" && !state.user) {
    return { decision: "loading" };
  }

  if (!state.user || state.status === "unauthenticated") {
    return { decision: "redirect_login", from: pathname };
  }

  if (!allowedRoles.includes(state.user.role)) {
    const target = ROLE_HOME_MAP[state.user.role];
    return {
      decision: "redirect_home",
      target,
      notice: `Redirected to ${target}: role "${state.user.role}" cannot access ${pathname}.`,
    };
  }

  return { decision: "allow" };
}

function decodeBase64Url(segment: string): string | null {
  const padded = segment.replace(/-/g, "+").replace(/_/g, "/");
  const padLen = (4 - (padded.length % 4)) % 4;
  const normalized = padded + "=".repeat(padLen);

  try {
    if (typeof globalThis.atob === "function") {
      return globalThis.atob(normalized);
    }
    const maybeBuffer = (
      globalThis as {
        Buffer?: { from(input: string, encoding: string): { toString(enc: string): string } };
      }
    ).Buffer;
    if (maybeBuffer) {
      return maybeBuffer.from(normalized, "base64").toString("utf8");
    }
    return null;
  } catch {
    return null;
  }
}

/**
 * Decode a JWT's `exp` claim into epoch milliseconds, or return `null` when missing/invalid.
 */
export function parseJwtExpirationMs(
  token: string | null | undefined,
): number | null {
  if (!token) return null;
  const parts = token.split(".");
  if (parts.length !== 3 || !parts[1]) return null;

  const decoded = decodeBase64Url(parts[1]);
  if (!decoded) return null;

  try {
    const payload = JSON.parse(decoded) as { exp?: unknown };
    if (
      typeof payload.exp === "number" &&
      Number.isFinite(payload.exp) &&
      payload.exp > 0
    ) {
      return payload.exp * 1000;
    }
    return null;
  } catch {
    return null;
  }
}

/**
 * Compute milliseconds until proactive JWT refresh (`skewMs` before `exp`), or `null` if undecodable.
 */
export function getTokenRefreshDelayMs(
  token: string | null | undefined,
  nowMs = Date.now(),
  skewMs = 60_000,
): number | null {
  const expMs = parseJwtExpirationMs(token);
  if (expMs === null) return null;
  return Math.max(0, expMs - nowMs - Math.max(0, skewMs));
}
