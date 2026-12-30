"""Unit tests for Day 14: shared CORS policy, WS reconnect hardening, and snapshot resync."""

from __future__ import annotations

import asyncio
import importlib
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import jwt
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis
from tests.unit.test_realtime_gateway_day09 import FakePubSubRedis, _FakePubSub

from shared.cors import (
    CORS_ALLOW_HEADERS,
    CORS_EXPOSE_HEADERS,
    is_origin_allowed,
    normalize_origin,
    parse_cors_origins,
)
from shared.models import OrderSource, OrderStatus, TableStatus, UserRole
from shared.redis_client import kds_channel, publish_event, revoke_jti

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


def _make_jwt(
    *,
    tenant_id: UUID,
    user_id: UUID | None = None,
    role: str = "waiter",
    jti: str | None = None,
    expires_delta: timedelta = timedelta(minutes=15),
    secret: str = TEST_JWT_SECRET,
) -> tuple[str, str]:
    now = datetime.now(UTC)
    token_jti = jti or str(uuid4())
    payload = {
        "sub": str(user_id or uuid4()),
        "tenant_id": str(tenant_id),
        "role": role,
        "type": "access",
        "jti": token_jti,
        "iat": int(now.timestamp()),
        "exp": int((now + expires_delta).timestamp()),
    }
    return jwt.encode(payload, secret, algorithm="HS256"), token_jti


class _SlowUnsubscribePubSub(_FakePubSub):
    """PubSub double whose unsubscribe sleeps briefly and can inject a transient error."""

    def __init__(
        self,
        owner: _Day14FaultyRedis,
        *,
        ignore_subscribe_messages: bool = True,
    ) -> None:
        super().__init__(owner, ignore_subscribe_messages=ignore_subscribe_messages)
        self._faulty_owner = owner

    async def unsubscribe(self, *channels: str) -> None:
        await asyncio.sleep(self._faulty_owner.unsubscribe_delay)
        await super().unsubscribe(*channels)

    async def get_message(
        self,
        *,
        ignore_subscribe_messages: bool = True,
        timeout: float = 0.0,  # noqa: ASYNC109 - mirrors redis.asyncio PubSub API
    ) -> dict[str, Any] | None:
        if self._faulty_owner.remaining_poll_errors > 0:
            self._faulty_owner.remaining_poll_errors -= 1
            raise ConnectionError("Simulated Redis Pub/Sub disconnect")
        return await super().get_message(
            ignore_subscribe_messages=ignore_subscribe_messages,
            timeout=timeout,
        )


class _Day14FaultyRedis(FakePubSubRedis):
    def __init__(self, *, unsubscribe_delay: float = 0.04, remaining_poll_errors: int = 0) -> None:
        super().__init__(healthy=True)
        self.unsubscribe_delay = unsubscribe_delay
        self.remaining_poll_errors = remaining_poll_errors

    def pubsub(self, *, ignore_subscribe_messages: bool = True) -> _SlowUnsubscribePubSub:
        sub = _SlowUnsubscribePubSub(self, ignore_subscribe_messages=ignore_subscribe_messages)
        self.subscribers.add(sub)
        return sub


class _FakeResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _FakeResult:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)


