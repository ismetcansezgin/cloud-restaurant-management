"""Unit tests for Day 15 multi-tab Waiter WS sync and Day 16 sold-out/order_ready contracts."""

from __future__ import annotations

import asyncio
import importlib
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID, uuid4

import jwt
from fastapi.testclient import TestClient
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis
from tests.unit.test_realtime_gateway_day09 import FakePubSubRedis

from shared.redis_client import kds_channel, publish_event, tables_channel

ROOT_DIR = Path(__file__).resolve().parents[2]


def _load_service(service_dir: str, settings_attr: str) -> tuple[ModuleType, ModuleType, type[Any]]:
    service_path = ROOT_DIR / "services" / service_dir
    for name in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
        sys.modules.pop(name, None)
    sys.path.insert(0, str(service_path))
    try:
        config_mod = importlib.import_module("app.config")
        main_mod = importlib.import_module("app.main")
        settings_cls = getattr(config_mod, settings_attr)
        return config_mod, main_mod, settings_cls
    finally:
        if sys.path and sys.path[0] == str(service_path):
            sys.path.pop(0)


def _make_jwt(*, tenant_id: UUID, user_id: UUID | None = None, role: str = "waiter") -> str:
    now = datetime.now(UTC)
    payload = {
        "sub": str(user_id or uuid4()),
        "tenant_id": str(tenant_id),
        "role": role,
        "type": "access",
        "jti": str(uuid4()),
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=15)).timestamp()),
    }
    return jwt.encode(payload, TEST_JWT_SECRET, algorithm="HS256")


def _drain_events_until_pong(ws: Any) -> list[dict[str, Any]]:
    ws.send_json({"type": "ping"})
    events: list[dict[str, Any]] = []
    while True:
        msg = ws.receive_json()
        if msg.get("type") == "pong":
            return events
        events.append(msg)


def test_waiter_multitab_table_status_changed_sync_without_collision() -> None:
    _, gw_main, gw_settings_cls = _load_service("realtime-gateway", "RealtimeGatewaySettings")
    settings = gw_settings_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        ws_pubsub_poll_timeout_seconds=0.01,
    )
    redis = FakePubSubRedis()
    app = gw_main.create_app(settings, redis_client=redis)

    tenant_a = uuid4()
    tenant_b = uuid4()
    shared_waiter_id = uuid4()
    waiter_tok = _make_jwt(tenant_id=tenant_a, user_id=shared_waiter_id, role="waiter")
    manager_tok = _make_jwt(tenant_id=tenant_a, role="manager")
    chef_tok = _make_jwt(tenant_id=tenant_a, role="chef")
    tenant_b_waiter_tok = _make_jwt(tenant_id=tenant_b, role="waiter")

    table_id = uuid4()
    statuses = ("occupied", "awaiting_order", "occupied", "empty")

    with TestClient(app) as client:
        # Distinct client_ids AND omitted client_ids for the same Waiter must all stay connected.
        with (
            client.websocket_connect(
                f"/ws?token={waiter_tok}&channels=tables,kds&client_id=waiter-tab-1"
            ) as ws_tab1,
            client.websocket_connect(
                f"/ws?token={waiter_tok}&channels=tables,kds&client_id=waiter-tab-2"
            ) as ws_tab2,
            client.websocket_connect(f"/ws?token={waiter_tok}&channels=tables,kds") as ws_no_id_1,
            client.websocket_connect(f"/ws?token={waiter_tok}&channels=tables,kds") as ws_no_id_2,
            client.websocket_connect(f"/ws?token={manager_tok}&channels=tables,kds") as ws_mgr,
            client.websocket_connect(f"/ws?token={chef_tok}&channels=kds") as ws_chef,
            client.websocket_connect(
                f"/ws?token={tenant_b_waiter_tok}&channels=tables,kds"
            ) as ws_tenant_b,
        ):
            for sock in (
                ws_tab1,
                ws_tab2,
                ws_no_id_1,
                ws_no_id_2,
                ws_mgr,
                ws_chef,
                ws_tenant_b,
            ):
                assert sock.receive_json()["type"] == "connected"

            async def _publish_lifecycle() -> float:
                t0 = time.perf_counter()
                for st in statuses:
                    await publish_event(
                        redis,
                        tables_channel(tenant_a),
                        {
                            "event": "table_status_changed",
                            "tenant_id": str(tenant_a),
                            "table_id": str(table_id),
                            "table_number": 5,
                            "status": st,
                            "timestamp": "2026-12-18T12:00:00Z",
                        },
                    )
                await asyncio.sleep(0.05)
                return time.perf_counter() - t0

            assert client.portal is not None
            elapsed = client.portal.call(_publish_lifecycle)
            assert elapsed < 1.0

            for waiter_sock in (ws_tab1, ws_tab2, ws_no_id_1, ws_no_id_2, ws_mgr):
                received = _drain_events_until_pong(waiter_sock)
                assert [ev["event"] for ev in received] == ["table_status_changed"] * 4
                assert [ev["status"] for ev in received] == list(statuses)
                assert all(ev["table_id"] == str(table_id) for ev in received)

            assert _drain_events_until_pong(ws_chef) == []
            assert _drain_events_until_pong(ws_tenant_b) == []


