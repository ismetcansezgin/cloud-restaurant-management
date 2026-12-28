import { resolve } from "node:path";
import tls from "node:tls";
import { fileURLToPath } from "node:url";

export const SPA_ROUTES = [
  "/",
  "/login",
  "/waiter",
  "/kds",
  "/cashier",
  "/manager",
  "/qr/demo-token",
];

export const BACKEND_HEALTH_PATHS = [
  "/api/v1/auth/healthz",
  "/api/v1/menu/healthz",
  "/api/v1/orders/healthz",
  "/api/v1/bills/healthz",
  "/ws/healthz",
];

const EXPECTED_SECURITY_HEADERS = {
  "x-content-type-options": "nosniff",
  "x-frame-options": "SAMEORIGIN",
  "referrer-policy": "strict-origin-when-cross-origin",
};

/**
 * Extract root-absolute or relative script/stylesheet `/assets/*` references from HTML.
 */
export function extractAssetPaths(html) {
  const matches = new Set();
  const pattern = /(?:src|href)=["']([^"']*\/assets\/[^"'?#]+)(?:[?#][^"']*)?["']/gi;
  let match;
  while ((match = pattern.exec(html)) !== null) {
    if (match[1]) {
      matches.add(match[1]);
    }
  }
  return [...matches];
}

/**
 * Inspect the negotiated TLS protocol and cipher for an HTTPS Ingress endpoint.
 */
export function probeTlsHandshake(targetUrl, allowInsecure = false, timeoutMs = 5000) {
  const parsed = new URL(targetUrl);
  if (parsed.protocol !== "https:") {
    return Promise.resolve({ skipped: true, reason: "non-https URL" });
  }

  const port = parsed.port ? Number(parsed.port) : 443;
  const host = parsed.hostname;

  return new Promise((resolvePromise, rejectPromise) => {
    const socket = tls.connect(
      {
        host,
        port,
        servername: host,
        rejectUnauthorized: !allowInsecure,
      },
      () => {
        const protocol = socket.getProtocol();
        const cipher = socket.getCipher();
        socket.end();
        resolvePromise({
          skipped: false,
          protocol,
          cipher: cipher ? cipher.name : null,
        });
      },
    );

    socket.setTimeout(timeoutMs, () => {
      socket.destroy();
      rejectPromise(new Error(`TLS handshake timed out after ${timeoutMs}ms`));
    });

    socket.on("error", (err) => {
      rejectPromise(err);
    });
  });
}

async function fetchWithTimeout(url, timeoutMs) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    return await fetch(url, { signal: controller.signal, redirect: "follow" });
  } finally {
    clearTimeout(timer);
  }
}

/**
 * Run a zero-dependency frontend + health + header smoke suite against a Kubernetes Ingress endpoint.
 */
