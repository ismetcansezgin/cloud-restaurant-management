import { useEffect, useState } from "react";
import { NavLink, Outlet, useLocation, useNavigate } from "react-router-dom";
import { getAuthenticatedUser, logoutStaff } from "@/lib/auth";
import { storage, type ThemeMode } from "@/lib/storage";

const NAV_LINKS = [
  { to: "/login", label: "Login" },
  { to: "/waiter", label: "Waiter" },
  { to: "/kds", label: "KDS" },
  { to: "/qr/demo-token", label: "QR Menu" },
  { to: "/cashier", label: "Cashier" },
  { to: "/manager", label: "Manager" },
] as const;

/**
 * Shared responsive layout shell with light/dark contrast toggle and route navigation.
 */
export function AppShell() {
  const [theme, setTheme] = useState<ThemeMode>(() => storage.getTheme());
  const [isSigningOut, setIsSigningOut] = useState(false);
  const navigate = useNavigate();

  // Subscribe to route transitions so header session reflects login/logout changes.
  useLocation();
  const currentUser = getAuthenticatedUser();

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
      await logoutStaff();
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
            {NAV_LINKS.map((link) => (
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
        <Outlet />
      </main>
    </div>
  );
}
