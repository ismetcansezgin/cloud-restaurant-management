import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useReducer,
  useState,
  type ReactNode,
} from "react";
import { useNavigate } from "react-router-dom";
import { useToast } from "@/components/ui";
import {
  ApiClientError,
  refreshAccessToken,
  registerUnauthorizedHandler,
} from "@/lib/apiClient";
import { fetchCurrentUser, loginStaff, logoutStaff } from "@/lib/auth";
import {
  authReducer,
  createInitialAuthState,
  getTokenRefreshDelayMs,
  hasAnyRole,
  type AuthStatus,
} from "@/lib/authState";
import { storage } from "@/lib/storage";
import type {
  AuthUser,
  LoginRequest,
  LoginResponse,
  UserRole,
} from "@/types/api";

export interface AuthContextValue {
  user: AuthUser | null;
  status: AuthStatus;
  isAuthenticated: boolean;
  isInitializing: boolean;
  login: (credentials: LoginRequest) => Promise<LoginResponse>;
  logout: () => Promise<void>;
  refreshProfile: () => Promise<AuthUser | null>;
  refreshSession: () => Promise<string | null>;
  hasRole: (...roles: UserRole[]) => boolean;
}

export const AuthContext = createContext<AuthContextValue | null>(null);

const MAX_TIMEOUT_MS = 2_147_483_647;

/**
 * Global authentication provider synchronizing JWT storage, `/auth/me` bootstrap,
 * proactive token refresh, 401 session expiry redirects, and cross-tab storage updates.
 */
export function AuthProvider({ children }: { children: ReactNode }) {
  const navigate = useNavigate();
  const { showToast } = useToast();
  const [tokenRevision, setTokenRevision] = useState(0);
  const [state, dispatch] = useReducer(authReducer, undefined, () =>
    createInitialAuthState(
      storage.getUser(),
      Boolean(storage.getAccessToken()),
    ),
  );

  useEffect(() => {
    registerUnauthorizedHandler(() => {
      storage.clearSession();
      dispatch({ type: "LOGOUT" });
      showToast({
        title: "Session expired",
        description: "Your session has expired. Please sign in again.",
        variant: "warning",
        durationMs: 5000,
      });
      navigate("/login", { replace: true });
    });
    return () => registerUnauthorizedHandler(null);
  }, [navigate, showToast]);

  useEffect(() => {
    let cancelled = false;

    if (!storage.getAccessToken()) {
      dispatch({ type: "BOOTSTRAP_COMPLETE", user: null });
      return () => {
        cancelled = true;
      };
    }

    void fetchCurrentUser()
      .then((freshUser) => {
        if (!cancelled) {
          dispatch({ type: "BOOTSTRAP_COMPLETE", user: freshUser });
        }
      })
      .catch((error: unknown) => {
        if (cancelled) return;
        if (
          error instanceof ApiClientError &&
          (error.status === 401 || error.status === 403)
        ) {
          storage.clearSession();
          dispatch({ type: "LOGOUT" });
          return;
        }
        const cached = storage.getUser();
        if (!cached) {
          storage.clearSession();
        }
        dispatch({ type: "BOOTSTRAP_COMPLETE", user: cached });
      });

    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    const handleStorageChange = () => {
      const hasToken = Boolean(storage.getAccessToken());
      const storedUser = hasToken ? storage.getUser() : null;
      if (!hasToken || !storedUser) {
        dispatch({ type: "LOGOUT" });
      } else {
        setTokenRevision((prev) => prev + 1);
        dispatch({ type: "BOOTSTRAP_COMPLETE", user: storedUser });
      }
    };

    window.addEventListener("storage", handleStorageChange);
    return () => window.removeEventListener("storage", handleStorageChange);
  }, []);

  const login = useCallback(
    async (credentials: LoginRequest): Promise<LoginResponse> => {
      const response = await loginStaff(credentials);
      setTokenRevision((prev) => prev + 1);
      dispatch({ type: "LOGIN_SUCCESS", user: response.user });
      return response;
    },
    [],
  );

  const logout = useCallback(async (): Promise<void> => {
    await logoutStaff();
    dispatch({ type: "LOGOUT" });
  }, []);

  const refreshProfile = useCallback(async (): Promise<AuthUser | null> => {
    try {
      const freshUser = await fetchCurrentUser();
      dispatch({ type: "PROFILE_UPDATED", user: freshUser });
      return freshUser;
    } catch (error: unknown) {
      if (
        error instanceof ApiClientError &&
        (error.status === 401 || error.status === 403)
      ) {
        storage.clearSession();
        dispatch({ type: "LOGOUT" });
        return null;
      }
      throw error;
    }
  }, []);

  const refreshSession = useCallback(async (): Promise<string | null> => {
    const nextToken = await refreshAccessToken();
    if (nextToken) {
      setTokenRevision((prev) => prev + 1);
      return nextToken;
    }

    storage.clearSession();
    dispatch({ type: "LOGOUT" });
    showToast({
      title: "Session expired",
      description: "Please sign in again to continue.",
      variant: "warning",
      durationMs: 5000,
    });
    navigate("/login", { replace: true });
    return null;
  }, [navigate, showToast]);

  useEffect(() => {
    if (state.status !== "authenticated") {
      return;
    }

    const token = storage.getAccessToken();
    const delayMs = getTokenRefreshDelayMs(token);
    if (delayMs === null) {
      return;
    }

    const timerId = window.setTimeout(() => {
      void refreshSession();
    }, Math.min(delayMs, MAX_TIMEOUT_MS));

    return () => {
      window.clearTimeout(timerId);
    };
  }, [state.status, tokenRevision, refreshSession]);

  const hasRole = useCallback(
    (...roles: UserRole[]): boolean => hasAnyRole(state.user, roles),
    [state.user],
  );

  const value = useMemo<AuthContextValue>(
    () => ({
      user: state.user,
      status: state.status,
      isAuthenticated: state.status === "authenticated" && Boolean(state.user),
      isInitializing: state.status === "initializing",
      login,
      logout,
      refreshProfile,
      refreshSession,
      hasRole,
    }),
    [
      state.user,
      state.status,
      login,
      logout,
      refreshProfile,
      refreshSession,
      hasRole,
    ],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

/**
 * Access the global authentication state and actions inside `<AuthProvider>`.
 */
export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    throw new Error("useAuth must be used within an AuthProvider");
  }
  return ctx;
}
