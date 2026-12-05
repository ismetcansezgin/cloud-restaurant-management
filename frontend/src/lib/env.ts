export const ENV = {
  apiBaseUrl:
    import.meta.env.VITE_API_BASE_URL ?? "https://localhost/api/v1",
  wsUrl: import.meta.env.VITE_WS_URL ?? "wss://localhost/ws",
} as const;
