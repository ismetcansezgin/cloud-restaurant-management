"""Offline unit tests verifying Day 05 Compose/Nginx network topology & smoke validators."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tests.integration.test_compose_stack_smoke import (  # noqa: E402
    EXPECTED_HEALTH_ROUTES,
    EXPECTED_READY_ROUTES,
    validate_health_payload,
    validate_ready_payload,
)

COMPOSE_FILE = ROOT_DIR / "docker-compose.yml"
NGINX_CONF = ROOT_DIR / "infra" / "nginx" / "nginx.conf"


def test_compose_and_nginx_network_topology_align_with_smoke_probes() -> None:
    compose_text = COMPOSE_FILE.read_text(encoding="utf-8")
    nginx_text = NGINX_CONF.read_text(encoding="utf-8")

    # Shared Docker Compose bridge network and internal service DNS addresses
    assert "restaurant_net:" in compose_text
    assert "@postgres:5432/" in compose_text
    assert "redis://redis:6379/0" in compose_text

    # Backend containers depend on healthy postgres and redis (or redis for gateway)
    assert "condition: service_healthy" in compose_text
    assert "postgres:\n      condition: service_healthy" in compose_text
    assert "redis:\n      condition: service_healthy" in compose_text

    # Every backend upstream routed by Nginx aligns with Compose services & smoke probes
    expected_upstreams = (
        "http://auth-service:8001",
        "http://menu-stock-service:8002",
        "http://order-service:8003",
        "http://billing-reports-service:8004",
        "http://realtime-gateway:8005",
    )
    for upstream in expected_upstreams:
        assert upstream in nginx_text, f"Missing upstream {upstream!r} in nginx.conf"

    assert "ssl_protocols       TLSv1.3;" in nginx_text

    # Verify probe constants cover Nginx + all 5 backend services
    health_services = {service for _, service in EXPECTED_HEALTH_ROUTES}
    assert health_services == {
        "nginx-gateway",
        "auth-service",
        "menu-stock-service",
        "order-service",
        "billing-reports-service",
        "realtime-gateway",
    }

    ready_services = {service: checks for _, service, checks in EXPECTED_READY_ROUTES}
    assert ready_services == {
        "auth-service": ("postgres", "redis"),
        "order-service": ("postgres", "redis"),
        "billing-reports-service": ("postgres", "redis"),
        "realtime-gateway": ("redis",),
    }


def test_smoke_payload_validators_accept_healthy_and_reject_degraded() -> None:
    validate_health_payload({"status": "ok", "service": "order-service"}, "order-service")
    validate_ready_payload(
        {
            "status": "ok",
            "service": "auth-service",
            "checks": {"postgres": True, "redis": True},
        },
        "auth-service",
        ("postgres", "redis"),
    )

    with pytest.raises(AssertionError):
        validate_health_payload(
            {"status": "not_ready", "service": "order-service"},
            "order-service",
        )

    with pytest.raises(AssertionError):
        validate_health_payload({"status": "ok", "service": "wrong-service"}, "order-service")

    with pytest.raises(AssertionError):
        validate_ready_payload(
            {
                "status": "ok",
                "service": "auth-service",
                "checks": {"postgres": True, "redis": False},
            },
            "auth-service",
            ("postgres", "redis"),
        )

    with pytest.raises(AssertionError):
        validate_ready_payload(
            {
                "status": "ok",
                "service": "realtime-gateway",
                "checks": {},
            },
            "realtime-gateway",
            ("redis",),
        )
