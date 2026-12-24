"""Day 21 M3 Gate unit tests: `order-service` `no-store` headers and WS hardening."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET
from tests.unit.test_day14_cors_ws_reconnect_snapshot import (
    _FakeSnapshotSession,
    _load_service,
    _make_jwt,
)
from tests.unit.test_order_day11_qr import _InMemoryQrSession
from tests.unit.test_realtime_gateway_day09 import FakePubSubRedis

from shared.models import (
    MenuItem,
    Order,
    OrderItem,
    OrderSource,
    OrderStatus,
    RestaurantTable,
    TableStatus,
    Tenant,
)
from shared.redis_client import kds_channel, publish_event, revoke_jti
from shared.security import create_qr_token


def test_day21_order_service_live_get_endpoints_set_no_store_header() -> None:
    """Verify snapshot, KDS queue, QR menu, and QR order status all set `no-store`."""
    now = datetime.now(UTC)
    tenant = Tenant(
        id=uuid4(),
        slug="bistro-istanbul",
        name="Bistro Istanbul",
        currency="TRY",
        is_active=True,
    )
    table = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant.id,
        table_number=4,
        name="Table 4",
        capacity=4,
        status=TableStatus.AWAITING_ORDER.value,
        qr_version=1,
        created_at=now,
        updated_at=now,
    )
    item = MenuItem(
        id=uuid4(),
        tenant_id=tenant.id,
        name="Mercimek Corbasi",
        category="Soup",
        description="Red lentil soup",
        price=Decimal("85.00"),
        stock_qty=12,
        is_available=True,
        created_at=now,
        updated_at=now,
    )
    order = Order(
        id=uuid4(),
        tenant_id=tenant.id,
        table_id=table.id,
        created_by_user_id=None,
        source=OrderSource.QR.value,
        status=OrderStatus.PENDING.value,
        subtotal=Decimal("85.00"),
        created_at=now,
        updated_at=now,
    )
    order_item = OrderItem(
        id=uuid4(),
        tenant_id=tenant.id,
        order_id=order.id,
        menu_item_id=item.id,
        item_name=item.name,
        quantity=1,
        unit_price=item.price,
        line_total=item.price,
        notes=None,
        created_at=now,
    )
    order.items = [order_item]

    _, order_main, order_settings_cls = _load_service("order-service", "OrderServiceSettings")
    order_settings = order_settings_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    redis = FakePubSubRedis(healthy=True)

    class _CtxSnapshotSession(_FakeSnapshotSession):
        @asynccontextmanager
        async def begin(self) -> Any:
            yield self

        async def __aenter__(self) -> _CtxSnapshotSession:
            return self

        async def __aexit__(self, *args: Any) -> None:
            del args
            return None

        async def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> Any:
            if "set_config('app.tenant_id'" in str(stmt):
                del params
                return None
            return await super().execute(stmt)

    # 1. Verify /orders/snapshot returns Cache-Control: no-store
    snap_session = _CtxSnapshotSession(
        tables=[table],
        menu_items=[item],
        orders=[order],
    )
    snap_app = order_main.create_app(
        order_settings,
        redis_client=redis,
        db_session_factory=lambda: snap_session,
    )
    chef_tok, _ = _make_jwt(tenant_id=tenant.id, role="chef")
    with TestClient(snap_app) as client:
        snap_res = client.get(
            "/api/v1/orders/snapshot?channels=kds",
            headers={"Authorization": f"Bearer {chef_tok}"},
        )
        assert snap_res.status_code == 200, snap_res.text
        assert snap_res.headers.get("cache-control") == "no-store"

        # 2. Verify /orders/kds returns Cache-Control: no-store
        kds_res = client.get(
            "/api/v1/orders/kds",
            headers={"Authorization": f"Bearer {chef_tok}"},
        )
        assert kds_res.status_code == 200, kds_res.text
        assert kds_res.headers.get("cache-control") == "no-store"

    # 3. Verify /qr/{token}/menu and /qr/{token}/orders/{id} return Cache-Control: no-store
    qr_session = _InMemoryQrSession(
        tenants=[tenant],
        tables=[table],
        menu_items=[item],
        orders=[order],
        order_items=[order_item],
    )
    qr_app = order_main.create_app(
        order_settings,
        redis_client=redis,
        db_session_factory=lambda: qr_session,
    )
    qr_tok = create_qr_token(
        tenant_id=tenant.id,
        table_id=table.id,
        table_number=4,
        qr_version=1,
        settings=order_settings,
    )
    with TestClient(qr_app) as client:
        menu_res = client.get(f"/api/v1/qr/{qr_tok}/menu")
        assert menu_res.status_code == 200, menu_res.text
        assert menu_res.headers.get("cache-control") == "no-store"

        status_res = client.get(f"/api/v1/qr/{qr_tok}/orders/{order.id}")
        assert status_res.status_code == 200, status_res.text
        assert status_res.headers.get("cache-control") == "no-store"


def test_day21_m3_gate_realtime_ws_role_isolation_and_reconnect_contracts() -> None:
    """Verify all 4 role matrices, client_id superseding, non-text safety, and JTI revocation."""
    _, gw_main, gw_settings_cls = _load_service("realtime-gateway", "RealtimeGatewaySettings")
    redis = FakePubSubRedis(healthy=True)
    gw_app = gw_main.create_app(
        gw_settings_cls(
            jwt_secret_key=TEST_JWT_SECRET,
            ws_pubsub_poll_timeout_seconds=0.01,
        ),
        redis_client=redis,
    )
    tenant_id = uuid4()
    expected_channels: dict[str, list[str]] = {
        "waiter": ["kds", "tables"],
        "chef": ["kds"],
        "cashier": ["kds", "tables"],
        "manager": ["kds", "tables"],
    }

    with TestClient(gw_app) as client:
        assert client.portal is not None

        # All 4 roles connect with exact allowed default channels
        for role, channels in expected_channels.items():
            tok, _ = _make_jwt(tenant_id=tenant_id, role=role)
            with client.websocket_connect(f"/ws?token={tok}") as ws:
                hello = ws.receive_json()
                assert hello["type"] == "connected"
                assert hello["tenant_id"] == str(tenant_id)
                assert sorted(hello["channels"]) == channels

                # Non-text / malformed JSON frames must never drop the socket
                ws.send_bytes(b"\x00\x01\x02")
                ws.send_text("not-valid-json{")
                ws.send_json({"type": "ping"})
                assert ws.receive_json()["type"] == "pong"

        # client_id superseding keeps tenant subscription live on the replacement socket
        reconn_tok, _ = _make_jwt(tenant_id=tenant_id, role="chef")
        cid = f"kds-tab-{uuid4().hex[:6]}"
        with client.websocket_connect(
            f"/ws?token={reconn_tok}&channels=kds&client_id={cid}"
        ) as old:
            assert old.receive_json()["type"] == "connected"
            with client.websocket_connect(
                f"/ws?token={reconn_tok}&channels=kds&client_id={cid}"
            ) as new:
                assert new.receive_json()["type"] == "connected"
                order_id = str(uuid4())

                async def _emit_after_supersede() -> None:
                    await publish_event(
                        redis,
                        kds_channel(tenant_id),
                        {
                            "event": "new_order",
                            "tenant_id": str(tenant_id),
                            "order_id": order_id,
                            "table_id": str(uuid4()),
                            "table_number": 2,
                            "table_name": "Table 2",
                            "source": "qr",
                            "status": "pending",
                            "items": [],
                            "created_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                        },
                    )
                    await asyncio.sleep(0.05)

                client.portal.call(_emit_after_supersede)
                new.send_json({"type": "ping"})
                seen: list[dict[str, object]] = []
                for _ in range(10):
                    frame = new.receive_json()
                    if frame.get("type") == "pong":
                        break
                    seen.append(frame)
                assert any(
                    ev.get("event") == "new_order" and ev.get("order_id") == order_id for ev in seen
                )

        # Revoked JTI closes active WS on next ping with 4401
        active_tok, active_jti = _make_jwt(
            tenant_id=tenant_id, role="waiter", expires_delta=timedelta(minutes=5)
        )
        with client.websocket_connect(f"/ws?token={active_tok}&channels=tables") as ws:
            assert ws.receive_json()["type"] == "connected"

            async def _revoke() -> None:
                await revoke_jti(redis, active_jti, 300)

            client.portal.call(_revoke)
            ws.send_json({"type": "ping"})
            try:
                frame = ws.receive_json()
                assert frame is None, f"Expected 4401 disconnect, got frame: {frame!r}"
            except WebSocketDisconnect as exc:
                assert exc.code == 4401
            # Ensure UUID import stays validated
            assert isinstance(UUID(str(tenant_id)), UUID)
