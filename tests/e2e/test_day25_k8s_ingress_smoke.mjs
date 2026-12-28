import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import http from "node:http";
import { extname, resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import {
  BACKEND_HEALTH_PATHS,
  SPA_ROUTES,
  runK8sIngressSmoke,
} from "./scripts/k8s-ingress-smoke.mjs";

const __dirname = fileURLToPath(new URL(".", import.meta.url));
const REPO_ROOT = resolve(__dirname, "../..");
const DIST_DIR = resolve(REPO_ROOT, "frontend/dist");

const MIME_TYPES = {
  ".css": "text/css; charset=utf-8",
  ".html": "text/html; charset=utf-8",
  ".js": "application/javascript; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".ico": "image/x-icon",
};

const SECURITY_HEADERS = {
  "X-Content-Type-Options": "nosniff",
  "X-Frame-Options": "SAMEORIGIN",
  "Referrer-Policy": "strict-origin-when-cross-origin",
};

function readRepoFile(relPath) {
  return readFileSync(resolve(REPO_ROOT, relPath), "utf8");
}

function readE2eFile(relPath) {
  return readFileSync(resolve(__dirname, relPath), "utf8");
}

test("Day 25 K8s Ingress smoke files exist and package.json exposes k8s scripts", () => {
  for (const relPath of [
    "specs/k8s-ingress-smoke.spec.ts",
    "scripts/k8s-ingress-smoke.mjs",
    "fixtures/env.ts",
    "playwright.config.ts",
    "package.json",
    "README.md",
  ]) {
    assert.ok(
      existsSync(resolve(__dirname, relPath)),
      `Missing tests/e2e/${relPath}`,
    );
  }

  const pkg = JSON.parse(readE2eFile("package.json"));
  assert.equal(
    pkg.scripts?.["test:e2e:k8s"],
    "playwright test specs/k8s-ingress-smoke.spec.ts",
  );
  assert.equal(pkg.scripts?.["smoke:k8s"], "node scripts/k8s-ingress-smoke.mjs");
});

test("K8s Ingress, frontend Deployment, RollingUpdate patch, and nginx headers align with E2E smoke contracts", () => {
  const ingress = readRepoFile("k8s/overlays/local/ingress.yaml");
  assert.match(ingress, /ssl-protocols:\s*"TLSv1\.3"/);
  assert.match(ingress, /hsts:\s*"true"/);
  assert.match(ingress, /path:\s*\/\s*\n\s*pathType:\s*Prefix[\s\S]*?name:\s*frontend[\s\S]*?number:\s*80/);
  assert.match(ingress, /path:\s*\/ws[\s\S]*?name:\s*realtime-gateway[\s\S]*?number:\s*8005/);
  for (const apiPath of [
    "/api/v1/auth",
    "/api/v1/menu",
    "/api/v1/tables",
    "/api/v1/audit-logs",
    "/api/v1/orders",
    "/api/v1/qr",
    "/api/v1/bills",
    "/api/v1/reports",
  ]) {
    assert.ok(ingress.includes(`path: ${apiPath}`), `Ingress missing ${apiPath}`);
  }

  const frontend = readRepoFile("k8s/base/frontend.yaml");
  assert.match(frontend, /containerPort:\s*8080/);
  assert.match(frontend, /runAsUser:\s*101/);
  assert.match(frontend, /path:\s*\/readyz/);
  assert.match(frontend, /path:\s*\/healthz/);

  const rollingPatch = readRepoFile(
    "k8s/overlays/local/patches/rolling-update-and-replicas.yaml",
  );
  assert.match(
    rollingPatch,
    /name:\s*frontend[\s\S]*?replicas:\s*2[\s\S]*?maxUnavailable:\s*0[\s\S]*?maxSurge:\s*1/,
  );

  const nginxProd = readRepoFile("infra/nginx/frontend-prod.conf");
  assert.match(nginxProd, /X-Content-Type-Options\s+"nosniff"/);
  assert.match(nginxProd, /X-Frame-Options\s+"SAMEORIGIN"/);
  assert.match(
    nginxProd,
    /Referrer-Policy\s+"strict-origin-when-cross-origin"/,
  );

  const envFixture = readE2eFile("fixtures/env.ts");
  assert.match(envFixture, /contentTypeOptions:\s*"nosniff"/);
  assert.match(envFixture, /frameOptions:\s*"SAMEORIGIN"/);
  assert.match(envFixture, /referrerPolicy:\s*"strict-origin-when-cross-origin"/);
  for (const healthPath of BACKEND_HEALTH_PATHS) {
    assert.ok(
      envFixture.includes(`"${healthPath}"`),
      `fixtures/env.ts missing ${healthPath}`,
    );
  }
});

test("runK8sIngressSmoke passes against compiled frontend/dist with Ingress-compatible responses", async (t) => {
  const indexPath = resolve(DIST_DIR, "index.html");
  if (!existsSync(indexPath)) {
    t.skip("frontend/dist/index.html not built locally");
    return;
  }

  const server = http.createServer((req, res) => {
    const pathname = (req.url || "/").split("?")[0].split("#")[0] || "/";
    if (pathname === "/healthz") {
      res.writeHead(200, { "Content-Type": "application/json", ...SECURITY_HEADERS });
      res.end('{"status":"ok","service":"frontend"}');
      return;
    }
    if (pathname === "/readyz") {
      res.writeHead(200, { "Content-Type": "application/json", ...SECURITY_HEADERS });
      res.end('{"status":"ok","service":"frontend","checks":{"bundle":true}}');
      return;
    }
    if (BACKEND_HEALTH_PATHS.includes(pathname)) {
      res.writeHead(200, { "Content-Type": "application/json", ...SECURITY_HEADERS });
      res.end('{"status":"ok"}');
      return;
    }
    if (pathname.startsWith("/assets/")) {
      try {
        const assetFile = resolve(DIST_DIR, `.${pathname}`);
        const content = readFileSync(assetFile);
        res.writeHead(200, {
          "Content-Type": MIME_TYPES[extname(assetFile)] ?? "application/octet-stream",
          "Cache-Control": "public, immutable",
          ...SECURITY_HEADERS,
        });
        res.end(content);
      } catch {
        res.writeHead(404, { "Content-Type": "text/plain", ...SECURITY_HEADERS });
        res.end("Not Found");
      }
      return;
    }
    if (SPA_ROUTES.includes(pathname)) {
      const html = readFileSync(indexPath);
      res.writeHead(200, {
        "Content-Type": "text/html; charset=utf-8",
        "Cache-Control": "no-cache, no-store, must-revalidate",
        ...SECURITY_HEADERS,
      });
      res.end(html);
      return;
    }
    res.writeHead(404, { "Content-Type": "text/plain", ...SECURITY_HEADERS });
    res.end("Not Found");
  });

  await new Promise((resolveListen) => server.listen(0, "127.0.0.1", resolveListen));
  try {
    const address = server.address();
    assert.ok(address && typeof address === "object");
    const result = await runK8sIngressSmoke({
      baseUrl: `http://127.0.0.1:${address.port}`,
    });
    assert.equal(
      result.ok,
      true,
      `Expected smoke check to pass, failures=${JSON.stringify(result.failures)}`,
    );
    assert.equal(result.failures.length, 0);
    assert.ok(result.checks.length >= 15);
  } finally {
    await new Promise((resolveClose) => server.close(resolveClose));
  }
});

test("runK8sIngressSmoke reports failures on misconfigured /readyz and missing asset SPA fallback", async () => {
  const server = http.createServer((req, res) => {
    const pathname = (req.url || "/").split("?")[0] || "/";
    if (pathname === "/healthz") {
      res.writeHead(200, { "Content-Type": "application/json", ...SECURITY_HEADERS });
      res.end('{"status":"ok","service":"frontend"}');
      return;
    }
    if (pathname === "/readyz") {
      res.writeHead(503, { "Content-Type": "application/json", ...SECURITY_HEADERS });
      res.end('{"status":"error","service":"frontend","checks":{"bundle":false}}');
      return;
    }
    if (BACKEND_HEALTH_PATHS.includes(pathname)) {
      res.writeHead(200, { "Content-Type": "application/json", ...SECURITY_HEADERS });
      res.end('{"status":"ok"}');
      return;
    }
    res.writeHead(200, {
      "Content-Type": "text/html; charset=utf-8",
      "Cache-Control": "no-cache, no-store, must-revalidate",
      ...SECURITY_HEADERS,
    });
    res.end('<!doctype html><html><body><div id="root"></div><script src="/assets/ok.js"></script></body></html>');
  });

  await new Promise((resolveListen) => server.listen(0, "127.0.0.1", resolveListen));
  try {
    const address = server.address();
    assert.ok(address && typeof address === "object");
    const result = await runK8sIngressSmoke({
      baseUrl: `http://127.0.0.1:${address.port}`,
    });
    assert.equal(result.ok, false);
    assert.ok(
      result.failures.some((msg) => msg.includes("/readyz")),
      `Expected /readyz failure in ${JSON.stringify(result.failures)}`,
    );
    assert.ok(
      result.failures.some((msg) => msg.includes("/assets/non-existent-k8s-smoke.js")),
      `Expected missing asset failure in ${JSON.stringify(result.failures)}`,
    );
  } finally {
    await new Promise((resolveClose) => server.close(resolveClose));
  }
});

test("specs/k8s-ingress-smoke.spec.ts, playwright.config.ts, and README.md wire Day 25 Ingress env", () => {
  const spec = readE2eFile("specs/k8s-ingress-smoke.spec.ts");
  assert.match(spec, /E2E_K8S_INGRESS_ENABLED/);
  assert.match(spec, /E2E_K8S_INGRESS_HEALTH_PATHS/);
  assert.match(spec, /E2E_SECURITY_HEADERS/);
  assert.match(spec, /openRolePage/);
  assert.match(spec, /non-existent-k8s-smoke\.js/);

  const config = readE2eFile("playwright.config.ts");
  assert.match(config, /E2E_K8S_INGRESS_URL/);

  const readme = readE2eFile("README.md");
  assert.match(readme, /Kubernetes Ingress Frontend Smoke Check \(Day 25\)/);
  assert.match(readme, /E2E_K8S_INGRESS_URL/);
  assert.match(readme, /npm run test:e2e:k8s/);
  assert.match(readme, /npm run smoke:k8s/);
});
