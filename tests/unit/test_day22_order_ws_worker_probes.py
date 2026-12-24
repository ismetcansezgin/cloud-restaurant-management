"""Day 22 unit tests for order-service, realtime-gateway, and stock-worker probes."""

from __future__ import annotations

import asyncio
import importlib
import os
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from infra.docker.worker_healthcheck import (
    check_heartbeat_fresh,
    check_worker_dependencies,
    read_heartbeat_metadata,
)
from infra.docker.worker_healthcheck import (
    main as worker_healthcheck_main,
)
from pydantic import ValidationError
from tests.conftest import InMemoryRedis

ROOT_DIR = Path(__file__).resolve().parents[2]

STRONG_JWT_SECRET = "prod-jwt-9f8e7d6c5b4a3210-order-ws-2026"
STRONG_QR_SECRET = "prod-qr-1a2b3c4d5e6f7890-order-ws-2026"
STRONG_DB_PASSWORD = "ProdOrderPassword_2026_Safe"
STRONG_DB_URL = f"postgresql+asyncpg://restaurant_app:{STRONG_DB_PASSWORD}@postgres:5432/restaurant"
STRONG_REDIS_URL = "redis://default:ProdRedisPass_2026_Safe@redis:6379/0"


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


def _load_stock_worker_module() -> ModuleType:
    worker_dir = str(ROOT_DIR / "services" / "stock-worker")
    if worker_dir not in sys.path:
        sys.path.insert(0, worker_dir)
    return importlib.import_module("worker")


class _SlowRedis:
    def __init__(self, delay_seconds: float) -> None:
        self._delay_seconds = delay_seconds

    async def ping(self) -> bool:
        await asyncio.sleep(self._delay_seconds)
        return True

    def pubsub(self) -> _StubPubSub:
        return _StubPubSub()

    async def aclose(self) -> None:
        return None


class _StubPubSub:
    async def subscribe(self, *channels: str) -> None:
        del channels

    async def unsubscribe(self, *channels: str) -> None:
        del channels

    async def get_message(
        self,
        ignore_subscribe_messages: bool = True,
        timeout: float = 0.02,  # noqa: ASYNC109
    ):
        del ignore_subscribe_messages
        await asyncio.sleep(timeout)
        return None

    async def aclose(self) -> None:
        return None


class _PubSubReadyRedis(InMemoryRedis):
    def pubsub(self) -> _StubPubSub:
        return _StubPubSub()


class _FakeStoppedHub:
    is_listener_running = False


def test_order_service_probes_healthy_degraded_and_shutting_down() -> None:
    _, main_mod, settings_cls = _load_service("order-service", "OrderServiceSettings")
    settings = settings_cls(
        _env_file=None,
        jwt_secret_key=STRONG_JWT_SECRET,
        qr_token_secret_key=STRONG_QR_SECRET,
        readiness_probe_timeout_seconds=0.1,
    )

    async def db_ok() -> bool:
        return True

    async def db_down() -> bool:
        return False

    healthy_redis = InMemoryRedis()
    app = main_mod.create_app(settings, redis_client=healthy_redis, db_checker=db_ok)
    with TestClient(app) as client:
        for path in ("/api/v1/orders/healthz", "/healthz"):
            res = client.get(path)
            assert res.status_code == 200
            assert res.headers.get("cache-control") == "no-store"
            assert res.json() == {"status": "ok", "service": "order-service"}

        for path in ("/api/v1/orders/readyz", "/readyz"):
            res = client.get(path)
            assert res.status_code == 200
            assert res.headers.get("cache-control") == "no-store"
            assert res.json() == {
                "status": "ok",
                "service": "order-service",
                "checks": {"postgres": True, "redis": True},
            }

        app.state.is_shutting_down = True
        shutting_res = client.get("/api/v1/orders/readyz")
        assert shutting_res.status_code == 503
        assert shutting_res.headers.get("cache-control") == "no-store"
        assert shutting_res.json() == {
            "status": "shutting_down",
            "service": "order-service",
            "checks": {"postgres": False, "redis": False},
        }
        assert client.get("/api/v1/orders/healthz").status_code == 200

    # Degraded DB and Redis must still pass lightweight /healthz but fail /readyz.
    down_redis = InMemoryRedis()
    down_redis.healthy = False
    down_app = main_mod.create_app(settings, redis_client=down_redis, db_checker=db_down)
    with TestClient(down_app) as client:
        assert client.get("/api/v1/orders/healthz").status_code == 200
        res = client.get("/api/v1/orders/readyz")
        assert res.status_code == 503
        assert res.headers.get("cache-control") == "no-store"
        assert res.json() == {
            "status": "not_ready",
            "service": "order-service",
            "checks": {"postgres": False, "redis": False},
        }


