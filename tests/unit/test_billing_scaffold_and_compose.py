"""Unit tests for billing-reports-service scaffold and Day 04 docker-compose wiring."""

from __future__ import annotations

import importlib
import sys
from decimal import Decimal
from pathlib import Path
from types import ModuleType

from fastapi.testclient import TestClient

ROOT_DIR = Path(__file__).resolve().parents[2]
BILLING_DIR = ROOT_DIR / "services" / "billing-reports-service"
COMPOSE_FILE = ROOT_DIR / "docker-compose.yml"


class _StubRedis:
    """Minimal async Redis double for readiness probe tests."""

    def __init__(self, *, healthy: bool = True) -> None:
        self.healthy = healthy
        self.closed = False

    async def ping(self) -> bool:
        if not self.healthy:
            raise ConnectionError("Redis unavailable")
        return True

    async def aclose(self) -> None:
        self.closed = True


def _load_billing_modules() -> tuple[ModuleType, ModuleType]:
    for name in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
        sys.modules.pop(name, None)
    sys.path.insert(0, str(BILLING_DIR))
    try:
        config_mod = importlib.import_module("app.config")
        main_mod = importlib.import_module("app.main")
        return config_mod, main_mod
    finally:
        if sys.path and sys.path[0] == str(BILLING_DIR):
            sys.path.pop(0)


def test_billing_service_settings_defaults() -> None:
    config_mod, _ = _load_billing_modules()
    settings = config_mod.BillingReportsServiceSettings()

    assert settings.billing_reports_service_port == 8004
    assert settings.default_tax_rate == Decimal("0.10")
    assert settings.default_currency == "TRY"
    assert "https://localhost" in settings.cors_origin_list


def test_billing_service_health_and_readiness() -> None:
    config_mod, main_mod = _load_billing_modules()
    settings = config_mod.BillingReportsServiceSettings(
        jwt_secret_key="unit-test-jwt-secret-key-32-bytes",
    )

    async def db_ok() -> bool:
        return True

    async def db_down() -> bool:
        return False

    stub_session_factory = object()
    stub_redis = _StubRedis(healthy=True)
    healthy_app = main_mod.create_app(
        settings,
        redis_client=stub_redis,
        db_session_factory=stub_session_factory,
        db_checker=db_ok,
    )
    with TestClient(healthy_app) as client:
        assert healthy_app.state.settings is settings
        assert healthy_app.state.redis is stub_redis
        assert healthy_app.state.db_session_factory is stub_session_factory

        res_health = client.get("/api/v1/bills/healthz")
        assert res_health.status_code == 200
        assert res_health.json() == {
            "status": "ok",
            "service": "billing-reports-service",
        }

        res_ready = client.get("/api/v1/bills/readyz")
        assert res_ready.status_code == 200
        assert res_ready.json() == {
            "status": "ok",
            "service": "billing-reports-service",
            "checks": {"postgres": True, "redis": True},
        }
    # Injected Redis client is owned by caller, so lifespan must not close it.
    assert stub_redis.closed is False

    unhealthy_db = main_mod.create_app(
        settings,
        redis_client=_StubRedis(healthy=True),
        db_checker=db_down,
    )
    with TestClient(unhealthy_db) as client:
        res = client.get("/api/v1/bills/readyz")
        assert res.status_code == 503
        assert res.json() == {
            "status": "not_ready",
            "service": "billing-reports-service",
            "checks": {"postgres": False, "redis": True},
        }

    unhealthy_redis = main_mod.create_app(
        settings,
        redis_client=_StubRedis(healthy=False),
        db_checker=db_ok,
    )
    with TestClient(unhealthy_redis) as client:
        res = client.get("/api/v1/bills/readyz")
        assert res.status_code == 503
        assert res.json() == {
            "status": "not_ready",
            "service": "billing-reports-service",
            "checks": {"postgres": True, "redis": False},
        }


def test_billing_dockerfile_and_compose_wiring() -> None:
    dockerfile_text = (BILLING_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "ARG BASE_IMAGE=restaurant-saas-base:dev" in dockerfile_text
    assert 'SERVICE_PORT="8004"' in dockerfile_text
    assert "/api/v1/bills/healthz" in dockerfile_text

    compose_text = COMPOSE_FILE.read_text(encoding="utf-8")
    for required_service in (
        "python-base:",
        "postgres:",
        "redis:",
        "nginx:",
        "auth-service:",
        "menu-stock-service:",
        "order-service:",
        "billing-reports-service:",
        "realtime-gateway:",
    ):
        assert required_service in compose_text, f"Missing {required_service} in docker-compose.yml"

    for health_url in (
        "http://127.0.0.1:8001/api/v1/auth/healthz",
        "http://127.0.0.1:8002/api/v1/menu/healthz",
        "http://127.0.0.1:8003/api/v1/orders/healthz",
        "http://127.0.0.1:8004/api/v1/bills/healthz",
        "http://127.0.0.1:8005/ws/healthz",
    ):
        assert health_url in compose_text, f"Missing healthcheck {health_url} in docker-compose.yml"

    # Runtime backend services must never receive admin DB credentials (NFR-4 RLS enforcement).
    assert "DATABASE_ADMIN_URL" not in compose_text
