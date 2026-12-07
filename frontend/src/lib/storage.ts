import type { AuthUser } from "@/types/api";

const KEYS = {
  accessToken: "crm_access_token",
  refreshToken: "crm_refresh_token",
  user: "crm_user",
  theme: "crm_theme",
} as const;

export type ThemeMode = "light" | "dark";

export const storage = {
  getAccessToken(): string | null {
    return window.localStorage.getItem(KEYS.accessToken);
  },

  getRefreshToken(): string | null {
    return window.localStorage.getItem(KEYS.refreshToken);
  },

  setTokens(accessToken: string, refreshToken: string): void {
    window.localStorage.setItem(KEYS.accessToken, accessToken);
    window.localStorage.setItem(KEYS.refreshToken, refreshToken);
  },

  getUser(): AuthUser | null {
    const raw = window.localStorage.getItem(KEYS.user);
    if (!raw) return null;
    try {
      return JSON.parse(raw) as AuthUser;
    } catch {
      return null;
    }
  },

  setUser(user: AuthUser): void {
    window.localStorage.setItem(KEYS.user, JSON.stringify(user));
  },

  clearSession(): void {
    window.localStorage.removeItem(KEYS.accessToken);
    window.localStorage.removeItem(KEYS.refreshToken);
    window.localStorage.removeItem(KEYS.user);
  },

  getTheme(): ThemeMode {
    const saved = window.localStorage.getItem(KEYS.theme);
    if (saved === "dark" || saved === "light") return saved;
    return window.matchMedia?.("(prefers-color-scheme: dark)").matches
      ? "dark"
      : "light";
  },

  setTheme(mode: ThemeMode): void {
    window.localStorage.setItem(KEYS.theme, mode);
  },
};