class _FakeSnapshotSession:
    """In-memory session double honoring tenant_id scoping for /api/v1/orders/snapshot."""

    def __init__(
        self,
        *,
        tables: list[Any],
        menu_items: list[Any],
        orders: list[Any],
    ) -> None:
        self._tables = {t.id: t for t in tables}
        self._menu_items = list(menu_items)
        self._orders = list(orders)

    async def execute(self, stmt: Any) -> _FakeResult:
        desc = stmt.column_descriptions
        sql_lower = str(stmt).lower()
        assert "tenant_id" in sql_lower

        params = stmt.compile().params
        tenant_id = next(
            (val for key, val in params.items() if "tenant_id" in key and isinstance(val, UUID)),
            None,
        )
        if tenant_id is None:
            for val in params.values():
                if isinstance(val, UUID):
                    tenant_id = val
                    break

        first_entity = desc[0].get("entity")
        names = [col.get("name") for col in desc]

        if (
            len(desc) == 1
            and first_entity is not None
            and first_entity.__name__ == "RestaurantTable"
        ):
            matched = [t for t in self._tables.values() if t.tenant_id == tenant_id]
            matched.sort(key=lambda t: (t.table_number, str(t.id)))
            return _FakeResult(matched)

        if names == ["table_id", "status"]:
            active_statuses = {"pending", "preparing", "ready", "delivered"}
            matched_rows = [
                (o.table_id, o.status)
                for o in self._orders
                if o.tenant_id == tenant_id and o.bill_id is None and o.status in active_statuses
            ]
            return _FakeResult(matched_rows)

        if len(desc) == 1 and first_entity is not None and first_entity.__name__ == "MenuItem":
            matched_menu = [m for m in self._menu_items if m.tenant_id == tenant_id]
            matched_menu.sort(key=lambda m: (m.category, m.name, str(m.id)))
            return _FakeResult(matched_menu)

        if len(desc) == 2 and first_entity is not None and first_entity.__name__ == "Order":
            allowed_statuses: set[str] | None = None
            for val in params.values():
                if isinstance(val, (list, tuple, set)):
                    allowed_statuses = {str(s) for s in val}
            matched_orders: list[tuple[Any, Any]] = []
            for order in self._orders:
                if order.tenant_id != tenant_id or order.bill_id is not None:
                    continue
                if allowed_statuses is not None and order.status not in allowed_statuses:
                    continue
                table = self._tables.get(order.table_id)
                if table is not None:
                    matched_orders.append((order, table))
            matched_orders.sort(key=lambda pair: (pair[0].created_at, str(pair[0].id)))
            return _FakeResult(matched_orders)

        raise AssertionError(f"Unexpected statement in snapshot test: {desc}")


# ---------------------------------------------------------------------------
# 1. Shared CORS Policy Tests Across All 5 Services
# ---------------------------------------------------------------------------


def test_cors_origin_normalization_and_same_host_matching() -> None:
    assert normalize_origin(" HTTPS://LocalHost/ ") == "https://localhost"
    assert parse_cors_origins("https://localhost/, http://localhost:5173, https://localhost") == [
        "https://localhost",
        "http://localhost:5173",
    ]

    allowlist = ["https://localhost", "http://localhost:5173"]
    assert is_origin_allowed("https://localhost/", allowed_origins=allowlist) is True
    assert is_origin_allowed("https://evil.example", allowed_origins=allowlist) is False
    assert is_origin_allowed("null", allowed_origins=allowlist) is False

    # Same-host check supports LAN IP behind single-origin Nginx TLS proxy
    assert (
        is_origin_allowed(
            "https://192.168.1.42",
            allowed_origins=allowlist,
            request_host="192.168.1.42:443",
        )
        is True
    )
    assert (
        is_origin_allowed(
            "https://192.168.1.99",
            allowed_origins=allowlist,
            request_host="192.168.1.42",
        )
        is False
    )
    # Optional regex allowlist matches preview/staging origin cleanly
    assert (
        is_origin_allowed(
            "https://preview-42.restaurant.local",
            allowed_origins=allowlist,
            allowed_origin_regex=r"^https://preview-\d+\.restaurant\.local$",
        )
        is True
    )


