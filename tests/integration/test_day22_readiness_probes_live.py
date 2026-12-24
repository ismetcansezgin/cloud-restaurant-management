"""Day 22 live integration tests for auth-service and menu-stock-service readiness probes."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis, IsolatedTestDB

ROOT_DIR = Path(__file__).resolve().parents[2]


def _load_service(service_dir: str, settings_attr: str) -> tuple[ModuleType, ModuleType, type[Any]]:
    service_path = str(ROOT_DIR / "services" / service_dir)
    for name in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
        sys.modules.pop(name, None)
    sys.path.insert(0, service_path)
    try:
        config_mod = importlib.import_module("app.config")
        main_mod = importlib.import_module("app.main")
        return config_mod, main_mod, getattr(config_mod, settings_attr)
    finally:
        if sys.path and sys.path[0] == service_path:
            sys.path.pop(0)


@pytest.mark.asyncio
async def test_auth_and_menu_readyz_against_isolated_postgres(
    seeded_isolated_db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> None:
    services = (
        ("auth-service", "AuthServiceSettings", "/api/v1/auth"),
        ("menu-stock-service", "MenuStockServiceSettings", "/api/v1/menu"),
    )

    for service_dir, settings_attr, prefix in services:
        _, main_mod, settings_cls = _load_service(service_dir, settings_attr)
        settings = settings_cls(
            _env_file=None,
            jwt_secret_key=TEST_JWT_SECRET,
            qr_token_secret_key=TEST_QR_SECRET,
        )
        fake_redis.healthy = True
        app = main_mod.create_app(
            settings,
            redis_client=fake_redis,
            db_engine=seeded_isolated_db.app_engine,
        )

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for path in (f"{prefix}/readyz", "/readyz"):
                resp = await client.get(path)
                assert resp.status_code == 200, f"{service_dir} {path}: {resp.text}"
                assert resp.headers.get("cache-control") == "no-store"
                assert resp.json() == {
                    "status": "ok",
                    "service": service_dir,
                    "checks": {"postgres": True, "redis": True},
                }

            fake_redis.healthy = False
            degraded = await client.get(f"{prefix}/readyz")
            assert degraded.status_code == 503
            assert degraded.headers.get("cache-control") == "no-store"
            assert degraded.json() == {
                "status": "not_ready",
                "service": service_dir,
                "checks": {"postgres": True, "redis": False},
            }


@pytest.mark.asyncio
async def test_live_tls_auth_and_menu_health_and_readiness_probes(
    live_tls_base_url: str,
) -> None:
    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        try:
            probe = await client.get(f"{live_tls_base_url}/api/v1/auth/healthz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live Nginx gateway not reachable at {live_tls_base_url}: {exc}")

        assert probe.status_code == 200
        assert probe.json() == {"status": "ok", "service": "auth-service"}
        assert probe.headers.get("cache-control") == "no-store"

        menu_health = await client.get(f"{live_tls_base_url}/api/v1/menu/healthz")
        assert menu_health.status_code == 200
        assert menu_health.json() == {"status": "ok", "service": "menu-stock-service"}
        assert menu_health.headers.get("cache-control") == "no-store"

        for path, expected_service in (
            ("/api/v1/auth/readyz", "auth-service"),
            ("/api/v1/menu/readyz", "menu-stock-service"),
        ):
            ready = await client.get(f"{live_tls_base_url}{path}")
            assert ready.status_code == 200, f"{path}: {ready.status_code} {ready.text}"
            assert ready.headers.get("cache-control") == "no-store"
            assert ready.json() == {
                "status": "ok",
                "service": expected_service,
                "checks": {"postgres": True, "redis": True},
            }