export async function runK8sIngressSmoke(options = {}) {
  const baseUrl = (
    options.baseUrl ||
    process.env.E2E_K8S_INGRESS_URL ||
    process.env.E2E_BASE_URL ||
    process.env.LIVE_TLS_BASE_URL ||
    "https://localhost"
  ).replace(/\/+$/, "");
  const allowInsecure = Boolean(options.allowInsecure);
  const skipApi = Boolean(options.skipApi);
  const timeoutMs = Number(options.timeoutMs ?? 8000);

  const checks = [];
  const failures = [];
  let tlsInfo = null;

  const isHttps = baseUrl.startsWith("https://");
  const prevTlsReject = process.env.NODE_TLS_REJECT_UNAUTHORIZED;
  if (allowInsecure && isHttps) {
    process.env.NODE_TLS_REJECT_UNAUTHORIZED = "0";
  }

  const record = (name, ok, detail) => {
    checks.push({ name, ok, detail });
    if (!ok) {
      failures.push(`${name}: ${detail}`);
    }
  };

  try {
    if (isHttps) {
      try {
        tlsInfo = await probeTlsHandshake(baseUrl, allowInsecure, timeoutMs);
        const tlsOk = Boolean(tlsInfo.protocol);
        record(
          "tls-handshake",
          tlsOk,
          tlsOk
            ? `${tlsInfo.protocol} (${tlsInfo.cipher ?? "unknown"})`
            : "missing negotiated TLS protocol",
        );
      } catch (error) {
        record(
          "tls-handshake",
          false,
          error instanceof Error ? error.message : String(error),
        );
      }
    }

    let rootHtml = "";
    for (const route of SPA_ROUTES) {
      try {
        const res = await fetchWithTimeout(`${baseUrl}${route}`, timeoutMs);
        const body = await res.text();
        if (route === "/") {
          rootHtml = body;
          if (isHttps) {
            const hsts = res.headers.get("strict-transport-security");
            record(
              "header:strict-transport-security",
              Boolean(hsts),
              hsts ? hsts : "missing Strict-Transport-Security header on /",
            );
          }
        }

        const contentType = res.headers.get("content-type") ?? "";
        const cacheControl = res.headers.get("cache-control") ?? "";
        const hasRootDiv = body.includes('<div id="root"></div>');
        const headerMismatches = [];

        for (const [headerName, expectedValue] of Object.entries(
          EXPECTED_SECURITY_HEADERS,
        )) {
          const actual = res.headers.get(headerName) ?? "";
          if (actual.toLowerCase() !== expectedValue.toLowerCase()) {
            headerMismatches.push(`${headerName}=${actual || "<missing>"}`);
          }
        }

        const ok =
          res.status === 200 &&
          /text\/html/i.test(contentType) &&
          /no-store/i.test(cacheControl) &&
          hasRootDiv &&
          headerMismatches.length === 0;

        const details = [];
        details.push(`status=${res.status}`);
        if (!/text\/html/i.test(contentType)) details.push(`content-type=${contentType}`);
        if (!/no-store/i.test(cacheControl)) details.push(`cache-control=${cacheControl || "<missing>"}`);
        if (!hasRootDiv) details.push("missing <div id=\"root\"></div>");
        if (headerMismatches.length > 0) details.push(`headers=${headerMismatches.join(",")}`);

        record(`spa:${route}`, ok, details.join(" "));
      } catch (error) {
        record(
          `spa:${route}`,
          false,
          error instanceof Error ? error.message : String(error),
        );
      }
    }

    const assetPaths = extractAssetPaths(rootHtml);
    record(
      "assets:discovered",
      assetPaths.length > 0,
      assetPaths.length > 0
        ? `${assetPaths.length} asset(s) referenced from /`
        : "no /assets/* references found in / HTML",
    );

    for (const assetPath of assetPaths) {
      try {
        const res = await fetchWithTimeout(`${baseUrl}${assetPath}`, timeoutMs);
        const cacheControl = res.headers.get("cache-control") ?? "";
        const ok = res.status === 200 && /immutable/i.test(cacheControl);
        record(
          `asset:${assetPath}`,
          ok,
          `status=${res.status} cache-control=${cacheControl || "<missing>"}`,
        );
      } catch (error) {
        record(
          `asset:${assetPath}`,
          false,
          error instanceof Error ? error.message : String(error),
        );
      }
    }

    const missingAssetPath = "/assets/non-existent-k8s-smoke.js";
    try {
      const res = await fetchWithTimeout(`${baseUrl}${missingAssetPath}`, timeoutMs);
      record(
        `asset-404:${missingAssetPath}`,
        res.status === 404,
        `status=${res.status}`,
      );
    } catch (error) {
      record(
        `asset-404:${missingAssetPath}`,
        false,
        error instanceof Error ? error.message : String(error),
      );
    }

    try {
      const res = await fetchWithTimeout(`${baseUrl}/healthz`, timeoutMs);
      const data = await res.json().catch(() => ({}));
      const ok = res.status === 200 && data?.status === "ok";
      record("probe:/healthz", ok, `status=${res.status} body=${JSON.stringify(data)}`);
    } catch (error) {
      record(
        "probe:/healthz",
        false,
        error instanceof Error ? error.message : String(error),
      );
    }

    try {
      const res = await fetchWithTimeout(`${baseUrl}/readyz`, timeoutMs);
      const data = await res.json().catch(() => ({}));
      const bundleOk =
        data?.service === "frontend" ? data?.checks?.bundle === true : true;
      const ok = res.status === 200 && data?.status === "ok" && bundleOk;
      record("probe:/readyz", ok, `status=${res.status} body=${JSON.stringify(data)}`);
    } catch (error) {
      record(
        "probe:/readyz",
        false,
        error instanceof Error ? error.message : String(error),
      );
    }

    if (!skipApi) {
      for (const healthPath of BACKEND_HEALTH_PATHS) {
        try {
          const res = await fetchWithTimeout(`${baseUrl}${healthPath}`, timeoutMs);
          record(`api:${healthPath}`, res.status === 200, `status=${res.status}`);
        } catch (error) {
          record(
            `api:${healthPath}`,
            false,
            error instanceof Error ? error.message : String(error),
          );
        }
      }
    }
  } finally {
    if (allowInsecure && isHttps) {
      if (prevTlsReject === undefined) {
        delete process.env.NODE_TLS_REJECT_UNAUTHORIZED;
      } else {
        process.env.NODE_TLS_REJECT_UNAUTHORIZED = prevTlsReject;
      }
    }
  }

  return {
    ok: failures.length === 0,
    baseUrl,
    tls: tlsInfo,
    checks,
    failures,
  };
}

function parseCliArgs(argv) {
  const args = {
    url: undefined,
    allowInsecure: false,
    skipApi: false,
    json: false,
  };

  for (let i = 0; i < argv.length; i += 1) {
    const token = argv[i];
    if (token === "--url" && argv[i + 1]) {
      args.url = argv[i + 1];
      i += 1;
    } else if (token.startsWith("--url=")) {
      args.url = token.slice("--url=".length);
    } else if (token === "--allow-insecure") {
      args.allowInsecure = true;
    } else if (token === "--skip-api") {
      args.skipApi = true;
    } else if (token === "--json") {
      args.json = true;
    }
  }

  return args;
}

async function main() {
  const args = parseCliArgs(process.argv.slice(2));
  const result = await runK8sIngressSmoke({
    baseUrl: args.url,
    allowInsecure: args.allowInsecure,
    skipApi: args.skipApi,
  });

  if (args.json) {
    console.log(JSON.stringify(result, null, 2));
  } else {
    console.log(`K8s Ingress Frontend Smoke Check: ${result.baseUrl}`);
    for (const check of result.checks) {
      const marker = check.ok ? "PASS" : "FAIL";
      console.log(`  [${marker}] ${check.name} — ${check.detail}`);
    }
    if (!result.ok) {
      console.error(`\nFailed checks (${result.failures.length}):`);
      for (const failure of result.failures) {
        console.error(`  - ${failure}`);
      }
    } else {
      console.log(`\nAll ${result.checks.length} checks passed.`);
    }
  }

  process.exit(result.ok ? 0 : 1);
}

if (resolve(process.argv[1] || "") === resolve(fileURLToPath(import.meta.url))) {
  void main();
}