@pytest.mark.asyncio
async def test_order_service_readyz_enforces_timeouts() -> None:
    _, main_mod, settings_cls = _load_service("order-service", "OrderServiceSettings")
    settings = settings_cls(
        _env_file=None,
        jwt_secret_key=STRONG_JWT_SECRET,
        qr_token_secret_key=STRONG_QR_SECRET,
        readiness_probe_timeout_seconds=0.05,
    )

    async def slow_db() -> bool:
        await asyncio.sleep(0.3)
        return True

    async def ok_db() -> bool:
        return True

    app_slow_db = main_mod.create_app(settings, redis_client=InMemoryRedis(), db_checker=slow_db)
    async with AsyncClient(transport=ASGITransport(app=app_slow_db), base_url="http://t") as client:
        res = await client.get("/api/v1/orders/readyz")
        assert res.status_code == 503
        assert res.json()["checks"] == {"postgres": False, "redis": True}

    app_slow_redis = main_mod.create_app(settings, redis_client=_SlowRedis(0.3), db_checker=ok_db)
    async with AsyncClient(
        transport=ASGITransport(app=app_slow_redis), base_url="http://t"
    ) as client:
        res = await client.get("/readyz")
        assert res.status_code == 503
        assert res.json()["checks"] == {"postgres": True, "redis": False}


def test_order_service_strict_env_disables_docs_and_sanitizes_errors() -> None:
    _, main_mod, settings_cls = _load_service("order-service", "OrderServiceSettings")
    settings = settings_cls(
        _env_file=None,
        app_env="production",
        log_level="INFO",
        cors_origins="https://app.restaurant.example.com",
        database_url=STRONG_DB_URL,
        redis_url="redis://redis:6379/0",
        jwt_secret_key=STRONG_JWT_SECRET,
        qr_token_secret_key=STRONG_QR_SECRET,
    )
    app = main_mod.create_app(settings, redis_client=InMemoryRedis(), db_checker=lambda: None)
    assert app.debug is False

    @app.get("/_boom_order_test")
    async def boom() -> dict[str, str]:
        raise RuntimeError(f"Secret leak {STRONG_JWT_SECRET}")

    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/docs").status_code == 404
        assert client.get("/redoc").status_code == 404
        assert client.get("/openapi.json").status_code == 404
        boom_res = client.get("/_boom_order_test")
        assert boom_res.status_code == 500
        assert boom_res.headers.get("cache-control") == "no-store"
        assert boom_res.json() == {"detail": "Internal server error."}
        assert STRONG_JWT_SECRET not in boom_res.text
        assert "Traceback" not in boom_res.text


