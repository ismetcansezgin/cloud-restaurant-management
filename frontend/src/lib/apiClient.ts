import axios, {
  AxiosError,
  type AxiosInstance,
  type InternalAxiosRequestConfig,
} from "axios";
import { ENV } from "@/lib/env";
import { storage } from "@/lib/storage";
import type { ApiErrorPayload, RefreshResponse } from "@/types/api";

interface RetryableRequestConfig extends InternalAxiosRequestConfig {
  _retry?: boolean;
}

/**
 * Normalized API error thrown by apiClient interceptors.
 */
export class ApiClientError extends Error {
  readonly status: number;
  readonly detail: string;
  readonly payload?: ApiErrorPayload;

  constructor(status: number, detail: string, payload?: ApiErrorPayload) {
    super(detail);
    this.name = "ApiClientError";
    this.status = status;
    this.detail = detail;
    this.payload = payload;
  }
}

let unauthorizedHandler: (() => void) | null = null;
let inflightRefresh: Promise<string | null> | null = null;

export function registerUnauthorizedHandler(handler: (() => void) | null): void {
  unauthorizedHandler = handler;
}

function isPublicQrEndpoint(url: string): boolean {
  return url.includes("/qr/");
}

function extractApiError(error: AxiosError<ApiErrorPayload>): ApiClientError {
  const status = error.response?.status ?? 0;
  const payload = error.response?.data;
  const detail =
    typeof payload?.detail === "string" && payload.detail.length > 0
      ? payload.detail
      : error.message || "Unexpected network error";
  return new ApiClientError(status, detail, payload);
}

export async function refreshAccessToken(): Promise<string | null> {
  const refreshToken = storage.getRefreshToken();
  if (!refreshToken) {
    storage.clearSession();
    return null;
  }

  if (!inflightRefresh) {
    inflightRefresh = axios
      .post<RefreshResponse>(
        `${ENV.apiBaseUrl}/auth/refresh`,
        { refresh_token: refreshToken },
        { headers: { "Content-Type": "application/json" } },
      )
      .then((res) => {
        storage.setTokens(res.data.access_token, res.data.refresh_token);
        return res.data.access_token;
      })
      .catch(() => {
        storage.clearSession();
        return null;
      })
      .finally(() => {
        inflightRefresh = null;
      });
  }

  return inflightRefresh;
}

export const apiClient: AxiosInstance = axios.create({
  baseURL: ENV.apiBaseUrl,
  timeout: 15_000,
  headers: {
    "Content-Type": "application/json",
  },
});

apiClient.interceptors.request.use((config) => {
  const requestUrl = config.url ?? "";
  if (!isPublicQrEndpoint(requestUrl)) {
    const token = storage.getAccessToken();
    if (token && !config.headers.Authorization) {
      config.headers.Authorization = `Bearer ${token}`;
    }
  }
  return config;
});

apiClient.interceptors.response.use(
  (response) => response,
  async (rawError: unknown) => {
    if (!axios.isAxiosError<ApiErrorPayload>(rawError)) {
      return Promise.reject(rawError);
    }

    const originalRequest = rawError.config as RetryableRequestConfig | undefined;
    const status = rawError.response?.status;
    const requestUrl = originalRequest?.url ?? "";
    const skipAuthRecovery =
      requestUrl.includes("/auth/login") ||
      requestUrl.includes("/auth/refresh") ||
      requestUrl.includes("/auth/logout") ||
      isPublicQrEndpoint(requestUrl);

    if (status === 401 && originalRequest && !originalRequest._retry && !skipAuthRecovery) {
      originalRequest._retry = true;
      const nextToken = await refreshAccessToken();
      if (nextToken) {
        originalRequest.headers.Authorization = `Bearer ${nextToken}`;
        return apiClient(originalRequest);
      }
      storage.clearSession();
      unauthorizedHandler?.();
    }

    return Promise.reject(extractApiError(rawError));
  },
);