@pytest.mark.parametrize(
    ("service_dir", "settings_attr", "probe_path"),
    [
        ("auth-service", "AuthServiceSettings", "/api/v1/auth/healthz"),
        ("menu-stock-service", "MenuStockServiceSettings", "/api/v1/menu/healthz"),
        ("order-service", "OrderServiceSettings", "/api/v1/orders/healthz"),
        ("billing-reports-service", "BillingReportsServiceSettings", "/api/v1/bills/healthz"),
        ("realtime-gateway", "RealtimeGatewaySettings", "/ws/healthz"),
    ],
)
def test_all_five_services_cors_preflight_headers_and_disallowed_origin(
    service_dir: str,
    settings_attr: str,
    probe_path: str,
) -> None:
    _, main_mod, settings_cls = _load_service(service_dir, settings_attr)
    kwargs: dict[str, Any] = {
        "jwt_secret_key": TEST_JWT_SECRET,
        "cors_origins": "https://localhost/, http://localhost:5173",
    }
    if service_dir in {"auth-service", "menu-stock-service", "order-service"}:
        kwargs["qr_token_secret_key"] = TEST_QR_SECRET
    settings = settings_cls(**kwargs)

    redis = FakePubSubRedis() if service_dir == "realtime-gateway" else InMemoryRedis()
    create_kwargs: dict[str, Any] = {"redis_client": redis}
    if service_dir != "realtime-gateway":
        create_kwargs["db_checker"] = lambda: asyncio.sleep(0, result=True)

    app = main_mod.create_app(settings, **create_kwargs)

    with TestClient(app) as client:
        allowed_preflight = client.options(
            probe_path,
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": (
                    "Authorization,Idempotency-Key,Content-Type,X-Request-ID"
                ),
            },
        )
        assert allowed_preflight.status_code == 200
        assert allowed_preflight.headers["access-control-allow-origin"] == "http://localhost:5173"
        assert allowed_preflight.headers["access-control-allow-credentials"] == "true"

        allow_headers_lower = {
            h.strip().lower()
            for h in allowed_preflight.headers["access-control-allow-headers"].split(",")
        }
        for required_header in CORS_ALLOW_HEADERS:
            assert required_header.lower() in allow_headers_lower

        get_res = client.get(probe_path, headers={"Origin": "https://localhost"})
        assert get_res.status_code == 200
        assert get_res.headers["access-control-allow-origin"] == "https://localhost"
        expose_lower = {
            h.strip().lower()
            for h in get_res.headers["access-control-expose-headers"].split(",")
        }
        for exposed in CORS_EXPOSE_HEADERS:
            assert exposed.lower() in expose_lower

        evil_preflight = client.options(
            probe_path,
            headers={
                "Origin": "https://attacker.example",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert "access-control-allow-origin" not in evil_preflight.headers


def test_order_service_middleware_error_includes_cors_headers() -> None:
    _, main_mod, settings_cls = _load_service("order-service", "OrderServiceSettings")
    settings = settings_cls(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET)
    app = main_mod.create_app(
        settings,
        redis_client=InMemoryRedis(),
        db_checker=lambda: asyncio.sleep(0, result=True),
    )

    tenant_id = uuid4()
    waiter_token, _ = _make_jwt(tenant_id=tenant_id, role="waiter")

    with TestClient(app) as client:
        res = client.post(
            "/api/v1/orders",
            json={
                "table_id": str(uuid4()),
                "items": [{"menu_item_id": str(uuid4()), "quantity": 1}],
            },
            headers={
                "Authorization": f"Bearer {waiter_token}",
                "Origin": "http://localhost:5173",
            },
        )
        assert res.status_code == 400
        assert res.headers["access-control-allow-origin"] == "http://localhost:5173"


# ---------------------------------------------------------------------------
# 2. WebSocket Reconnect Edge Cases (realtime-gateway)
# ---------------------------------------------------------------------------


def test_ws_origin_validation_blocks_foreign_origin_and_allows_lan_same_host() -> None:
    _, main_mod, settings_cls = _load_service("realtime-gateway", "RealtimeGatewaySettings")
    settings = settings_cls(jwt_secret_key=TEST_JWT_SECRET)
    redis = FakePubSubRedis()
    app = main_mod.create_app(settings, redis_client=redis)

    tenant_id = uuid4()
    token, _ = _make_jwt(tenant_id=tenant_id, role="waiter")

    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect) as bad_origin_exc:
            with client.websocket_connect(
                f"/ws?token={token}&channels=tables",
                headers={"Origin": "https://evil.example", "Host": "localhost"},
            ):
                pass
        assert bad_origin_exc.value.code == 4403

        with client.websocket_connect(
            f"/ws?token={token}&channels=tables",
            headers={"Origin": "https://localhost", "Host": "localhost"},
        ) as ws_local:
            assert ws_local.receive_json()["type"] == "connected"

        with client.websocket_connect(
            f"/ws?token={token}&channels=tables",
            headers={"Origin": "https://192.168.1.50", "X-Forwarded-Host": "192.168.1.50"},
        ) as ws_lan:
            assert ws_lan.receive_json()["type"] == "connected"


def test_ws_expired_jwt_and_mid_session_ping_revalidation(monkeypatch: pytest.MonkeyPatch) -> None:
    _, main_mod, settings_cls = _load_service("realtime-gateway", "RealtimeGatewaySettings")
    auth_mod = importlib.import_module("app.auth")
    settings = settings_cls(jwt_secret_key=TEST_JWT_SECRET)
    redis = FakePubSubRedis()
    app = main_mod.create_app(settings, redis_client=redis)

    tenant_id = uuid4()
    expired_token, _ = _make_jwt(
        tenant_id=tenant_id,
        role="waiter",
        expires_delta=timedelta(minutes=-5),
    )
    active_token, active_jti = _make_jwt(
        tenant_id=tenant_id,
        role="waiter",
        expires_delta=timedelta(minutes=15),
    )

    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect) as expired_exc:
            with client.websocket_connect(f"/ws?token={expired_token}&channels=tables") as ws:
                ws.receive_json()
        assert expired_exc.value.code == 4401

        # Mid-session JTI revocation detected cleanly on ping heartbeat
        with pytest.raises(WebSocketDisconnect) as revoked_exc:
            with client.websocket_connect(f"/ws?token={active_token}&channels=tables") as ws:
                assert ws.receive_json()["type"] == "connected"
                assert client.portal is not None
                client.portal.call(revoke_jti, redis, active_jti, 300)
                ws.send_json({"type": "ping"})
                ws.receive_json()
        assert revoked_exc.value.code == 4401

        # Mid-session token expiration detected cleanly on ping heartbeat
        expiring_token, _ = _make_jwt(
            tenant_id=tenant_id,
            role="chef",
            expires_delta=timedelta(minutes=5),
        )
        real_time = auth_mod.time.time
        with pytest.raises(WebSocketDisconnect) as ping_exp_exc:
            with client.websocket_connect(f"/ws?token={expiring_token}&channels=kds") as ws:
                assert ws.receive_json()["type"] == "connected"
                monkeypatch.setattr(auth_mod.time, "time", lambda: real_time() + 600)
                ws.send_json({"type": "ping"})
                ws.receive_json()
        assert ping_exp_exc.value.code == 4401


