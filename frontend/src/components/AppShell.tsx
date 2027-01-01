import { useEffect, useState } from "react";
import { NavLink, Outlet, useLocation, useNavigate } from "react-router-dom";
import { Badge, useToast } from "@/components/ui";
import { WsConnectionBadge } from "@/components/WsConnectionBadge";
import { useAuth } from "@/context/AuthContext";
import { ENV } from "@/lib/env";
import {
  getRoleShellConfig,
  getShellNavLinks,
} from "@/lib/realtimeStore";
import { storage, type ThemeMode } from "@/lib/storage";
import { WS_DEBUG_ROUTE } from "@/lib/wsDebugHarness";

interface AppShellLocationState {
  accessDeniedNotice?: string;
}

/**
 * Shared responsive layout shell (`NFR-7`, `NFR-12`) with role-specific navigation,
 * live WebSocket status badge, light/dark toggle, and sign-out feedback.
 */
export function AppShell() {
  const [theme, setTheme] = useState<ThemeMode>(() => storage.getTheme());
  const [isSigningOut, setIsSigningOut] = useState(false);
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);
  const [dismissedNoticeKey, setDismissedNoticeKey] = useState<string | null>(
    null,
  );
  const location = useLocation();
  const navigate = useNavigate();

  const { user: currentUser, logout } = useAuth();
  const { showToast } = useToast();

  const roleConfig = currentUser ? getRoleShellConfig(currentUser.role) : null;
  const navLinks = getShellNavLinks(
    currentUser?.role ?? null,
    ENV.wsDebugEnabled,
    WS_DEBUG_ROUTE,
  );

  const accessDeniedNotice =
    (location.state as AppShellLocationState | null)?.accessDeniedNotice ??
    null;
  const showAccessNotice =
    Boolean(accessDeniedNotice) && dismissedNoticeKey !== location.key;

  useEffect(() => {
    setMobileMenuOpen(false);
  }, [location.pathname]);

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
      showToast({
        title: "Signed out",
        description: "Your session has been closed.",
        variant: "info",
        durationMs: 3000,
      });
      navigate("/login", { replace: true });
    } finally {
      setIsSigningOut(false);
    }
  };

  return (
    <div
      data-role-shell={currentUser?.role ?? "guest"}
      className="min-h-dvh-safe overflow-x-clip bg-surface-base text-ink-primary transition-colors"
    >
      <header className="sticky top-0 z-20 border-b border-line-subtle bg-surface-elevated/90 pt-safe backdrop-blur-md">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-3 px-4 py-3 sm:px-6">
          <div className="flex min-w-0 items-center gap-3">
            <span
              aria-hidden="true"
              className="inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-brand-primary text-brand-contrast shadow-sm"
            >
              <svg
                className="h-5 w-5"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                strokeWidth="1.75"
                strokeLinecap="round"
                strokeLinejoin="round"
              >
                <path d="M12 5a2 2 0 1 0 0 4" />
                <path d="M4 17a8 8 0 0 1 16 0" />
                <path d="M2 17h20" />
                <path d="M5 20h14" />
              </svg>
            </span>
            <div className="min-w-0">
              <div className="flex items-center gap-2">
                <p className="text-sm font-bold tracking-tight leading-tight">
                  {roleConfig
                    ? roleConfig.workspaceTitle
                    : "Bistro Ops"}
                </p>
                {roleConfig && (
                  <Badge variant={roleConfig.badgeVariant} size="sm">
                    {roleConfig.roleLabel}
                  </Badge>
                )}
              </div>
              <p className="text-xs text-ink-secondary">
                {roleConfig
                  ? roleConfig.subtitle
                  : "Hospitality Order & Kitchen Suite"}
              </p>
            </div>
          </div>

          <nav
            aria-label="Primary routes"
            className="hidden flex-wrap items-center gap-1 rounded-xl border border-line-subtle bg-surface-muted/70 p-1 md:flex"
          >
            {navLinks.map((link) => (
              <NavLink
                key={link.to}
                to={link.to}
                className={({ isActive }) =>
                  `rounded-lg px-3 py-1.5 text-xs font-semibold transition-all duration-150 sm:text-sm ${
                    isActive
                      ? "bg-brand-primary text-brand-contrast shadow-sm"
                      : "text-ink-secondary hover:bg-surface-elevated/80 hover:text-ink-primary"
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
                <WsConnectionBadge />
                <span className="hidden rounded-lg border border-line-subtle bg-surface-muted/80 px-2.5 py-1.5 text-xs text-ink-secondary lg:inline-block">
                  <strong className="font-semibold text-ink-primary">
                    {currentUser.full_name}
                  </strong>{" "}
                  · {currentUser.tenant_name}
                </span>
                <button
                  type="button"
                  onClick={handleSignOut}
                  disabled={isSigningOut}
                  className="min-h-[36px] rounded-lg border border-line-subtle bg-surface-elevated px-3 py-1.5 text-xs font-semibold text-ink-primary transition-colors duration-150 hover:bg-surface-muted disabled:opacity-60"
                >
                  {isSigningOut ? "Signing out..." : "Sign Out"}
                </button>
              </>
            )}

            <button
              type="button"
              onClick={toggleTheme}
              className="inline-flex min-h-[36px] items-center gap-1.5 rounded-lg border border-line-subtle bg-surface-muted px-3 py-1.5 text-xs font-semibold text-ink-primary transition-colors duration-150 hover:bg-surface-elevated"
              aria-label="Toggle color theme"
            >
              {theme === "dark" ? (
                <svg
                  aria-hidden="true"
                  className="h-3.5 w-3.5"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="1.75"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                >
                  <circle cx="12" cy="12" r="4" />
                  <path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41" />
                </svg>
              ) : (
                <svg
                  aria-hidden="true"
                  className="h-3.5 w-3.5"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="1.75"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                >
                  <path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z" />
                </svg>
              )}
              <span>{theme === "dark" ? "Light Mode" : "Dark Mode"}</span>
            </button>

            <button
              type="button"
              onClick={() => setMobileMenuOpen((prev) => !prev)}
              aria-expanded={mobileMenuOpen}
              aria-label="Toggle navigation menu"
              className="min-h-[36px] rounded-md border border-line-subtle bg-surface-elevated px-2.5 py-1.5 text-xs font-medium text-ink-primary hover:bg-surface-muted md:hidden"
            >
              {mobileMenuOpen ? "Close" : "Menu"}
            </button>
          </div>
        </div>

        {mobileMenuOpen && (
          <div className="border-t border-line-subtle bg-surface-elevated px-4 py-3 md:hidden">
            {currentUser && (
              <p className="mb-2 text-xs text-ink-secondary">
                <strong className="text-ink-primary">
                  {currentUser.full_name}
                </strong>{" "}
                · {currentUser.role} · {currentUser.tenant_name}
              </p>
            )}
            <nav
              aria-label="Mobile routes"
              className="flex flex-wrap items-center gap-1.5"
            >
              {navLinks.map((link) => (
                <NavLink
                  key={link.to}
                  to={link.to}
                  className={({ isActive }) =>
                    `min-h-[36px] rounded-md px-2.5 py-1.5 text-xs font-medium transition-colors inline-flex items-center ${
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
          </div>
        )}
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