def test_realtime_gateway_probes_hub_liveness_and_shutdown() -> None:
    _, main_mod, settings_cls = _load_service("realtime-gateway", "RealtimeGatewaySettings")
    settings = settings_cls(
        _env_file=None,
        jwt_secret_key=STRONG_JWT_SECRET,
        readiness_probe_timeout_seconds=0.1,
    )
    redis = _PubSubReadyRedis()
    app = main_mod.create_app(settings, redis_client=redis)
    with TestClient(app) as client:
        for path in ("/ws/healthz", "/healthz"):
            res = client.get(path)
            assert res.status_code == 200
            assert res.headers.get("cache-control") == "no-store"
            assert res.json() == {"status": "ok", "service": "realtime-gateway"}

        assert app.state.hub.is_listener_running is True
        for path in ("/ws/readyz", "/readyz"):
            res = client.get(path)
            assert res.status_code == 200
            assert res.headers.get("cache-control") == "no-store"
            assert res.json() == {
                "status": "ok",
                "service": "realtime-gateway",
                "checks": {"redis": True},
            }

        # Stopped pubsub listener must mark /ws/readyz not_ready even while Redis responds.
        original_hub = app.state.hub
        app.state.hub = _FakeStoppedHub()
        stopped_res = client.get("/ws/readyz")
        assert stopped_res.status_code == 503
        assert stopped_res.json() == {
            "status": "not_ready",
            "service": "realtime-gateway",
            "checks": {"redis": True},
        }
        app.state.hub = original_hub

        # Redis failure fails /readyz while /healthz remains 200 OK.
        redis.healthy = False
        down_res = client.get("/ws/readyz")
        assert down_res.status_code == 503
        assert down_res.json() == {
            "status": "not_ready",
            "service": "realtime-gateway",
            "checks": {"redis": False},
        }
        assert client.get("/ws/healthz").status_code == 200

        # Shutting down state returns 503 shutting_down.
        redis.healthy = True
        app.state.is_shutting_down = True
        shutting_res = client.get("/ws/readyz")
        assert shutting_res.status_code == 503
        assert shutting_res.json() == {
            "status": "shutting_down",
            "service": "realtime-gateway",
            "checks": {"redis": False},
        }


@pytest.mark.asyncio
async def test_realtime_gateway_readyz_enforces_redis_timeout() -> None:
    _, main_mod, settings_cls = _load_service("realtime-gateway", "RealtimeGatewaySettings")
    settings = settings_cls(
        _env_file=None,
        jwt_secret_key=STRONG_JWT_SECRET,
        readiness_probe_timeout_seconds=0.05,
    )
    app = main_mod.create_app(settings, redis_client=_SlowRedis(0.3))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        res = await client.get("/ws/readyz")
        assert res.status_code == 503
        assert res.headers.get("cache-control") == "no-store"
        assert res.json() == {
            "status": "not_ready",
            "service": "realtime-gateway",
            "checks": {"redis": False},
        }


def test_realtime_gateway_strict_env_and_secret_redaction() -> None:
    _, main_mod, settings_cls = _load_service("realtime-gateway", "RealtimeGatewaySettings")
    prod_settings = settings_cls(
        _env_file=None,
        app_env="production",
        log_level="INFO",
        cors_origins="https://app.restaurant.example.com",
        redis_url=STRONG_REDIS_URL,
        jwt_secret_key=STRONG_JWT_SECRET,
    )
    summary = prod_settings.redacted_summary()
    rendered = repr(prod_settings)
    assert summary["jwt_secret_key"] == "***"
    assert STRONG_JWT_SECRET not in rendered
    assert "ProdRedisPass_2026_Safe" not in rendered

    for bad_kwargs in (
        {"debug": True},
        {"uvicorn_reload": True},
        {"log_level": "DEBUG"},
        {"jwt_secret_key": "short"},
        {"cors_origins": "*"},
    ):
        kwargs: dict[str, Any] = {
            "_env_file": None,
            "app_env": "production",
            "log_level": "INFO",
            "cors_origins": "https://app.restaurant.example.com",
            "redis_url": STRONG_REDIS_URL,
            "jwt_secret_key": STRONG_JWT_SECRET,
        }
        kwargs.update(bad_kwargs)
        with pytest.raises(ValidationError):
            settings_cls(**kwargs)

    app = main_mod.create_app(prod_settings, redis_client=_PubSubReadyRedis())
    assert app.debug is False

    @app.get("/_boom_ws_test")
    async def boom() -> dict[str, str]:
        raise RuntimeError(f"Secret leak {STRONG_JWT_SECRET}")

    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/docs").status_code == 404
        assert client.get("/redoc").status_code == 404
        assert client.get("/openapi.json").status_code == 404
        boom_res = client.get("/_boom_ws_test")
        assert boom_res.status_code == 500
        assert boom_res.headers.get("cache-control") == "no-store"
        assert boom_res.json() == {"detail": "Internal server error."}
        assert STRONG_JWT_SECRET not in boom_res.text