def test_ws_rapid_reconnect_and_pubsub_recovery_notice() -> None:
    _, main_mod, settings_cls = _load_service("realtime-gateway", "RealtimeGatewaySettings")
    settings = settings_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        ws_pubsub_poll_timeout_seconds=0.01,
        ws_pubsub_reconnect_delay_seconds=0.02,
    )
    redis = _Day14FaultyRedis(unsubscribe_delay=0.04, remaining_poll_errors=0)
    app = main_mod.create_app(settings, redis_client=redis)

    tenant_id = uuid4()
    tok_chef, _ = _make_jwt(tenant_id=tenant_id, role="chef")

    with TestClient(app) as client:
        # 1. Connect then disconnect and immediately reconnect before unsubscribe() finishes.
        with client.websocket_connect(f"/ws?token={tok_chef}&channels=kds&client_id=kds-1") as ws1:
            assert ws1.receive_json()["type"] == "connected"

        with client.websocket_connect(f"/ws?token={tok_chef}&channels=kds&client_id=kds-1") as ws2:
            assert ws2.receive_json()["type"] == "connected"
            assert client.portal is not None
            client.portal.call(
                publish_event,
                redis,
                kds_channel(tenant_id),
                {
                    "event": "new_order",
                    "tenant_id": str(tenant_id),
                    "order_id": str(uuid4()),
                    "table_id": str(uuid4()),
                    "table_number": 4,
                    "source": "waiter",
                    "items": [],
                    "created_at": "2026-12-16T18:00:00Z",
                },
            )
            client.portal.call(asyncio.sleep, 0.08)
            ws2.send_json({"type": "ping"})
            frames: list[dict[str, Any]] = []
            while True:
                msg = ws2.receive_json()
                frames.append(msg)
                if msg.get("type") == "pong":
                    break
            assert any(f.get("event") == "new_order" for f in frames)

            # 2. Simulate transient Pub/Sub error -> client receives resync_required on recovery.
            redis.remaining_poll_errors = 1
            client.portal.call(asyncio.sleep, 0.08)
            ws2.send_json({"type": "ping"})
            recovery_frames: list[dict[str, Any]] = []
            while True:
                msg = ws2.receive_json()
                recovery_frames.append(msg)
                if msg.get("type") == "pong":
                    break
            assert any(
                f.get("type") == "resync_required" and f.get("reason") == "pubsub_reconnected"
                for f in recovery_frames
            )


