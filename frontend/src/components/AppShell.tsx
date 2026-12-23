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
      <header className="sticky top-0 z-20 border-b border-line-subtle bg-surface-elevated/95 pt-safe backdrop-blur-sm">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-3 px-4 py-3 sm:px-6">
          <div className="flex min-w-0 items-center gap-2.5">
            <span className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-brand-primary text-sm font-bold text-brand-contrast">
              CR
            </span>
            <div className="min-w-0">
              <div className="flex items-center gap-2">
                <p className="text-sm font-semibold leading-tight">
                  {roleConfig
                    ? roleConfig.workspaceTitle
                    : "Cloud Restaurant SaaS"}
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
                  : "Multi-Tenant Order & KDS"}
              </p>
            </div>
          </div>

          <nav
            aria-label="Primary routes"
            className="hidden flex-wrap items-center gap-1.5 md:flex"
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
                <WsConnectionBadge />
                <span className="hidden rounded-md border border-line-subtle bg-surface-muted px-2.5 py-1 text-xs text-ink-secondary lg:inline-block">
                  <strong className="text-ink-primary">
                    {currentUser.full_name}
                  </strong>{" "}
                  · {currentUser.role} · {currentUser.tenant_name}
                </span>
                <button
                  type="button"
                  onClick={handleSignOut}
                  disabled={isSigningOut}
                  className="min-h-[36px] rounded-md border border-line-subtle bg-surface-elevated px-2.5 py-1.5 text-xs font-medium text-ink-primary hover:bg-surface-muted disabled:opacity-60"
                >
                  {isSigningOut ? "Signing out..." : "Sign Out"}
                </button>
              </>
            )}

            <button
              type="button"
              onClick={toggleTheme}
              className="min-h-[36px] rounded-md border border-line-subtle bg-surface-muted px-3 py-1.5 text-xs font-medium text-ink-primary hover:opacity-90"
              aria-label="Toggle color theme"
            >
              {theme === "dark" ? "Light Mode" : "Dark Mode"}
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
