/**
 * Pure zero-dependency helpers for verifying production Nginx SPA bundle routing
 * and fallback rules (`NFR-3`, `NFR-6`, `NFR-13`, Day 22).
 */

export const SPA_FALLBACK_ROUTES = [
  "/",
  "/login",
  "/waiter",
  "/kds",
  "/qr/demo-token",
  "/cashier",
  "/manager",
] as const;

export const SPA_STAFF_PORTAL_ROUTES = [
  "/waiter",
  "/kds",
  "/cashier",
  "/manager",
] as const;

export const SPA_SAMPLE_JWT_QR_ROUTE =
  "/qr/eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJ0YWJsZV9pZCI6IjUifQ.signature-test";

export const SPA_DEEP_LINK_SAMPLES = [
  "/",
  "/login",
  "/waiter",
  "/waiter/",
  "/kds",
  "/kds/",
  "/qr/demo-token",
  SPA_SAMPLE_JWT_QR_ROUTE,
  "/cashier",
  "/cashier/",
  "/manager",
  "/manager/",
  "/unknown-portal",
] as const;

export type NginxRouteAction =
  | "serve_file"
  | "spa_fallback"
  | "api_404"
  | "not_found_404";

export type NginxCachePolicy = "no-store" | "immutable" | "none";

export interface NginxRouteResolution {
  action: NginxRouteAction;
  target: string;
  status: 200 | 404;
  cachePolicy: NginxCachePolicy;
}

const HTML_ASSET_ATTR_RE =
  /<(?:script|link)\b[^>]*\b(?:src|href)=["']([^"']+)["'][^>]*>/gi;

/**
 * Extract unique asset URLs referenced by `<script src="...">` and `<link href="...">`
 * elements in a built `index.html`.
 */
export function extractHtmlAssetPaths(html: string): string[] {
  const seen = new Set<string>();
  const results: string[] = [];

  for (const match of html.matchAll(HTML_ASSET_ATTR_RE)) {
    const raw = match[1]?.trim();
    if (!raw || raw.startsWith("data:") || raw.startsWith("http://") || raw.startsWith("https://")) {
      continue;
    }
    if (!seen.has(raw)) {
      seen.add(raw);
      results.push(raw);
    }
  }

  return results;
}

/**
 * Verify every built HTML script/stylesheet path is root-absolute under `/assets/`
 * so nested SPA fallback routes (e.g. `/qr/<jwt>`) never fetch broken relative URLs.
 */
export function validateRootAbsoluteAssets(assetPaths: readonly string[]): {
  ok: boolean;
  invalid: string[];
} {
  if (assetPaths.length === 0) {
    return { ok: false, invalid: [] };
  }

  const invalid = assetPaths.filter((path) => !path.startsWith("/assets/"));
  return {
    ok: invalid.length === 0,
    invalid,
  };
}

/**
 * Model the exact routing & cache rules of `infra/nginx/nginx.conf` +
 * `infra/nginx/frontend-modes/frontend-static.conf` for a request path.
 */
export function resolveNginxStaticRouteTarget(
  requestPath: string,
  existingFiles: ReadonlySet<string>,
): NginxRouteResolution {
  const pathname = requestPath.split("?")[0]?.split("#")[0]?.trim() || "/";

  if (pathname.startsWith("/api/")) {
    return {
      action: "api_404",
      target: "json_404",
      status: 404,
      cachePolicy: "none",
    };
  }

  if (pathname.startsWith("/assets/")) {
    if (existingFiles.has(pathname)) {
      return {
        action: "serve_file",
        target: pathname,
        status: 200,
        cachePolicy: "immutable",
      };
    }
    return {
      action: "not_found_404",
      target: pathname,
      status: 404,
      cachePolicy: "none",
    };
  }

  if (pathname === "/index.html") {
    return {
      action: "serve_file",
      target: "/index.html",
      status: 200,
      cachePolicy: "no-store",
    };
  }

  if (pathname !== "/" && existingFiles.has(pathname)) {
    return {
      action: "serve_file",
      target: pathname,
      status: 200,
      cachePolicy: "none",
    };
  }

  return {
    action: "spa_fallback",
    target: "/index.html",
    status: 200,
    cachePolicy: "no-store",
  };
}