def test_ws_client_id_supersedes_same_session_but_keeps_other_tabs_and_handles_binary() -> None:
    _, main_mod, settings_cls = _load_service("realtime-gateway", "RealtimeGatewaySettings")
    settings = settings_cls(jwt_secret_key=TEST_JWT_SECRET, ws_pubsub_poll_timeout_seconds=0.01)
    redis = FakePubSubRedis()
    app = main_mod.create_app(settings, redis_client=redis)

    tenant_id = uuid4()
    user_id = uuid4()
    tok1, _ = _make_jwt(tenant_id=tenant_id, user_id=user_id, role="chef")
    tok2, _ = _make_jwt(tenant_id=tenant_id, user_id=user_id, role="chef")

    with TestClient(app) as client:
        with (
            client.websocket_connect(f"/ws?token={tok1}&channels=kds&client_id=tab-a") as ws_a_old,
            client.websocket_connect(f"/ws?token={tok1}&channels=kds&client_id=tab-b") as ws_b,
        ):
            assert ws_a_old.receive_json()["type"] == "connected"
            assert ws_b.receive_json()["type"] == "connected"

            with client.websocket_connect(
                f"/ws?token={tok2}&channels=kds&client_id=tab-a"
            ) as ws_a_new:
                assert ws_a_new.receive_json()["type"] == "connected"

                with pytest.raises(WebSocketDisconnect) as old_close:
                    ws_a_old.receive_json()
                assert old_close.value.code == 1000

                # Binary frame and malformed text on active socket must not crash receive loop
                ws_a_new.send_bytes(b"\x01\x02\x03")
                ws_a_new.send_text("not-json")
                ws_a_new.send_json({"type": "ping"})
                assert ws_a_new.receive_json()["type"] == "pong"

                # Tab B stays subscribed alongside new Tab A
                assert client.portal is not None
                client.portal.call(
                    publish_event,
                    redis,
                    kds_channel(tenant_id),
                    {
                        "event": "new_order",
                        "tenant_id": str(tenant_id),
                        "order_id": str(uuid4()),
                        "table_id": str(uuid4()),
                        "table_number": 7,
                        "source": "qr",
                        "items": [],
                        "created_at": "2026-12-16T18:05:00Z",
                    },
                )
                client.portal.call(asyncio.sleep, 0.05)

                ws_b.send_json({"type": "ping"})
                b_msgs: list[dict[str, Any]] = []
                while True:
                    m = ws_b.receive_json()
                    b_msgs.append(m)
                    if m.get("type") == "pong":
                        break
                assert any(m.get("event") == "new_order" for m in b_msgs)


# ---------------------------------------------------------------------------
# 3. Initial Snapshot / State Resync Endpoint (/api/v1/orders/snapshot)
# ---------------------------------------------------------------------------


