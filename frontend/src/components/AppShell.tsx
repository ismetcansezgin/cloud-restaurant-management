import { useEffect, useState } from "react";
import { NavLink, Outlet, useLocation, useNavigate } from "react-router-dom";
import { useAuth } from "@/context/AuthContext";
import { ENV } from "@/lib/env";
import {
  getAllowedStaffRoutes,
  type StaffRoutePath,
} from "@/lib/routeAccess";
import { storage, type ThemeMode } from "@/lib/storage";
import { WS_DEBUG_ROUTE } from "@/lib/wsDebugHarness";

interface AppShellLocationState {
  accessDeniedNotice?: string;
}

const ROUTE_LABELS: Record<StaffRoutePath, string> = {
  "/waiter": "Waiter",
  "/kds": "KDS",
  "/cashier": "Cashier",
  "/manager": "Manager",
};

const QR_DEMO_LINK = { to: "/qr/demo-token", label: "QR Menu" } as const;

/**
 * Shared responsive layout shell with light/dark contrast toggle and role-aware navigation.
 */
export function AppShell() {
  const [theme, setTheme] = useState<ThemeMode>(() => storage.getTheme());
  const [isSigningOut, setIsSigningOut] = useState(false);
  const [dismissedNoticeKey, setDismissedNoticeKey] = useState<string | null>(
    null,
  );
  const location = useLocation();
  const navigate = useNavigate();

  const { user: currentUser, logout } = useAuth();
  const accessDeniedNotice =
    (location.state as AppShellLocationState | null)?.accessDeniedNotice ??
    null;
  const showAccessNotice =
    Boolean(accessDeniedNotice) && dismissedNoticeKey !== location.key;

  const navLinks = currentUser
    ? [
        ...getAllowedStaffRoutes(currentUser.role).map((route) => ({
          to: route,
          label: ROUTE_LABELS[route],
        })),
        QR_DEMO_LINK,
        ...(ENV.wsDebugEnabled
          ? [{ to: WS_DEBUG_ROUTE, label: "WS Debug" }]
          : []),
      ]
    : [{ to: "/login", label: "Login" }, QR_DEMO_LINK];

  useEffect(() => {
    const root = document.documentElement;
    if (theme === "dark") {
      root.classList.add("dark");
    } else {
      root.classList.remove("dark");
    }
    storage.setTheme(theme);
  }, [theme]);

  const toggleTheme = () => {
    setTheme((prev) => (prev === "dark" ? "light" : "dark"));
  };

  const handleSignOut = async () => {
    setIsSigningOut(true);
    try {
      await logout();
      navigate("/login", { replace: true });
    } finally {
      setIsSigningOut(false);
    }
  };

  return (
    <div className="min-h-screen bg-surface-base text-ink-primary transition-colors">
      <header className="sticky top-0 z-20 border-b border-line-subtle bg-surface-elevated/95 backdrop-blur">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-3 px-4 py-3 sm:px-6">
          <div className="flex items-center gap-2.5">
            <span className="inline-flex h-8 w-8 items-center justify-center rounded-lg bg-brand-primary text-sm font-bold text-brand-contrast">
              CR
            </span>
            <div>
              <p className="text-sm font-semibold leading-tight">
                Cloud Restaurant SaaS
              </p>
              <p className="text-xs text-ink-secondary">
                Multi-Tenant Order &amp; KDS
              </p>
            </div>
          </div>

          <nav
            aria-label="Primary routes"
            className="flex flex-wrap items-center gap-1.5"
          >
            {navLinks.map((link) => (
              <NavLink
                key={link.to}
                to={link.to}
                className={({ isActive }) =>
                  `rounded-md px-2.5 py-1.5 text-xs font-medium transition-colors sm:text-sm ${
                    isActive
                      ? "bg-brand-primary text-brand-contrast"
                      : "text-ink-secondary hover:bg-surface-muted hover:text-ink-primary"
                  }`
                }
              >
                {link.label}
              </NavLink>
            ))}
          </nav>

          <div className="flex flex-wrap items-center gap-2">
            {currentUser && (
              <>
                <span className="rounded-md border border-line-subtle bg-surface-muted px-2.5 py-1 text-xs text-ink-secondary">
                  <strong className="text-ink-primary">
                    {currentUser.full_name}
                  </strong>{" "}
                  · {currentUser.role} · {currentUser.tenant_name}
                </span>
                <button
                  type="button"
                  onClick={handleSignOut}
                  disabled={isSigningOut}
                  className="rounded-md border border-line-subtle bg-surface-elevated px-2.5 py-1.5 text-xs font-medium text-ink-primary hover:bg-surface-muted disabled:opacity-60"
                >
                  {isSigningOut ? "Signing out..." : "Sign Out"}
                </button>
              </>
            )}

            <button
              type="button"
              onClick={toggleTheme}
              className="rounded-md border border-line-subtle bg-surface-muted px-3 py-1.5 text-xs font-medium text-ink-primary hover:opacity-90"
              aria-label="Toggle color theme"
            >
              {theme === "dark" ? "Light Mode" : "Dark Mode"}
            </button>
          </div>
        </div>
      </header>

      <main className="mx-auto max-w-7xl px-4 py-6 sm:px-6">
        {showAccessNotice && accessDeniedNotice && (
          <div
            role="status"
            className="mb-4 flex items-center justify-between gap-3 rounded-lg border border-amber-300 bg-amber-50 px-4 py-2.5 text-xs font-medium text-amber-900 dark:border-amber-700/80 dark:bg-amber-950/60 dark:text-amber-200"
          >
            <span>{accessDeniedNotice}</span>
            <button
              type="button"
              onClick={() => setDismissedNoticeKey(location.key)}
              className="rounded px-2 py-0.5 text-xs font-semibold hover:bg-amber-200/50 dark:hover:bg-amber-800/50"
              aria-label="Dismiss notice"
            >
              Dismiss
            </button>
          </div>
        )}
        <Outlet />
      </main>
    </div>
  );
}