def test_stock_worker_atomic_json_heartbeat_and_clear(tmp_path: Path) -> None:
    worker_mod = _load_stock_worker_module()
    hb_path = tmp_path / "stock-worker-heartbeat"
    worker = worker_mod.StockWorker(
        session_factory=object(),
        redis_client=InMemoryRedis(),
        heartbeat_path=hb_path,
    )

    assert check_heartbeat_fresh(hb_path, max_age_seconds=60.0) is False
    assert read_heartbeat_metadata(hb_path) is None

    worker.touch_heartbeat()
    assert hb_path.is_file()
    assert check_heartbeat_fresh(hb_path, max_age_seconds=60.0) is True
    metadata = read_heartbeat_metadata(hb_path)
    assert metadata is not None
    assert metadata["service"] == "stock-worker"
    assert metadata["status"] == "ok"
    assert metadata["pid"] == os.getpid()
    assert isinstance(metadata["timestamp"], str) and metadata["timestamp"].endswith("Z")

    # Empty file must fail freshness check.
    hb_path.write_text("", encoding="utf-8")
    assert check_heartbeat_fresh(hb_path, max_age_seconds=60.0) is False

    # Stale timestamp must fail freshness check.
    worker.touch_heartbeat()
    old_ts = time.time() - 120.0
    os.utime(hb_path, (old_ts, old_ts))
    assert check_heartbeat_fresh(hb_path, max_age_seconds=60.0) is False

    # Graceful shutdown clears the heartbeat file.
    worker.clear_heartbeat()
    assert not hb_path.exists()

    # Legacy plain ISO timestamp format remains readable.
    hb_path.write_text("2026-12-24T20:00:00Z", encoding="utf-8")
    assert read_heartbeat_metadata(hb_path) == {"timestamp": "2026-12-24T20:00:00Z"}


@pytest.mark.asyncio
async def test_worker_healthcheck_runs_probes_concurrently(tmp_path: Path) -> None:
    hb_path = tmp_path / "hb"
    hb_path.write_text('{"service":"stock-worker","status":"ok"}', encoding="utf-8")

    async def slow_ok(url: str, probe_timeout: float) -> bool:
        del url, probe_timeout
        await asyncio.sleep(0.15)
        return True

    started = time.monotonic()
    checks = await check_worker_dependencies(
        redis_url="redis://redis:6379/0",
        database_url=STRONG_DB_URL,
        timeout_seconds=1.0,
        heartbeat_path=hb_path,
        redis_probe=slow_ok,
        postgres_probe=slow_ok,
    )
    elapsed = time.monotonic() - started
    assert checks == {"redis": True, "postgres": True, "heartbeat": True}
    assert elapsed < 0.27, f"Expected concurrent probe execution, took {elapsed:.3f}s"


def test_worker_healthcheck_cli_liveness_and_readiness_modes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hb_path = tmp_path / "worker-hb"

    # Missing heartbeat fails liveness mode.
    assert (
        worker_healthcheck_main(["--mode", "liveness", "--heartbeat-path", str(hb_path)]) == 1
    )

    # Fresh heartbeat passes liveness even with unreachable DB/Redis env vars.
    hb_path.write_text('{"service":"stock-worker","status":"ok"}', encoding="utf-8")
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://bad:bad@127.0.0.1:1/none")
    assert (
        worker_healthcheck_main(
            [
                "--mode",
                "liveness",
                "--heartbeat-path",
                str(hb_path),
                "--heartbeat-max-age",
                "60",
            ]
        )
        == 0
    )

    # Readiness mode with unreachable DB/Redis must fail even when heartbeat is fresh.
    assert (
        worker_healthcheck_main(
            [
                "--mode",
                "readiness",
                "--heartbeat-path",
                str(hb_path),
                "--timeout",
                "0.2",
            ]
        )
        == 1
    )
