"""Unit tests for Day 10 stock-worker Docker Compose wiring and healthcheck probe."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from infra.docker.worker_healthcheck import (
    check_worker_dependencies,
    normalize_asyncpg_dsn,
)

ROOT_DIR = Path(__file__).resolve().parents[2]
COMPOSE_FILE = ROOT_DIR / "docker-compose.yml"
WORKER_DOCKERFILE = ROOT_DIR / "infra" / "docker" / "Dockerfile.worker"
RUN_SERVICE_SCRIPT = ROOT_DIR / "infra" / "docker" / "run-service.sh"


def test_stock_worker_compose_service_has_restart_policy_and_health_dependencies() -> None:
    compose = yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))
    services = compose["services"]
    assert "stock-worker" in services

    worker = services["stock-worker"]
    assert worker["container_name"] == "restaurant-stock-worker"
    assert worker["restart"] == "unless-stopped"
    assert "ports" not in worker  # Background daemon exposes no HTTP port
    assert worker["stop_grace_period"] == "15s"
    assert "restaurant_net" in worker["networks"]

    # Build uses shared python-base via BuildKit additional_contexts
    build = worker["build"]
    assert build["dockerfile"] == "infra/docker/Dockerfile.worker"
    additional_contexts = build["additional_contexts"]
    assert any(
        "restaurant-saas-base:dev=service:python-base" in str(ctx) for ctx in additional_contexts
    )

    # Requires healthy Redis and healthy PostgreSQL
    depends_on = worker["depends_on"]
    assert depends_on["redis"]["condition"] == "service_healthy"
    assert depends_on["postgres"]["condition"] == "service_healthy"

    # Worker mode env + least-privilege RLS DB URL (no admin DB credentials)
    env = worker["environment"]
    assert env["SERVICE_MODE"] == "worker"
    assert "WORKER_MODULE" in env
    assert "REDIS_URL" in env
    assert "DATABASE_URL" in env
    assert "DATABASE_ADMIN_URL" not in env

    # Container healthcheck uses worker_healthcheck.py
    hc = worker["healthcheck"]
    assert "/usr/local/bin/worker_healthcheck.py" in " ".join(hc["test"])


def test_worker_dockerfile_and_runner_support_non_root_worker_mode() -> None:
    dockerfile_text = WORKER_DOCKERFILE.read_text(encoding="utf-8")
    assert "ARG BASE_IMAGE=restaurant-saas-base:dev" in dockerfile_text
    assert 'SERVICE_MODE="worker"' in dockerfile_text
    assert 'WORKER_MODULE="worker"' in dockerfile_text
    assert "COPY services/shared /app/services/shared" in dockerfile_text
    assert "COPY services/${SERVICE_DIR} /app/services/${SERVICE_DIR}" in dockerfile_text
    assert "COPY infra/docker/worker_healthcheck.py /usr/local/bin/worker_healthcheck.py" in (
        dockerfile_text
    )
    assert "USER appuser" in dockerfile_text
    assert "HEALTHCHECK" in dockerfile_text

    runner_text = RUN_SERVICE_SCRIPT.read_text(encoding="utf-8")
    assert 'if [ "${MODE}" = "worker" ]; then' in runner_text
    assert 'exec python -m "${RESOLVED_MODULE}"' in runner_text


def test_normalize_asyncpg_dsn() -> None:
    assert (
        normalize_asyncpg_dsn("postgresql+asyncpg://restaurant_app:pw@postgres:5432/restaurant_saas")
        == "postgresql://restaurant_app:pw@postgres:5432/restaurant_saas"
    )
    assert (
        normalize_asyncpg_dsn("postgres+asyncpg://user:pw@localhost:5432/db")
        == "postgres://user:pw@localhost:5432/db"
    )
    assert (
        normalize_asyncpg_dsn("postgresql://user:pw@localhost:5432/db")
        == "postgresql://user:pw@localhost:5432/db"
    )


@pytest.mark.asyncio
async def test_worker_healthcheck_evaluates_redis_and_postgres_independently() -> None:
    async def ok_probe(url: str, probe_timeout: float) -> bool:
        assert url and probe_timeout > 0
        return True

    async def fail_probe(url: str, probe_timeout: float) -> bool:
        del url, probe_timeout
        return False

    healthy = await check_worker_dependencies(
        redis_url="redis://redis:6379/0",
        database_url="postgresql+asyncpg://restaurant_app:pw@postgres:5432/restaurant_saas",
        redis_probe=ok_probe,
        postgres_probe=ok_probe,
    )
    assert healthy == {"redis": True, "postgres": True}

    redis_down = await check_worker_dependencies(
        redis_url="redis://redis:6379/0",
        database_url="postgresql+asyncpg://restaurant_app:pw@postgres:5432/restaurant_saas",
        redis_probe=fail_probe,
        postgres_probe=ok_probe,
    )
    assert redis_down == {"redis": False, "postgres": True}

    pg_down = await check_worker_dependencies(
        redis_url="redis://redis:6379/0",
        database_url="postgresql+asyncpg://restaurant_app:pw@postgres:5432/restaurant_saas",
        redis_probe=ok_probe,
        postgres_probe=fail_probe,
    )
    assert pg_down == {"redis": True, "postgres": False}

    missing_urls = await check_worker_dependencies(
        redis_url="",
        database_url="   ",
        redis_probe=ok_probe,
        postgres_probe=ok_probe,
    )
    assert missing_urls == {"redis": False, "postgres": False}
