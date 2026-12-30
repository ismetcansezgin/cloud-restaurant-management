"""Unit tests for order-service and realtime-gateway FastAPI scaffolds."""

from __future__ import annotations

import importlib
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from uuid import uuid4

import jwt
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

ROOT_DIR = Path(__file__).resolve().parents[2]
JWT_SECRET = "unit-test-jwt-secret-key-32-bytes"


class StubRedis:
    """Minimal async Redis double for readiness and JTI revocation checks."""

    def __init__(self, *, healthy: bool = True, revoked: set[str] | None = None) -> None:
        self.healthy = healthy
        self.revoked = revoked or set()

    async def ping(self) -> bool:
        if not self.healthy:
            raise ConnectionError("Redis down")
        return True

    async def exists(self, key: str) -> int:
        return 1 if key in self.revoked else 0

    async def aclose(self) -> None:
        return None


def _load_service_module(service_dir: str) -> tuple[ModuleType, ModuleType]:
    service_path = ROOT_DIR / "services" / service_dir
    for name in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
        sys.modules.pop(name, None)
    sys.path.insert(0, str(service_path))
    try:
        config_mod = importlib.import_module("app.config")
        main_mod = importlib.import_module("app.main")
        return config_mod, main_mod
    finally:
        if sys.path and sys.path[0] == str(service_path):
            sys.path.pop(0)


def _make_access_token(
    *,
    role: str = "waiter",
    jti: str = "jti-valid",
    token_type: str = "access",
) -> str:
    now = datetime.now(UTC)
    payload = {
        "sub": str(uuid4()),
        "tenant_id": str(uuid4()),
        "role": role,
        "type": token_type,
        "jti": jti,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=15)).timestamp()),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm="HS256")


def test_order_service_health_and_readiness() -> None:
    config_mod, main_mod = _load_service_module("order-service")
    settings = config_mod.OrderServiceSettings(jwt_secret_key=JWT_SECRET)

    async def db_ok() -> bool:
        return True

    async def db_down() -> bool:
        return False

    healthy_app = main_mod.create_app(
        settings,
        redis_client=StubRedis(healthy=True),
        db_checker=db_ok,
    )
    with TestClient(healthy_app) as client:
        res_health = client.get("/api/v1/orders/healthz")
        assert res_health.status_code == 200
        assert res_health.json() == {"status": "ok", "service": "order-service"}

        res_ready = client.get("/api/v1/orders/readyz")
        assert res_ready.status_code == 200
        assert res_ready.json()["checks"] == {"postgres": True, "redis": True}

    unhealthy_db = main_mod.create_app(
        settings,
        redis_client=StubRedis(healthy=True),
        db_checker=db_down,
    )
    with TestClient(unhealthy_db) as client:
        res = client.get("/api/v1/orders/readyz")
        assert res.status_code == 503
        assert res.json()["checks"] == {"postgres": False, "redis": True}

    unhealthy_redis = main_mod.create_app(
        settings,
        redis_client=StubRedis(healthy=False),
        db_checker=db_ok,
    )
    with TestClient(unhealthy_redis) as client:
        res = client.get("/api/v1/orders/readyz")
        assert res.status_code == 503
        assert res.json()["checks"] == {"postgres": True, "redis": False}


def test_realtime_gateway_health_and_ws_auth() -> None:
    config_mod, main_mod = _load_service_module("realtime-gateway")
    settings = config_mod.RealtimeGatewaySettings(
        jwt_secret_key=JWT_SECRET,
        ws_idle_timeout_seconds=5,
    )
    redis = StubRedis(healthy=True, revoked={"revoked_jti:jti-revoked"})
    app = main_mod.create_app(settings, redis_client=redis)

    with TestClient(app) as client:
        assert client.get("/ws/healthz").status_code == 200
        assert client.get("/ws/readyz").status_code == 200

        # Missing token rejected with 4401
        with pytest.raises(WebSocketDisconnect) as exc_missing:
            with client.websocket_connect("/ws") as ws:
                ws.receive_json()
        assert exc_missing.value.code == 4401

        # Revoked JTI rejected with 4401
        revoked_token = _make_access_token(role="waiter", jti="jti-revoked")
        with pytest.raises(WebSocketDisconnect) as exc_revoked:
            with client.websocket_connect(f"/ws?token={revoked_token}") as ws:
                ws.receive_json()
        assert exc_revoked.value.code == 4401

        # Chef requesting tables channel rejected with 4403
        chef_token = _make_access_token(role="chef", jti="jti-chef")
        with pytest.raises(WebSocketDisconnect) as exc_forbidden:
            with client.websocket_connect(f"/ws?token={chef_token}&channels=tables") as ws:
                ws.receive_json()
        assert exc_forbidden.value.code == 4403

        # Valid waiter token connects and receives connected + pong
        waiter_token = _make_access_token(role="waiter", jti="jti-waiter")
        with client.websocket_connect(f"/ws?token={waiter_token}&channels=tables,kds") as ws:
            hello = ws.receive_json()
            assert hello["type"] == "connected"
            assert hello["channels"] == ["tables", "kds"]
            ws.send_json({"type": "ping"})
            pong = ws.receive_json()
            assert pong["type"] == "pong"
            assert pong["timestamp"].endswith("Z")

    down_app = main_mod.create_app(settings, redis_client=StubRedis(healthy=False))
    with TestClient(down_app) as client:
        assert client.get("/ws/readyz").status_code == 503
