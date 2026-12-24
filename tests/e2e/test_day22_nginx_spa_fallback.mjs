import assert from "node:assert/strict";
import { existsSync, readdirSync, readFileSync, statSync } from "node:fs";
import http from "node:http";
import { extname, join, resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import {
  SPA_DEEP_LINK_SAMPLES,
  SPA_FALLBACK_ROUTES,
  SPA_SAMPLE_JWT_QR_ROUTE,
  extractHtmlAssetPaths,
  resolveNginxStaticRouteTarget,
  validateRootAbsoluteAssets,
} from "../../frontend/src/lib/spaFallback.ts";

const __dirname = fileURLToPath(new URL(".", import.meta.url));
const repoRoot = resolve(__dirname, "../..");
const distDir = resolve(repoRoot, "frontend/dist");

const MIME_TYPES = {
  ".css": "text/css; charset=utf-8",
  ".html": "text/html; charset=utf-8",
  ".js": "application/javascript; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".ico": "image/x-icon",
};

function readRepoFile(relPath) {
  return readFileSync(resolve(repoRoot, relPath), "utf8");
}

function collectDistFiles(rootDir, prefix = "") {
  const files = new Set();
  for (const entry of readdirSync(rootDir, { withFileTypes: true })) {
    const absPath = join(rootDir, entry.name);
    const relUrl = `${prefix}/${entry.name}`;
    if (entry.isDirectory()) {
      for (const nested of collectDistFiles(absPath, relUrl)) {
        files.add(nested);
      }
    } else {
      files.add(relUrl);
    }
  }
  return files;
}

test("spaFallback resolves all SPA deep links, JWT QR tokens, /assets/*, and /api/* accurately", () => {
  const knownFiles = new Set([
    "/index.html",
    "/assets/index-abc123.js",
    "/assets/index-def456.css",
  ]);

  for (const route of [...SPA_FALLBACK_ROUTES, ...SPA_DEEP_LINK_SAMPLES]) {
    const resolved = resolveNginxStaticRouteTarget(route, knownFiles);
    assert.equal(resolved.action, "spa_fallback", `Expected spa_fallback for ${route}`);
    assert.equal(resolved.target, "/index.html");
    assert.equal(resolved.status, 200);
    assert.equal(resolved.cachePolicy, "no-store");
  }

  assert.deepEqual(resolveNginxStaticRouteTarget("/index.html", knownFiles), {
    action: "serve_file",
    target: "/index.html",
    status: 200,
    cachePolicy: "no-store",
  });

  assert.deepEqual(
    resolveNginxStaticRouteTarget("/assets/index-abc123.js", knownFiles),
    {
      action: "serve_file",
      target: "/assets/index-abc123.js",
      status: 200,
      cachePolicy: "immutable",
    },
  );

  assert.deepEqual(
    resolveNginxStaticRouteTarget("/assets/missing-chunk.js", knownFiles),
    {
      action: "not_found_404",
      target: "/assets/missing-chunk.js",
      status: 404,
      cachePolicy: "none",
    },
  );

  assert.deepEqual(
    resolveNginxStaticRouteTarget("/api/v1/non-existent", knownFiles),
    {
      action: "api_404",
      target: "json_404",
      status: 404,
      cachePolicy: "none",
    },
  );

  const validHtml =
    '<script type="module" crossorigin src="/assets/index-1.js"></script><link rel="stylesheet" href="/assets/index-1.css">';
  const extracted = extractHtmlAssetPaths(validHtml);
  assert.deepEqual(extracted, ["/assets/index-1.js", "/assets/index-1.css"]);
  assert.deepEqual(validateRootAbsoluteAssets(extracted), {
    ok: true,
    invalid: [],
  });

  const relativeHtml =
    '<script type="module" src="./assets/index-1.js"></script><link rel="stylesheet" href="assets/index-1.css">';
  assert.deepEqual(validateRootAbsoluteAssets(extractHtmlAssetPaths(relativeHtml)), {
    ok: false,
    invalid: ["./assets/index-1.js", "assets/index-1.css"],
  });
});

test("Vite, React Router, Nginx static config, and Dockerfile satisfy Day 22 SPA fallback contracts", () => {
  const viteConfig = readRepoFile("frontend/vite.config.ts");
  assert.match(viteConfig, /\bbase:\s*["']\/["']/);
  assert.match(viteConfig, /\bmanualChunks\s*\(/);
  assert.match(viteConfig, /react-vendor/);
  assert.match(viteConfig, /http-vendor/);

  const appSource = readRepoFile("frontend/src/App.tsx");
  assert.match(appSource, /\bBrowserRouter\b/);
  for (const route of [
    'path="/login"',
    'path="/waiter"',
    'path="/kds"',
    'path="/qr/:token"',
    'path="/cashier"',
    'path="/manager"',
    'path="*"',
  ]) {
    assert.ok(appSource.includes(route), `App.tsx missing route ${route}`);
  }

  const staticConf = readRepoFile("infra/nginx/frontend-modes/frontend-static.conf");
  assert.ok(staticConf.includes("root /usr/share/nginx/html;"));
  assert.ok(staticConf.includes("location = /index.html"));
  assert.ok(staticConf.includes("no-store"));
  assert.ok(staticConf.includes("location ^~ /assets/"));
  assert.ok(staticConf.includes("try_files $uri =404;"));
  assert.ok(staticConf.includes("public, immutable"));
  assert.ok(staticConf.includes("try_files $uri $uri/ /index.html;"));

  const nginxConf = readRepoFile("infra/nginx/nginx.conf");
  const apiGuardIdx = nginxConf.indexOf("location /api/");
  const frontendIncludeIdx = nginxConf.indexOf(
    "include /etc/nginx/conf.d/frontend-active.conf;",
  );
  assert.ok(apiGuardIdx !== -1, "nginx.conf missing location /api/ guard");
  assert.ok(frontendIncludeIdx !== -1, "nginx.conf missing frontend-active.conf include");
  assert.ok(
    apiGuardIdx < frontendIncludeIdx,
    "location /api/ JSON 404 guard must precede SPA include",
  );

  const dockerfile = readRepoFile("infra/nginx/Dockerfile");
  assert.match(dockerfile, /RUN npm run build/);
  assert.match(
    dockerfile,
    /COPY --from=frontend-builder \/app\/frontend\/dist\/ \/usr\/share\/nginx\/html\//,
  );
});

test("built frontend/dist bundle passes asset integrity and ephemeral Nginx-semantics SPA fallback server checks", async (t) => {
  const indexPath = resolve(distDir, "index.html");
  if (!existsSync(indexPath)) {
    t.skip("frontend/dist/index.html not built yet");
    return;
  }

  const html = readFileSync(indexPath, "utf8");
  const assetPaths = extractHtmlAssetPaths(html);
  const validation = validateRootAbsoluteAssets(assetPaths);
  assert.equal(
    validation.ok,
    true,
    `Expected root-absolute /assets/* URLs, got invalid=${JSON.stringify(validation.invalid)}`,
  );

  const distFiles = collectDistFiles(distDir);
  for (const assetPath of assetPaths) {
    assert.ok(
      distFiles.has(assetPath),
      `Referenced asset ${assetPath} missing from frontend/dist`,
    );
  }

  for (const relPath of distFiles) {
    if (relPath.startsWith("/assets/") && relPath.endsWith(".js")) {
      const sizeBytes = statSync(resolve(distDir, `.${relPath}`)).size;
      assert.ok(
        sizeBytes < 500 * 1024,
        `JS chunk ${relPath} exceeds 500 KiB (${sizeBytes} bytes)`,
      );
    }
  }

  const server = http.createServer((req, res) => {
    const resolved = resolveNginxStaticRouteTarget(req.url ?? "/", distFiles);

    if (resolved.action === "api_404") {
      res.writeHead(404, { "Content-Type": "application/json; charset=utf-8" });
      res.end('{"detail":"API route not found.","gateway":"nginx"}');
      return;
    }

    if (resolved.action === "not_found_404") {
      res.writeHead(404, { "Content-Type": "text/plain; charset=utf-8" });
      res.end("Not Found");
      return;
    }

    const filePath = resolve(distDir, `.${resolved.target}`);
    const body = readFileSync(filePath);
    const headers = {
      "Content-Type": MIME_TYPES[extname(filePath)] ?? "application/octet-stream",
    };
    if (resolved.cachePolicy === "no-store") {
      headers["Cache-Control"] = "no-cache, no-store, must-revalidate";
    } else if (resolved.cachePolicy === "immutable") {
      headers["Cache-Control"] = "public, immutable";
    }
    res.writeHead(200, headers);
    res.end(body);
  });

  await new Promise((resolveListen) => {
    server.listen(0, "127.0.0.1", resolveListen);
  });

  try {
    const address = server.address();
    assert.ok(address && typeof address === "object");
    const baseUrl = `http://127.0.0.1:${address.port}`;

    for (const route of [
      "/",
      "/login",
      "/waiter",
      "/waiter/",
      "/kds",
      "/qr/demo-token",
      SPA_SAMPLE_JWT_QR_ROUTE,
      "/cashier",
      "/manager",
    ]) {
      const response = await fetch(`${baseUrl}${route}`);
      assert.equal(response.status, 200, `Expected 200 for ${route}`);
      assert.match(response.headers.get("content-type") ?? "", /text\/html/);
      assert.match(
        response.headers.get("cache-control") ?? "",
        /no-store/,
        `Expected no-store Cache-Control for ${route}`,
      );
      const body = await response.text();
      assert.match(body, /<div id="root"><\/div>/);
    }

    for (const assetPath of assetPaths) {
      const response = await fetch(`${baseUrl}${assetPath}`);
      assert.equal(response.status, 200, `Expected 200 for ${assetPath}`);
      const contentType = response.headers.get("content-type") ?? "";
      if (assetPath.endsWith(".js")) {
        assert.match(contentType, /javascript/);
      } else if (assetPath.endsWith(".css")) {
        assert.match(contentType, /text\/css/);
      }
      assert.match(
        response.headers.get("cache-control") ?? "",
        /immutable/,
        `Expected immutable Cache-Control for ${assetPath}`,
      );
    }

    const missingAssetRes = await fetch(`${baseUrl}/assets/non-existent-bundle.js`);
    assert.equal(missingAssetRes.status, 404);

    const missingApiRes = await fetch(`${baseUrl}/api/v1/non-existent`);
    assert.equal(missingApiRes.status, 404);
    assert.match(missingApiRes.headers.get("content-type") ?? "", /application\/json/);
  } finally {
    await new Promise((resolveClose) => server.close(resolveClose));
  }
});

test("live Nginx TLS 1.3 SPA fallback smoke test across all portal routes", async (t) => {
  const baseUrl = process.env.LIVE_TLS_BASE_URL?.trim().replace(/\/+$/, "");
  if (!baseUrl) {
    t.skip("Set LIVE_TLS_BASE_URL to run live Nginx TLS 1.3 SPA fallback smoke test");
    return;
  }

  for (const route of SPA_FALLBACK_ROUTES) {
    const response = await fetch(`${baseUrl}${route}`);
    assert.equal(response.status, 200, `Expected 200 for live ${route}`);
    assert.match(response.headers.get("content-type") ?? "", /text\/html/);
    const body = await response.text();
    assert.match(body, /<div id="root"><\/div>/);
  }

  const missingAssetRes = await fetch(`${baseUrl}/assets/missing.js`);
  assert.equal(missingAssetRes.status, 404);

  const missingApiRes = await fetch(`${baseUrl}/api/v1/does-not-exist`);
  assert.equal(missingApiRes.status, 404);
  assert.match(missingApiRes.headers.get("content-type") ?? "", /application\/json/);
});
