function resolveDefaultApiBaseUrl(): string {
  const configured = import.meta.env.VITE_API_BASE_URL;
  if (configured) return configured;

  if (typeof window !== "undefined" && window.location.protocol === "https:") {
    return `${window.location.origin}/api/v1`;
  }

  return "https://localhost/api/v1";
}

function resolveDefaultWsUrl(): string {
  const configured = import.meta.env.VITE_WS_URL;
  if (configured) return configured;

  if (typeof window !== "undefined" && window.location.protocol === "https:") {
    return `wss://${window.location.host}/ws`;
  }

  return "wss://localhost/ws";
}

function resolveWsDebugEnabled(): boolean {
  const flag = import.meta.env.VITE_ENABLE_WS_DEBUG;
  if (flag === "true") return true;
  if (flag === "false") return false;
  return Boolean(import.meta.env.DEV);
}

export const ENV = {
  apiBaseUrl: resolveDefaultApiBaseUrl(),
  wsUrl: resolveDefaultWsUrl(),
  wsDebugEnabled: resolveWsDebugEnabled(),
} as const;
