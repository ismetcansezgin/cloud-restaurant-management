import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useReducer,
  type ReactNode,
} from "react";
import { useNavigate } from "react-router-dom";
import { ApiClientError, registerUnauthorizedHandler } from "@/lib/apiClient";
import { fetchCurrentUser, loginStaff, logoutStaff } from "@/lib/auth";
import {
  authReducer,
  createInitialAuthState,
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
  hasRole: (...roles: UserRole[]) => boolean;
}

export const AuthContext = createContext<AuthContextValue | null>(null);

/**
 * Global authentication provider synchronizing JWT storage, `/auth/me` bootstrap,
 * 401 session expiry redirects, and cross-tab storage updates.
 */
export function AuthProvider({ children }: { children: ReactNode }) {
  const navigate = useNavigate();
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
      navigate("/login", { replace: true });
    });
    return () => registerUnauthorizedHandler(null);
  }, [navigate]);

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
        dispatch({ type: "BOOTSTRAP_COMPLETE", user: storedUser });
      }
    };

    window.addEventListener("storage", handleStorageChange);
    return () => window.removeEventListener("storage", handleStorageChange);
  }, []);

  const login = useCallback(
    async (credentials: LoginRequest): Promise<LoginResponse> => {
      const response = await loginStaff(credentials);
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
      hasRole,
    }),
    [state.user, state.status, login, logout, refreshProfile, hasRole],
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