def test_order_service_400_sold_out_shape_and_waiter_order_ready_fanout() -> None:
    _, order_main, order_settings_cls = _load_service("order-service", "OrderServiceSettings")
    order_router = importlib.import_module("app.router")
    order_settings = order_settings_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    order_app = order_main.create_app(
        order_settings,
        redis_client=InMemoryRedis(),
        db_checker=lambda: asyncio.sleep(0, result=True),
    )

    sold_out_item_id = uuid4()

    @order_app.get("/_test/raise-sold-out")
    async def _raise_sold_out() -> None:
        raise order_router.SoldOutError(sold_out_item_id)

    with TestClient(order_app) as order_client:
        sold_out_res = order_client.get(
            "/_test/raise-sold-out",
            headers={"Origin": "https://localhost"},
        )
        assert sold_out_res.status_code == 400
        assert sold_out_res.json() == {
            "detail": "This item is currently sold out",
            "menu_item_id": str(sold_out_item_id),
        }

    # Verify order_ready fans out cleanly to all simultaneous Waiter tabs in the tenant
    _, gw_main, gw_settings_cls = _load_service("realtime-gateway", "RealtimeGatewaySettings")
    gw_settings = gw_settings_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        ws_pubsub_poll_timeout_seconds=0.01,
    )
    redis = FakePubSubRedis()
    gw_app = gw_main.create_app(gw_settings, redis_client=redis)

    tenant_a = uuid4()
    tenant_b = uuid4()
    waiter_tok = _make_jwt(tenant_id=tenant_a, role="waiter")
    other_waiter_tok = _make_jwt(tenant_id=tenant_b, role="waiter")
    order_id = uuid4()
    table_id = uuid4()

    with TestClient(gw_app) as client:
        with (
            client.websocket_connect(f"/ws?token={waiter_tok}&channels=tables,kds") as ws_w1,
            client.websocket_connect(f"/ws?token={waiter_tok}&channels=tables,kds") as ws_w2,
            client.websocket_connect(f"/ws?token={other_waiter_tok}&channels=tables,kds") as ws_b,
        ):
            assert ws_w1.receive_json()["type"] == "connected"
            assert ws_w2.receive_json()["type"] == "connected"
            assert ws_b.receive_json()["type"] == "connected"

            async def _publish_ready() -> None:
                await publish_event(
                    redis,
                    kds_channel(tenant_a),
                    {
                        "event": "order_ready",
                        "tenant_id": str(tenant_a),
                        "order_id": str(order_id),
                        "table_id": str(table_id),
                        "table_number": 5,
                        "table_name": "Table 5",
                        "timestamp": "2026-12-18T12:05:00Z",
                    },
                )
                await asyncio.sleep(0.05)

            assert client.portal is not None
            client.portal.call(_publish_ready)

            for sock in (ws_w1, ws_w2):
                events = _drain_events_until_pong(sock)
                assert len(events) == 1
                assert events[0]["event"] == "order_ready"
                assert events[0]["order_id"] == str(order_id)
                assert events[0]["table_id"] == str(table_id)
                assert events[0]["table_number"] == 5
                assert events[0]["table_name"] == "Table 5"

            assert _drain_events_until_pong(ws_b) == []


def test_frontend_waiter_hooks_match_day15_16_backend_contracts() -> None:
    floor_plan_hook = (
        ROOT_DIR / "frontend" / "src" / "hooks" / "useWaiterFloorPlan.ts"
    ).read_text(encoding="utf-8")
    drawer_hook = (
        ROOT_DIR / "frontend" / "src" / "hooks" / "useWaiterOrderDrawer.ts"
    ).read_text(encoding="utf-8")
    table_plan_lib = (
        ROOT_DIR / "frontend" / "src" / "lib" / "tablePlan.ts"
    ).read_text(encoding="utf-8")
    waiter_order_lib = (
        ROOT_DIR / "frontend" / "src" / "lib" / "waiterOrder.ts"
    ).read_text(encoding="utf-8")

    # Day 15 multi-tab floor plan subscriptions
    for event_name in ("table_status_changed", "new_order", "order_ready", "order_cancelled"):
        assert event_name in floor_plan_hook
    assert "applyLiveTableStatusEvent" in table_plan_lib
    assert "applyLiveOrderReadyToTables" in table_plan_lib

    # Day 16 sold-out 400 recovery, stock_updated, Idempotency-Key & Ready alert
    assert "error.status === 400" in drawer_hook or "err.status === 400" in drawer_hook
    assert "menu_item_id" in drawer_hook
    assert "stock_updated" in drawer_hook
    assert "idempotencyKey" in drawer_hook
    assert "This item is currently sold out" in waiter_order_lib
    assert "Order sent to kitchen" in waiter_order_lib
    assert "order is Ready" in waiter_order_lib
