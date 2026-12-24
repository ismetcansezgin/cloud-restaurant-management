"""Day 22 unit tests: slim multi-stage non-root production Dockerfiles (NFR-3, NFR-6, NFR-13).

Audits all 7 production containers (`auth-service`, `menu-stock-service`, `order-service`,
`billing-reports-service`, `realtime-gateway`, `stock-worker`, `nginx` / `frontend-production`),
the shared `Dockerfile.base`, templates, Nginx configs, and `docker-compose.yml`:
1. Every Dockerfile uses a multi-stage build (`>= 2` `FROM` stages).
2. `Dockerfile.base` builds an isolated `/opt/venv` in `builder` and copies only `/opt/venv`
   into a slim `runtime` stage running as UID/GID `10001` (`appuser`).
3. Every backend service & worker Dockerfile avoids `USER root` and `chown -R` layer bloat,
   copies clean sources via `COPY --from=source --chown=appuser:appgroup`, runs as `appuser`,
   and defines a container `HEALTHCHECK`.
4. `infra/nginx/Dockerfile` provides both a standalone non-root `frontend-production` K8s stage
   (port `8080`) and a non-root `gateway` stage (ports `8080`/`8443`), both running as `USER nginx`
   with writable `/tmp/nginx` temp paths and `pid /tmp/nginx.pid;`.
5. `docker-compose.yml` configures `no-new-privileges:true` on all 7 app containers and maps
   host `80`/`443` to unprivileged container ports `8080`/`8443`.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT_DIR = Path(__file__).resolve().parents[2]
BASE_DOCKERFILE = ROOT_DIR / "Dockerfile.base"
NGINX_DOCKERFILE = ROOT_DIR / "infra" / "nginx" / "Dockerfile"
NGINX_CONF = ROOT_DIR / "infra" / "nginx" / "nginx.conf"
FRONTEND_PROD_CONF = ROOT_DIR / "infra" / "nginx" / "frontend-prod.conf"
COMPOSE_FILE = ROOT_DIR / "docker-compose.yml"
CI_FILE = ROOT_DIR / ".github" / "workflows" / "ci.yml"

BACKEND_SERVICE_DOCKERFILES: tuple[tuple[str, Path, str | None], ...] = (
    ("auth-service", ROOT_DIR / "services" / "auth-service" / "Dockerfile", "/api/v1/auth/healthz"),
    (
        "menu-stock-service",
        ROOT_DIR / "services" / "menu-stock-service" / "Dockerfile",
        "/api/v1/menu/healthz",
    ),
    (
        "order-service",
        ROOT_DIR / "services" / "order-service" / "Dockerfile",
        "/api/v1/orders/healthz",
    ),
    (
        "billing-reports-service",
        ROOT_DIR / "services" / "billing-reports-service" / "Dockerfile",
        "/api/v1/bills/healthz",
    ),
    (
        "realtime-gateway",
        ROOT_DIR / "services" / "realtime-gateway" / "Dockerfile",
        "/ws/healthz",
    ),
    ("stock-worker", ROOT_DIR / "services" / "stock-worker" / "Dockerfile", None),
    ("worker-compose", ROOT_DIR / "infra" / "docker" / "Dockerfile.worker", None),
    (
        "service-template",
        ROOT_DIR / "infra" / "docker" / "Dockerfile.service.template",
        "/api/v1/bills/healthz",
    ),
)


def _from_stages(dockerfile_text: str) -> list[str]:
    return re.findall(r"(?m)^FROM\s+.+$", dockerfile_text)


def _user_lines(dockerfile_text: str) -> list[str]:
    return [line.strip() for line in re.findall(r"(?m)^USER\s+.+$", dockerfile_text)]


def test_base_dockerfile_is_slim_multistage_venv_nonroot() -> None:
    text = BASE_DOCKERFILE.read_text(encoding="utf-8")
    stages = _from_stages(text)
    assert len(stages) == 2, f"Expected 2 stages in Dockerfile.base, got {stages}"
    assert "FROM python:3.12-slim AS builder" in text
    assert "FROM python:3.12-slim AS runtime" in text
    assert "python -m venv /opt/venv" in text
    assert "COPY --from=builder --chown=appuser:appgroup /opt/venv /opt/venv" in text
    assert 'PATH="/opt/venv/bin:${PATH}"' in text
    assert "APP_ENV=production" in text
    assert "--gid 10001 appgroup" in text
    assert "--uid 10001" in text
    assert _user_lines(text) == ["USER appuser"]


def test_all_six_backend_service_dockerfiles_are_multistage_nonroot_without_root_switch() -> None:
    for name, path, health_path in BACKEND_SERVICE_DOCKERFILES:
        text = path.read_text(encoding="utf-8")
        stages = _from_stages(text)
        assert len(stages) >= 2, f"{name} ({path}) must be multi-stage, got {stages}"
        assert "FROM python:3.12-slim AS source" in text, f"{name} missing source stage"
        assert "FROM ${BASE_IMAGE} AS runtime" in text, f"{name} missing runtime stage"

        # Runtime must never switch to root or run chown -R (prevents OverlayFS layer bloat)
        users = _user_lines(text)
        assert users == ["USER appuser"], f"{name} unexpected USER directives: {users}"
        assert "USER root" not in text, f"{name} must not switch to USER root"
        assert "chown -R" not in text, f"{name} should use COPY --chown instead of RUN chown -R"
        assert "COPY --from=source --chown=appuser:appgroup /app/services /app/services" in text
        assert "HEALTHCHECK" in text, f"{name} missing HEALTHCHECK"
        if health_path is not None:
            assert health_path in text, f"{name} missing {health_path}"
        else:
            assert "worker_healthcheck.py" in text, f"{name} missing worker_healthcheck.py"


def test_nginx_dockerfile_provides_nonroot_frontend_production_and_gateway_stages() -> None:
    text = NGINX_DOCKERFILE.read_text(encoding="utf-8")
    stages = _from_stages(text)
    assert len(stages) == 3, f"Expected 3 stages in infra/nginx/Dockerfile, got {stages}"
    assert "AS frontend-builder" in stages[0]
    assert "FROM nginx:1.27-alpine AS frontend-production" in text
    assert "FROM nginx:1.27-alpine AS gateway" in text
    assert _user_lines(text) == ["USER nginx", "USER nginx"]
    assert "EXPOSE 8080" in text
    assert "EXPOSE 8080 8443" in text
    assert text.count("HEALTHCHECK") == 2

    # Both nginx.conf and frontend-prod.conf must support non-root UID 101 + /tmp PID/temp dirs
    for conf_path in (NGINX_CONF, FRONTEND_PROD_CONF):
        conf = conf_path.read_text(encoding="utf-8")
        assert "pid /tmp/nginx.pid;" in conf, f"{conf_path} missing non-root PID path"
        assert "client_body_temp_path /tmp/nginx/client_temp;" in conf
        assert "proxy_temp_path       /tmp/nginx/proxy_temp;" in conf
        assert "listen 8080;" in conf
        assert "location = /healthz" in conf
        assert "location = /readyz" in conf
        assert re.search(r"listen\s+80;", conf) is None, f"{conf_path} binds privileged :80"
        assert re.search(r"listen\s+443\b", conf) is None, f"{conf_path} binds privileged :443"

    gateway_conf = NGINX_CONF.read_text(encoding="utf-8")
    assert "listen 8443 ssl;" in gateway_conf
    assert "ssl_protocols       TLSv1.3;" in gateway_conf

    prod_conf = FRONTEND_PROD_CONF.read_text(encoding="utf-8")
    assert "include /etc/nginx/frontend-modes/frontend-static.conf;" in prod_conf


def test_compose_and_ci_enforce_nonroot_security_options_and_unprivileged_nginx_ports() -> None:
    compose = yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))
    services = compose["services"]

    app_services = (
        "nginx",
        "auth-service",
        "menu-stock-service",
        "order-service",
        "billing-reports-service",
        "realtime-gateway",
        "stock-worker",
    )
    for svc_name in app_services:
        svc = services[svc_name]
        sec_opts = svc.get("security_opt", [])
        assert "no-new-privileges:true" in sec_opts, (
            f"Service {svc_name!r} missing security_opt no-new-privileges:true"
        )

    nginx = services["nginx"]
    ports = [str(p) for p in nginx["ports"]]
    assert any(p.endswith(":8080") for p in ports), f"Nginx must map to container :8080: {ports}"
    assert any(p.endswith(":8443") for p in ports), f"Nginx must map to container :8443: {ports}"
    hc_cmd = " ".join(nginx["healthcheck"]["test"])
    assert "127.0.0.1:8080/healthz" in hc_cmd

    ci_text = CI_FILE.read_text(encoding="utf-8")
    assert "--target frontend-production" in ci_text
    assert 'id -u' in ci_text
