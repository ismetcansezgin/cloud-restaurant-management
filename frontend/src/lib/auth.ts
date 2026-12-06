import { ApiClientError, apiClient } from "@/lib/apiClient";
import { storage } from "@/lib/storage";
import {
  ROLE_HOME_ROUTE,
  type AuthUser,
  type LoginRequest,
  type LoginResponse,
  type UserRole,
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
  return ROLE_HOME_ROUTE[role];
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
 * Format login errors (401, 429, network, or unexpected errors) into user-facing text.
 */
export function formatLoginError(error: unknown): string {
  if (error instanceof ApiClientError) {
    if (error.status === 0) {
      return "Unable to reach authentication service. Check that the backend stack is running.";
    }
    if (error.detail) {
      return error.detail;
    }
  }
  return "Sign-in failed. Please try again.";
}
