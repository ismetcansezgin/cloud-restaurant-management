"""Day 22 live integration tests for order-service, realtime-gateway, and stock-worker probes."""

from __future__ import annotations

import asyncio
import importlib
import json
import shutil
import subprocess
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
async def test_order_service_readyz_against_isolated_postgres(
    seeded_isolated_db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> None:
    _, main_mod, settings_cls = _load_service("order-service", "OrderServiceSettings")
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
        for path in ("/api/v1/orders/readyz", "/readyz"):
            resp = await client.get(path)
            assert resp.status_code == 200, f"order-service {path}: {resp.text}"
            assert resp.headers.get("cache-control") == "no-store"
            assert resp.json() == {
                "status": "ok",
                "service": "order-service",
                "checks": {"postgres": True, "redis": True},
            }

        fake_redis.healthy = False
        degraded = await client.get("/api/v1/orders/readyz")
        assert degraded.status_code == 503
        assert degraded.headers.get("cache-control") == "no-store"
        assert degraded.json() == {
            "status": "not_ready",
            "service": "order-service",
            "checks": {"postgres": True, "redis": False},
        }


def _run_docker_command(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.asyncio
async def test_live_tls_order_ws_and_stock_worker_probes(
    live_tls_base_url: str,
) -> None:
    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        try:
            order_health = await client.get(f"{live_tls_base_url}/api/v1/orders/healthz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live Nginx gateway not reachable at {live_tls_base_url}: {exc}")

        assert order_health.status_code == 200
        assert order_health.headers.get("cache-control") == "no-store"
        assert order_health.json() == {"status": "ok", "service": "order-service"}

        order_ready = await client.get(f"{live_tls_base_url}/api/v1/orders/readyz")
        assert order_ready.status_code == 200, order_ready.text
        assert order_ready.headers.get("cache-control") == "no-store"
        assert order_ready.json() == {
            "status": "ok",
            "service": "order-service",
            "checks": {"postgres": True, "redis": True},
        }

        ws_health = await client.get(f"{live_tls_base_url}/ws/healthz")
        assert ws_health.status_code == 200
        assert ws_health.headers.get("cache-control") == "no-store"
        assert ws_health.json() == {"status": "ok", "service": "realtime-gateway"}

        ws_ready = await client.get(f"{live_tls_base_url}/ws/readyz")
        assert ws_ready.status_code == 200, ws_ready.text
        assert ws_ready.headers.get("cache-control") == "no-store"
        assert ws_ready.json() == {
            "status": "ok",
            "service": "realtime-gateway",
            "checks": {"redis": True},
        }

    # Verify live stock-worker liveness, readiness, and JSON heartbeat inside the container.
    if shutil.which("docker") is None:
        return
    inspect_proc = await asyncio.to_thread(
        _run_docker_command,
        ["inspect", "-f", "{{.State.Running}}", "restaurant-stock-worker"],
    )
    if inspect_proc.returncode != 0 or inspect_proc.stdout.strip() != "true":
        return

    liveness = await asyncio.to_thread(
        _run_docker_command,
        [
            "exec",
            "restaurant-stock-worker",
            "python",
            "/usr/local/bin/worker_healthcheck.py",
            "--mode",
            "liveness",
        ],
    )
    assert liveness.returncode == 0, f"stock-worker liveness failed: {liveness.stderr}"

    readiness = await asyncio.to_thread(
        _run_docker_command,
        [
            "exec",
            "restaurant-stock-worker",
            "python",
            "/usr/local/bin/worker_healthcheck.py",
            "--mode",
            "readiness",
        ],
    )
    assert readiness.returncode == 0, f"stock-worker readiness failed: {readiness.stderr}"

    hb_proc = await asyncio.to_thread(
        _run_docker_command,
        ["exec", "restaurant-stock-worker", "cat", "/tmp/stock-worker-heartbeat"],
    )
    assert hb_proc.returncode == 0, f"Unable to read stock-worker heartbeat: {hb_proc.stderr}"
    hb_payload = json.loads(hb_proc.stdout)
    assert hb_payload["service"] == "stock-worker"
    assert hb_payload["status"] == "ok"
    assert isinstance(hb_payload["timestamp"], str) and hb_payload["timestamp"].endswith("Z")
