"""Unit tests for Day 14 Nginx static SPA + Vite dev proxy single-origin configuration."""

from __future__ import annotations

import re
from pathlib import Path

import yaml
from scripts.verify_nginx_routing import EXPECTED_SPA_ROUTES, extract_spa_asset_paths

ROOT_DIR = Path(__file__).resolve().parents[2]
NGINX_DIR = ROOT_DIR / "infra" / "nginx"
NGINX_CONF = NGINX_DIR / "nginx.conf"
NGINX_DOCKERFILE = NGINX_DIR / "Dockerfile"
FRONTEND_MODE_SCRIPT = NGINX_DIR / "15-configure-frontend-mode.sh"
STATIC_MODE_CONF = NGINX_DIR / "frontend-modes" / "frontend-static.conf"
VITE_MODE_TEMPLATE = NGINX_DIR / "frontend-modes" / "frontend-vite.conf.template"
COMPOSE_FILE = ROOT_DIR / "docker-compose.yml"
ENV_EXAMPLE = ROOT_DIR / ".env.example"
NODE_VERSION_FILE = ROOT_DIR / "frontend" / ".node-version"
CI_WORKFLOW = ROOT_DIR / ".github" / "workflows" / "ci.yml"


def _extract_location_block(conf_text: str, location_header: str) -> str:
    pattern = re.compile(
        re.escape(location_header) + r"\s*\{(?P<body>[^}]*)\}",
        re.MULTILINE,
    )
    match = pattern.search(conf_text)
    assert match is not None, f"Could not find Nginx block {location_header!r}"
    return match.group("body")


def test_nginx_conf_includes_frontend_mode_gzip_and_api_404_guard() -> None:
    nginx_text = NGINX_CONF.read_text(encoding="utf-8")

    # Compression for static SPA JS/CSS assets
    assert "gzip            on;" in nginx_text
    assert "application/javascript" in nginx_text

    # Unmatched /api/* guard must use normal prefix (NOT ^~) so regex API locations still match
    assert re.search(r"location\s+\^~\s+/api/\s*\{", nginx_text) is None
    api_guard = _extract_location_block(nginx_text, "location /api/")
    assert "default_type application/json;" in api_guard
    assert "return 404" in api_guard

    # Active frontend mode snippet included inside HTTPS server block
    assert "include /etc/nginx/conf.d/frontend-active.conf;" in nginx_text


def test_static_spa_mode_preserves_security_headers_cache_policy_and_fallback() -> None:
    static_text = STATIC_MODE_CONF.read_text(encoding="utf-8")

    assert "root /usr/share/nginx/html;" in static_text
    assert "index index.html;" in static_text

    # Index HTML must never be cached and must repeat server-level security headers
    index_block = _extract_location_block(static_text, "location = /index.html")
    assert "no-cache, no-store, must-revalidate" in index_block
    for header in (
        "Strict-Transport-Security",
        "X-Content-Type-Options",
        "X-Frame-Options",
        "Referrer-Policy",
    ):
        assert header in index_block, f"Missing security header {header!r} in index.html block"

    # Hashed Vite assets must be immutable and repeat server-level security headers
    assets_block = _extract_location_block(static_text, "location ^~ /assets/")
    assert "try_files $uri =404;" in assets_block
    assert "public, immutable" in assets_block
    for header in (
        "Strict-Transport-Security",
        "X-Content-Type-Options",
        "X-Frame-Options",
        "Referrer-Policy",
    ):
        assert header in assets_block, f"Missing security header {header!r} in /assets/ block"

    # Client-side React Router SPA fallback
    root_block = _extract_location_block(static_text, "location /")
    assert "try_files $uri $uri/ /index.html;" in root_block


def test_vite_dev_proxy_mode_supports_hmr_websocket_and_forwarded_headers() -> None:
    vite_text = VITE_MODE_TEMPLATE.read_text(encoding="utf-8")
    root_block = _extract_location_block(vite_text, "location /")

    for directive in (
        "set $upstream_frontend __NGINX_FRONTEND_UPSTREAM__;",
        "proxy_pass $upstream_frontend;",
        "proxy_http_version 1.1;",
        "proxy_set_header Upgrade           $http_upgrade;",
        "proxy_set_header Connection        $connection_upgrade;",
        "proxy_set_header Host              $host;",
        "proxy_set_header X-Forwarded-Proto $scheme;",
        "proxy_set_header X-Forwarded-Host  $host;",
        "proxy_set_header X-Forwarded-Port  $server_port;",
        "proxy_buffering         off;",
        "proxy_request_buffering off;",
        "proxy_cache             off;",
        "proxy_read_timeout      3600s;",
        "proxy_send_timeout      3600s;",
    ):
        assert directive in root_block, f"Missing Vite proxy directive {directive!r}"


