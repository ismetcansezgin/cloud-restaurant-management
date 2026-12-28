"""Day 23 unit tests: graceful shutdown drain & K8s preStop hooks (NFR-6)."""

from __future__ import annotations

import asyncio
import importlib
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from starlette.websockets import WebSocketDisconnect
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis

ROOT_DIR = Path(__file__).resolve().parents[2]
ORDER_YAML = ROOT_DIR / "k8s" / "base" / "order-service.yaml"
REALTIME_YAML = ROOT_DIR / "k8s" / "base" / "realtime-gateway.yaml"
RUN_SERVICE_SH = ROOT_DIR / "infra" / "docker" / "run-service.sh"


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


def _load_deployment(path: Path) -> dict[str, Any]:
    docs = [doc for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")) if doc]
    for doc in docs:
        if doc.get("kind") == "Deployment":
            return doc
    raise AssertionError(f"No Deployment found in {path}")


class _FakeWebSocket:
    def __init__(self, *, hang_on_close: bool = False) -> None:
        self._hang_on_close = hang_on_close
        self.sent_frames: list[str] = []
        self.close_calls: list[tuple[int, str]] = []

    async def send_text(self, data: str) -> None:
        self.sent_frames.append(data)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        if self._hang_on_close:
            await asyncio.sleep(5.0)
        self.close_calls.append((code, reason))


def test_k8s_deployments_and_runner_configure_graceful_shutdown_budget() -> None:
    for path, expected_uvicorn_timeout in (
        (ORDER_YAML, 30),
        (REALTIME_YAML, 25),
    ):
        dep = _load_deployment(path)
        pod_spec = dep["spec"]["template"]["spec"]
        grace_period = pod_spec["terminationGracePeriodSeconds"]
        assert grace_period == 45

        container = pod_spec["containers"][0]
        pre_stop = container["lifecycle"]["preStop"]["exec"]["command"]
        assert pre_stop == ["/bin/sh", "-c", "sleep 5"]

        env = {entry["name"]: entry["value"] for entry in container["env"] if "value" in entry}
        uvicorn_timeout = int(env["UVICORN_GRACEFUL_SHUTDOWN_TIMEOUT"])
        assert uvicorn_timeout == expected_uvicorn_timeout
        # Ensure preStop (5s) + graceful uvicorn timeout fits strictly inside grace period.
        assert 5 + uvicorn_timeout < grace_period

    order_env = {
        entry["name"]: entry["value"]
        for entry in _load_deployment(ORDER_YAML)["spec"]["template"]["spec"]["containers"][0][
            "env"
        ]
        if "value" in entry
    }
    assert int(order_env["ORDER_SHUTDOWN_DRAIN_TIMEOUT_SECONDS"]) == 25

    ws_env = {
        entry["name"]: entry["value"]
        for entry in _load_deployment(REALTIME_YAML)["spec"]["template"]["spec"]["containers"][0][
            "env"
        ]
        if "value" in entry
    }
    assert int(ws_env["WS_SHUTDOWN_DRAIN_SECONDS"]) == 10
    assert int(ws_env["WS_CLOSE_TIMEOUT_SECONDS"]) == 2

    runner_text = RUN_SERVICE_SH.read_text(encoding="utf-8")
    assert 'GRACEFUL_TIMEOUT="${UVICORN_GRACEFUL_SHUTDOWN_TIMEOUT:-25}"' in runner_text
    assert '--timeout-graceful-shutdown "${GRACEFUL_TIMEOUT}"' in runner_text


@pytest.mark.asyncio
async def test_order_service_tracks_in_flight_requests_and_drains_cleanly() -> None:
    _, main_mod, settings_cls = _load_service("order-service", "OrderServiceSettings")
    settings = settings_cls(
        _env_file=None,
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
        order_shutdown_drain_timeout_seconds=2.0,
    )

    async def db_ok() -> bool:
        return True

    app = main_mod.create_app(settings, redis_client=InMemoryRedis(), db_checker=db_ok)
    entered = asyncio.Event()
    release = asyncio.Event()

    @app.get("/_slow_order_test")
    async def slow_order() -> dict[str, bool]:
        entered.set()
        await release.wait()
        return {"committed": True}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Probe paths must never bump in_flight_requests.
        assert (await client.get("/api/v1/orders/healthz")).status_code == 200
        assert (await client.get("/api/v1/orders/readyz")).status_code == 200
        assert app.state.in_flight_requests == 0

        req_task = asyncio.create_task(client.get("/_slow_order_test"))
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        assert app.state.in_flight_requests == 1
        assert app.state.in_flight_drained.is_set() is False

        drain_task = asyncio.create_task(
            main_mod.drain_in_flight_requests(app, timeout_seconds=2.0)
        )
        await asyncio.sleep(0.05)

        # While draining, /readyz immediately flips to 503 shutting_down.
        ready_res = await client.get("/api/v1/orders/readyz")
        assert ready_res.status_code == 503
        assert ready_res.json()["status"] == "shutting_down"
        assert drain_task.done() is False

        release.set()
        http_res = await req_task
        assert http_res.status_code == 200
        assert http_res.json() == {"committed": True}
        drained_cleanly, remaining = await drain_task
        assert drained_cleanly is True
        assert remaining == 0
        assert app.state.in_flight_requests == 0
        assert app.state.in_flight_drained.is_set() is True


@pytest.mark.asyncio
async def test_order_service_drain_bounds_stuck_requests() -> None:
    _, main_mod, settings_cls = _load_service("order-service", "OrderServiceSettings")
    settings = settings_cls(
        _env_file=None,
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    app = main_mod.create_app(settings, redis_client=InMemoryRedis())
    entered = asyncio.Event()
    release = asyncio.Event()

    @app.get("/_stuck_order_test")
    async def stuck_order() -> dict[str, bool]:
        entered.set()
        await release.wait()
        return {"ok": True}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        req_task = asyncio.create_task(client.get("/_stuck_order_test"))
        await asyncio.wait_for(entered.wait(), timeout=1.0)

        started = time.monotonic()
        drained_cleanly, remaining = await main_mod.drain_in_flight_requests(
            app, timeout_seconds=0.1
        )
        elapsed = time.monotonic() - started
        assert drained_cleanly is False
        assert remaining == 1
        assert elapsed < 0.6

        release.set()
        await req_task
        assert app.state.in_flight_requests == 0


@pytest.mark.asyncio
async def test_realtime_hub_drains_connections_concurrently_with_1001() -> None:
    _, main_mod, _ = _load_service("realtime-gateway", "RealtimeGatewaySettings")
    hub_mod = importlib.import_module("app.hub")
    hub = hub_mod.TenantRoomHub(redis_client=None)

    ws1 = _FakeWebSocket()
    ws2 = _FakeWebSocket()
    ws_hung = _FakeWebSocket(hang_on_close=True)

    for idx, ws in enumerate((ws1, ws2, ws_hung), start=1):
        conn = hub_mod.ClientConnection(
            websocket=ws,
            tenant_id="tenant-a",
            user_id=f"user-{idx}",
            role="waiter",
            channels=frozenset({"tables"}),
        )
        await hub.register(conn)

    assert hub.active_connection_count == 3

    started = time.monotonic()
    closed = await hub.stop(close_timeout=0.15, drain_timeout=0.5)
    elapsed = time.monotonic() - started

    assert hub.is_draining is True
    assert hub.active_connection_count == 0
    assert closed == 2
    assert elapsed < 0.8
    for ws in (ws1, ws2):
        assert ws.close_calls == [(main_mod.WS_CLOSE_GOING_AWAY, "Server shutting down")]
        assert any('"type":"server_shutdown"' in frame for frame in ws.sent_frames)
        assert any('"reconnect":true' in frame for frame in ws.sent_frames)


def test_realtime_gateway_rejects_new_ws_with_1001_while_draining() -> None:
    _, main_mod, settings_cls = _load_service("realtime-gateway", "RealtimeGatewaySettings")
    settings = settings_cls(_env_file=None, jwt_secret_key=TEST_JWT_SECRET)
    app = main_mod.create_app(settings, redis_client=InMemoryRedis())

    with TestClient(app) as client:
        app.state.is_shutting_down = True
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect("/ws?token=anything"):
                pass
        assert exc_info.value.code == 1001
