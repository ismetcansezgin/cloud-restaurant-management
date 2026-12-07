import type { Config } from "tailwindcss";

const config: Config = {
  darkMode: "class",
  content: ["./index.html", "./src/**/*.{ts,tsx}"],
  theme: {
    extend: {
      colors: {
        surface: {
          base: "rgb(var(--color-surface-base) / <alpha-value>)",
          elevated: "rgb(var(--color-surface-elevated) / <alpha-value>)",
          muted: "rgb(var(--color-surface-muted) / <alpha-value>)",
        },
        ink: {
          primary: "rgb(var(--color-ink-primary) / <alpha-value>)",
          secondary: "rgb(var(--color-ink-secondary) / <alpha-value>)",
        },
        line: {
          subtle: "rgb(var(--color-line-subtle) / <alpha-value>)",
        },
        brand: {
          primary: "rgb(var(--color-brand-primary) / <alpha-value>)",
          contrast: "rgb(var(--color-brand-contrast) / <alpha-value>)",
        },
        table: {
          emptyBg: "rgb(var(--color-table-empty-bg) / <alpha-value>)",
          emptyFg: "rgb(var(--color-table-empty-fg) / <alpha-value>)",
          emptyBorder: "rgb(var(--color-table-empty-border) / <alpha-value>)",
          occupiedBg: "rgb(var(--color-table-occupied-bg) / <alpha-value>)",
          occupiedFg: "rgb(var(--color-table-occupied-fg) / <alpha-value>)",
          occupiedBorder: "rgb(var(--color-table-occupied-border) / <alpha-value>)",
          awaitingBg: "rgb(var(--color-table-awaiting-bg) / <alpha-value>)",
          awaitingFg: "rgb(var(--color-table-awaiting-fg) / <alpha-value>)",
          awaitingBorder: "rgb(var(--color-table-awaiting-border) / <alpha-value>)",
        },
      },
    },
  },
  plugins: [],
};

export default config;
