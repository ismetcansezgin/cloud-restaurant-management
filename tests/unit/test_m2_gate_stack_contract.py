"""Unit tests verifying Day 13 Milestone 2 Gate full-stack Compose, CI, and worker heartbeat."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
import yaml
from infra.docker.worker_healthcheck import (
    check_heartbeat_fresh,
    check_worker_dependencies,
)
from scripts.verify_nginx_routing import EXPECTED_HEALTH_ROUTES, EXPECTED_READY_ROUTES

ROOT_DIR = Path(__file__).resolve().parents[2]
COMPOSE_FILE = ROOT_DIR / "docker-compose.yml"
CI_WORKFLOW = ROOT_DIR / ".github" / "workflows" / "ci.yml"

EXPECTED_RUNTIME_SERVICES: tuple[str, ...] = (
    "postgres",
    "redis",
    "nginx",
    "auth-service",
    "menu-stock-service",
    "order-service",
    "billing-reports-service",
    "realtime-gateway",
    "stock-worker",
)


def test_m2_gate_compose_wires_all_9_runtime_services_with_healthchecks() -> None:
    compose = yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))
    services = compose["services"]

    assert "python-base" in services
    assert services["python-base"]["deploy"]["replicas"] == 0

    for svc_name in EXPECTED_RUNTIME_SERVICES:
        assert svc_name in services, f"Missing Compose service {svc_name!r}"
        svc = services[svc_name]
        assert svc.get("restart") == "unless-stopped", f"{svc_name} missing restart policy"
        assert "healthcheck" in svc, f"{svc_name} missing healthcheck"
        assert "restaurant_net" in svc.get("networks", []), f"{svc_name} not on restaurant_net"

    worker_env = services["stock-worker"]["environment"]
    assert ":-false}" in str(worker_env["WORKER_WAIT_IF_MISSING"])
    assert "WORKER_HEARTBEAT_PATH" in worker_env
    assert ":-true}" in str(worker_env["WORKER_REQUIRE_HEARTBEAT"])


def test_m2_gate_ci_and_verify_script_cover_all_6_backend_services() -> None:
    ci_text = CI_WORKFLOW.read_text(encoding="utf-8")
    for expected in (
        "infra/docker/worker_healthcheck.py",
        "restaurant-postgres",
        "restaurant-redis",
        "restaurant-nginx",
        "restaurant-auth-service",
        "restaurant-menu-stock-service",
        "restaurant-order-service",
        "restaurant-billing-reports-service",
        "restaurant-realtime-gateway",
        "restaurant-stock-worker",
        "https://localhost/api/v1/auth/readyz",
        "https://localhost/api/v1/menu/readyz",
        "https://localhost/api/v1/orders/readyz",
        "https://localhost/api/v1/bills/readyz",
        "https://localhost/ws/readyz",
    ):
        assert expected in ci_text, f"Missing M2 Gate check {expected!r} in ci.yml"

    assert {svc for _, svc in EXPECTED_HEALTH_ROUTES} == {
        "nginx-gateway",
        "auth-service",
        "menu-stock-service",
        "order-service",
        "billing-reports-service",
        "realtime-gateway",
    }
    assert {svc for _, svc in EXPECTED_READY_ROUTES} == {
        "auth-service",
        "menu-stock-service",
        "order-service",
        "billing-reports-service",
        "realtime-gateway",
    }


@pytest.mark.asyncio
async def test_worker_heartbeat_freshness_and_dependency_probe(tmp_path: Path) -> None:
    hb_file = tmp_path / "stock-worker-heartbeat"
    assert check_heartbeat_fresh(hb_file) is False

    hb_file.write_text("2026-12-15T12:00:00Z\n", encoding="utf-8")
    now_ts = time.time()
    os.utime(hb_file, (now_ts, now_ts))
    assert check_heartbeat_fresh(hb_file, max_age_seconds=60.0, now=now_ts + 5.0) is True
    assert check_heartbeat_fresh(hb_file, max_age_seconds=60.0, now=now_ts + 120.0) is False

    async def ok_probe(url: str, probe_timeout: float) -> bool:
        del url, probe_timeout
        return True

    fresh_checks = await check_worker_dependencies(
        redis_url="redis://redis:6379/0",
        database_url="postgresql+asyncpg://restaurant_app:pw@postgres:5432/restaurant_saas",
        heartbeat_path=hb_file,
        heartbeat_max_age_seconds=60.0,
        redis_probe=ok_probe,
        postgres_probe=ok_probe,
    )
    assert fresh_checks == {"redis": True, "postgres": True, "heartbeat": True}

    missing_checks = await check_worker_dependencies(
        redis_url="redis://redis:6379/0",
        database_url="postgresql+asyncpg://restaurant_app:pw@postgres:5432/restaurant_saas",
        heartbeat_path=tmp_path / "does-not-exist",
        redis_probe=ok_probe,
        postgres_probe=ok_probe,
    )
    assert missing_checks == {"redis": True, "postgres": True, "heartbeat": False}