def _build_snapshot_dataset() -> tuple[UUID, UUID, list[Any], list[Any], list[Any]]:
    now = datetime.now(UTC)
    tenant_a = uuid4()
    tenant_b = uuid4()

    t_a1 = SimpleNamespace(
        id=uuid4(),
        tenant_id=tenant_a,
        table_number=1,
        name="Masa 1",
        capacity=4,
        status=TableStatus.EMPTY.value,
        qr_version=1,
        updated_at=now,
    )
    t_a2 = SimpleNamespace(
        id=uuid4(),
        tenant_id=tenant_a,
        table_number=2,
        name="Masa 2",
        capacity=2,
        status=TableStatus.AWAITING_ORDER.value,
        qr_version=2,
        updated_at=now,
    )
    t_b1 = SimpleNamespace(
        id=uuid4(),
        tenant_id=tenant_b,
        table_number=1,
        name="Tenant B Masa",
        capacity=6,
        status=TableStatus.OCCUPIED.value,
        qr_version=1,
        updated_at=now,
    )

    m_a1 = SimpleNamespace(
        id=uuid4(),
        tenant_id=tenant_a,
        name="Adana Kebap",
        category="Mains",
        description="Spicy lamb",
        price=Decimal("240.00"),
        stock_qty=8,
        is_available=True,
        updated_at=now,
    )
    m_a2 = SimpleNamespace(
        id=uuid4(),
        tenant_id=tenant_a,
        name="Baklava",
        category="Desserts",
        description=None,
        price=Decimal("120.00"),
        stock_qty=0,
        is_available=True,
        updated_at=now,
    )
    m_b1 = SimpleNamespace(
        id=uuid4(),
        tenant_id=tenant_b,
        name="B-Secret Dish",
        category="Mains",
        description=None,
        price=Decimal("300.00"),
        stock_qty=5,
        is_available=True,
        updated_at=now,
    )

    ord_pending = SimpleNamespace(
        id=uuid4(),
        tenant_id=tenant_a,
        table_id=t_a2.id,
        bill_id=None,
        source=OrderSource.WAITER.value,
        status=OrderStatus.PENDING.value,
        created_at=now - timedelta(minutes=2),
        items=[
            SimpleNamespace(
                id=uuid4(),
                menu_item_id=m_a1.id,
                item_name="Adana Kebap",
                quantity=2,
                notes="Az acili",
                created_at=now - timedelta(minutes=2),
            )
        ],
    )
    ord_ready = SimpleNamespace(
        id=uuid4(),
        tenant_id=tenant_a,
        table_id=t_a2.id,
        bill_id=None,
        source=OrderSource.QR.value,
        status=OrderStatus.READY.value,
        created_at=now - timedelta(minutes=1),
        items=[
            SimpleNamespace(
                id=uuid4(),
                menu_item_id=m_a1.id,
                item_name="Adana Kebap",
                quantity=1,
                notes=None,
                created_at=now - timedelta(minutes=1),
            )
        ],
    )
    ord_closed_paid = SimpleNamespace(
        id=uuid4(),
        tenant_id=tenant_a,
        table_id=t_a1.id,
        bill_id=uuid4(),
        source=OrderSource.WAITER.value,
        status=OrderStatus.PAID.value,
        created_at=now - timedelta(minutes=10),
        items=[],
    )
    ord_b = SimpleNamespace(
        id=uuid4(),
        tenant_id=tenant_b,
        table_id=t_b1.id,
        bill_id=None,
        source=OrderSource.QR.value,
        status=OrderStatus.PENDING.value,
        created_at=now,
        items=[],
    )

    return (
        tenant_a,
        tenant_b,
        [t_a2, t_a1, t_b1],
        [m_a2, m_a1, m_b1],
        [ord_pending, ord_ready, ord_closed_paid, ord_b],
    )


