import { useEffect, useState } from "react";
import { Outlet } from "react-router-dom";
import { storage, type ThemeMode } from "@/lib/storage";

/**
 * Clean mobile-first customer layout for `/qr/:token` without staff navigation links.
 */
export function QrShell() {
  const [theme, setTheme] = useState<ThemeMode>(() => storage.getTheme());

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

  return (
    <div className="min-h-dvh-safe overflow-x-clip bg-surface-base text-ink-primary transition-colors">
      <header className="sticky top-0 z-20 border-b border-line-subtle bg-surface-elevated/95 pt-safe backdrop-blur">
        <div className="mx-auto flex max-w-2xl items-center justify-between gap-3 px-4 py-3">
          <div className="flex min-w-0 items-center gap-2.5">
            <span className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-brand-primary text-sm font-bold text-brand-contrast">
              CR
            </span>
            <div className="min-w-0">
              <p className="text-sm font-semibold leading-tight">
                Table QR Menu
              </p>
              <p className="text-xs text-ink-secondary">
                Self-Service Ordering
              </p>
            </div>
          </div>

          <button
            type="button"
            onClick={toggleTheme}
            className="min-h-[36px] shrink-0 rounded-md border border-line-subtle bg-surface-muted px-3 py-1.5 text-xs font-medium text-ink-primary hover:opacity-90"
            aria-label="Toggle color theme"
          >
            {theme === "dark" ? "Light Mode" : "Dark Mode"}
          </button>
        </div>
      </header>

      <main className="mx-auto max-w-2xl px-4 py-5">
        <Outlet />
      </main>
    </div>
  );
}
