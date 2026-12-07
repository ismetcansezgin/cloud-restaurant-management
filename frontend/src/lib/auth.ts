import { ApiClientError, apiClient } from "@/lib/apiClient";
import { ROLE_HOME_ROUTES } from "@/lib/routeAccess";
import { storage } from "@/lib/storage";
import type {
  AuthUser,
  LoginRequest,
  LoginResponse,
  UserRole,
} from "@/types/api";

export interface TenantOption {
  slug: string;
  name: string;
}

export const TENANT_PRESETS: readonly TenantOption[] = [
  { slug: "bistro-istanbul", name: "Bistro Istanbul" },
  { slug: "aegean-kitchen", name: "Aegean Kitchen" },
] as const;

export interface LoginFieldErrors {
  tenant_slug?: string;
  email?: string;
  password?: string;
}

export interface AuthGatewayHealth {
  ok: boolean;
  service?: string;
  detail?: string;
}

const SLUG_PATTERN = /^[a-z0-9]+(?:-[a-z0-9]+)*$/;
const EMAIL_PATTERN = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

/**
 * Normalize a restaurant tenant slug before validation or API submission.
 */
export function normalizeTenantSlug(value: string): string {
  return value.trim().toLowerCase();
}

/**
 * Validate login form inputs against restaurant slug, email, and password rules.
 */
export function validateLoginForm(values: LoginRequest): LoginFieldErrors {
  const errors: LoginFieldErrors = {};
  const slug = normalizeTenantSlug(values.tenant_slug);
  const email = values.email.trim();

  if (!slug) {
    errors.tenant_slug = "Restaurant code is required.";
  } else if (!SLUG_PATTERN.test(slug)) {
    errors.tenant_slug =
      "Use lowercase letters, numbers, and hyphens (e.g. bistro-istanbul).";
  }

  if (!email) {
    errors.email = "Email address is required.";
  } else if (!EMAIL_PATTERN.test(email)) {
    errors.email = "Enter a valid email address.";
  }

  if (!values.password) {
    errors.password = "Password is required.";
  }

  return errors;
}

/**
 * Return the default landing route for an authenticated staff role.
 */
export function getRoleHomeRoute(role: UserRole): string {
  return ROLE_HOME_ROUTES[role];
}

/**
 * Return the stored user only when an active access token is also present.
 */
export function getAuthenticatedUser(): AuthUser | null {
  const token = storage.getAccessToken();
  if (!token) return null;
  return storage.getUser();
}

/**
 * Probe `GET /api/v1/auth/healthz` through the Nginx TLS gateway without throwing.
 */
export async function checkAuthGatewayHealth(): Promise<AuthGatewayHealth> {
  try {
    const { data } = await apiClient.get<{ status?: string; service?: string }>(
      "/auth/healthz",
      { timeout: 5_000 },
    );
    if (data.status === "ok") {
      return { ok: true, service: data.service ?? "auth-service" };
    }
    return { ok: false, detail: "Auth gateway returned unexpected status." };
  } catch (error: unknown) {
    if (error instanceof ApiClientError) {
      return { ok: false, detail: error.detail };
    }
    return { ok: false, detail: "Auth gateway unreachable." };
  }
}

/**
 * Fetch the authenticated user profile from `GET /api/v1/auth/me` and refresh storage.
 */
export async function fetchCurrentUser(): Promise<AuthUser> {
  const { data } = await apiClient.get<AuthUser>("/auth/me");
  storage.setUser(data);
  return data;
}

/**
 * Authenticate staff credentials against `POST /api/v1/auth/login` and persist session.
 */
export async function loginStaff(
  credentials: LoginRequest,
): Promise<LoginResponse> {
  const payload: LoginRequest = {
    tenant_slug: normalizeTenantSlug(credentials.tenant_slug),
    email: credentials.email.trim().toLowerCase(),
    password: credentials.password,
  };
  const { data } = await apiClient.post<LoginResponse>("/auth/login", payload);
  storage.setTokens(data.access_token, data.refresh_token);
  storage.setUser(data.user);
  return data;
}

/**
 * Revoke the active session on the backend (best-effort) and clear local storage.
 */
export async function logoutStaff(): Promise<void> {
  const refreshToken = storage.getRefreshToken();
  try {
    await apiClient.post(
      "/auth/logout",
      refreshToken ? { refresh_token: refreshToken } : {},
    );
  } catch {
    // Always clear local session even if token is already expired or backend is offline.
  } finally {
    storage.clearSession();
  }
}

/**
 * Format login errors (401, 429, network/TLS, or unexpected errors) into user-facing text.
 */
export function formatLoginError(error: unknown): string {
  if (error instanceof ApiClientError) {
    if (error.status === 0) {
      return "Unable to reach authentication service over Nginx TLS (https://localhost). Verify the Docker Compose stack is running and trust the local self-signed certificate in your browser.";
    }
    if (error.detail) {
      return error.detail;
    }
  }
  return "Sign-in failed. Please try again.";
}