def test_snapshot_endpoint_rbac_filtering_and_tenant_isolation() -> None:
    _, main_mod, settings_cls = _load_service("order-service", "OrderServiceSettings")
    shared_db = importlib.import_module("shared.db")

    tenant_a, tenant_b, tables, menu_items, orders = _build_snapshot_dataset()
    settings = settings_cls(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET)
    app = main_mod.create_app(settings, redis_client=InMemoryRedis())

    async def _fake_session_override():
        yield _FakeSnapshotSession(tables=tables, menu_items=menu_items, orders=orders)

    app.dependency_overrides[shared_db.get_tenant_db_session] = _fake_session_override

    waiter_tok, _ = _make_jwt(tenant_id=tenant_a, role=UserRole.WAITER.value)
    chef_tok, _ = _make_jwt(tenant_id=tenant_a, role=UserRole.CHEF.value)
    cashier_tok, _ = _make_jwt(tenant_id=tenant_a, role=UserRole.CASHIER.value)
    manager_tok, _ = _make_jwt(tenant_id=tenant_a, role=UserRole.MANAGER.value)
    tenant_b_mgr_tok, _ = _make_jwt(tenant_id=tenant_b, role=UserRole.MANAGER.value)

    with TestClient(app) as client:
        # Unauthenticated rejected
        assert client.get("/api/v1/orders/snapshot").status_code == 401

        # Waiter receives tables + menu + ready_orders (no kds_orders)
        waiter_res = client.get(
            "/api/v1/orders/snapshot",
            headers={"Authorization": f"Bearer {waiter_tok}"},
        )
        assert waiter_res.status_code == 200
        waiter_body = waiter_res.json()
        assert waiter_body["tenant_id"] == str(tenant_a)
        assert waiter_body["role"] == "waiter"
        assert set(waiter_body["channels"]) == {"tables", "kds"}
        assert waiter_body["kds_orders"] == []
        assert len(waiter_body["ready_orders"]) == 1
        assert [t["table_number"] for t in waiter_body["tables"]] == [1, 2]
        assert waiter_body["tables"][1]["active_order_count"] == 2
        assert waiter_body["tables"][1]["ready_order_count"] == 1
        assert waiter_body["tables"][1]["unready_order_count"] == 1
        assert [m["name"] for m in waiter_body["menu_items"]] == ["Baklava", "Adana Kebap"]
        assert waiter_body["menu_items"][0]["is_sold_out"] is True
        assert waiter_body["menu_items"][1]["is_sold_out"] is False

        # Chef receives only kds_orders and is blocked from requesting tables
        chef_res = client.get(
            "/api/v1/orders/snapshot",
            headers={"Authorization": f"Bearer {chef_tok}"},
        )
        assert chef_res.status_code == 200
        chef_body = chef_res.json()
        assert chef_body["channels"] == ["kds"]
        assert chef_body["tables"] == []
        assert chef_body["menu_items"] == []
        assert chef_body["ready_orders"] == []
        assert len(chef_body["kds_orders"]) == 1
        assert chef_body["kds_orders"][0]["status"] == "pending"

        assert (
            client.get(
                "/api/v1/orders/snapshot?channels=tables",
                headers={"Authorization": f"Bearer {chef_tok}"},
            ).status_code
            == 403
        )
        assert (
            client.get(
                "/api/v1/orders/snapshot?channels=billing",
                headers={"Authorization": f"Bearer {manager_tok}"},
            ).status_code
            == 403
        )

        # Cashier receives tables + ready_orders (no menu_items / kds_orders)
        cashier_res = client.get(
            "/api/v1/orders/snapshot",
            headers={"Authorization": f"Bearer {cashier_tok}"},
        )
        assert cashier_res.status_code == 200
        cashier_body = cashier_res.json()
        assert len(cashier_body["tables"]) == 2
        assert len(cashier_body["ready_orders"]) == 1
        assert cashier_body["menu_items"] == []
        assert cashier_body["kds_orders"] == []

        # Manager sees full operational view and can filter to a single channel
        mgr_res = client.get(
            "/api/v1/orders/snapshot",
            headers={"Authorization": f"Bearer {manager_tok}"},
        )
        assert mgr_res.status_code == 200
        mgr_body = mgr_res.json()
        assert len(mgr_body["tables"]) == 2
        assert len(mgr_body["menu_items"]) == 2
        assert len(mgr_body["kds_orders"]) == 1
        assert len(mgr_body["ready_orders"]) == 1

        mgr_tables_only = client.get(
            "/api/v1/orders/snapshot?channels=tables",
            headers={"Authorization": f"Bearer {manager_tok}"},
        )
        assert mgr_tables_only.status_code == 200
        assert mgr_tables_only.json()["channels"] == ["tables"]
        assert len(mgr_tables_only.json()["tables"]) == 2
        assert mgr_tables_only.json()["kds_orders"] == []
        assert mgr_tables_only.json()["ready_orders"] == []

        # Cross-tenant isolation: Tenant B manager sees zero Tenant A resources
        tenant_b_res = client.get(
            "/api/v1/orders/snapshot",
            headers={"Authorization": f"Bearer {tenant_b_mgr_tok}"},
        )
        assert tenant_b_res.status_code == 200
        tenant_b_body = tenant_b_res.json()
        assert tenant_b_body["tenant_id"] == str(tenant_b)
        assert [t["name"] for t in tenant_b_body["tables"]] == ["Tenant B Masa"]
        assert [m["name"] for m in tenant_b_body["menu_items"]] == ["B-Secret Dish"]
        assert len(tenant_b_body["kds_orders"]) == 1
