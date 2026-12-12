/// <reference types="vite/client" />

interface ImportMetaEnv {
  readonly VITE_API_BASE_URL?: string;
  readonly VITE_WS_URL?: string;
  readonly VITE_ENABLE_WS_DEBUG?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
