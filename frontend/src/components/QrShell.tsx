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
      <header className="sticky top-0 z-20 border-b border-line-subtle bg-surface-elevated/90 pt-safe backdrop-blur-md">
        <div className="mx-auto flex max-w-2xl items-center justify-between gap-3 px-4 py-3">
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
              <p className="text-sm font-bold tracking-tight leading-tight">
                Digital Table Menu
              </p>
              <p className="text-xs text-ink-secondary">
                Order directly to kitchen
              </p>
            </div>
          </div>

          <button
            type="button"
            onClick={toggleTheme}
            className="inline-flex min-h-[36px] shrink-0 items-center gap-1.5 rounded-lg border border-line-subtle bg-surface-muted px-3 py-1.5 text-xs font-semibold text-ink-primary transition-colors duration-150 hover:bg-surface-elevated"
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
        </div>
      </header>

      <main className="mx-auto max-w-2xl px-4 py-5">
        <Outlet />
      </main>
    </div>
  );
}