def test_nginx_dockerfile_and_entrypoint_build_pinned_node_spa_and_switch_modes() -> None:
    pinned_node = NODE_VERSION_FILE.read_text(encoding="utf-8").strip()
    dockerfile_text = NGINX_DOCKERFILE.read_text(encoding="utf-8")

    assert f"FROM node:{pinned_node}-alpine AS frontend-builder" in dockerfile_text
    assert "RUN npm ci" in dockerfile_text
    assert "RUN npm run build" in dockerfile_text
    assert "FROM nginx:1.27-alpine" in dockerfile_text
    assert "COPY --from=frontend-builder /app/frontend/dist/ /usr/share/nginx/html/" in (
        dockerfile_text
    )
    assert (
        "COPY infra/nginx/15-configure-frontend-mode.sh "
        "/docker-entrypoint.d/15-configure-frontend-mode.sh"
    ) in dockerfile_text
    assert "ENV NGINX_FRONTEND_MODE=static" in dockerfile_text
    assert "NGINX_FRONTEND_UPSTREAM=http://frontend:5173" in dockerfile_text

    # Entrypoint script must use Unix LF line endings for Alpine /bin/sh
    raw_script = FRONTEND_MODE_SCRIPT.read_bytes()
    assert b"\r\n" not in raw_script, "15-configure-frontend-mode.sh must use LF line endings"
    script_text = raw_script.decode("utf-8")
    assert "NGINX_FRONTEND_MODE:-static" in script_text
    assert "NGINX_FRONTEND_UPSTREAM:-http://frontend:5173" in script_text
    assert "vite|proxy)" in script_text
    assert "__NGINX_FRONTEND_UPSTREAM__" in script_text


def test_compose_env_and_ci_wire_single_origin_frontend_modes() -> None:
    compose = yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))
    services = compose["services"]

    nginx = services["nginx"]
    assert nginx["build"]["context"] == "."
    assert nginx["build"]["dockerfile"] == "infra/nginx/Dockerfile"
    assert "NGINX_FRONTEND_MODE" in nginx["environment"]
    assert "NGINX_FRONTEND_UPSTREAM" in nginx["environment"]
    assert "host.docker.internal:host-gateway" in nginx.get("extra_hosts", [])

    # Optional Vite dev container stays isolated behind frontend-dev profile
    assert "frontend" in services
    frontend = services["frontend"]
    assert frontend["container_name"] == "restaurant-frontend-dev"
    assert frontend["profiles"] == ["frontend-dev"]
    assert "restaurant_net" in frontend["networks"]
    assert "DATABASE_ADMIN_URL" not in frontend.get("environment", {})
    assert "frontend_node_modules" in compose["volumes"]

    env_text = ENV_EXAMPLE.read_text(encoding="utf-8")
    assert "NGINX_FRONTEND_MODE=static" in env_text
    assert "NGINX_FRONTEND_UPSTREAM=http://frontend:5173" in env_text

    ci_text = CI_WORKFLOW.read_text(encoding="utf-8")
    assert "bash -n infra/nginx/15-configure-frontend-mode.sh" in ci_text
    assert "https://localhost/" in ci_text


def test_verify_script_spa_routes_and_asset_extractor() -> None:
    for required_route in ("/", "/login", "/waiter", "/kds", "/cashier", "/manager"):
        assert required_route in EXPECTED_SPA_ROUTES
    assert any(r.startswith("/qr/") for r in EXPECTED_SPA_ROUTES)

    sample_html = """
    <!doctype html>
    <html>
      <head>
        <script type="module" crossorigin src="/assets/index-AbC123.js"></script>
        <link rel="stylesheet" crossorigin href="/assets/index-DeF456.css">
        <link rel="modulepreload" href="/assets/index-AbC123.js">
      </head>
      <body><div id="root"></div></body>
    </html>
    """
    assert extract_spa_asset_paths(sample_html) == [
        "/assets/index-AbC123.js",
        "/assets/index-DeF456.css",
    ]
    assert extract_spa_asset_paths("<html><body>no assets</body></html>") == []
