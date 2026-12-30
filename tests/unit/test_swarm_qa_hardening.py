"""Regression unit tests for Swarm QA Round 1 hardening fixes (P0/P1/P2)."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from starlette.websockets import WebSocketDisconnect
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis
from tests.unit.test_realtime_gateway_day09 import FakePubSubRedis

from shared.config import BaseServiceSettings
from shared.models import (
    Order,
    RestaurantTable,
    TableStatus,
    Tenant,
    User,
    UserRole,
)
from shared.redis_client import (
    SESSION_REVOKED_CHANNEL,
    kds_channel,
    publish_event,
    publish_session_revocation,
    revoke_user_sessions,
)
from shared.security import create_access_token, hash_password

ROOT_DIR = Path(__file__).resolve().parents[2]


def _load_service(service_dir: str, settings_attr: str) -> tuple[Any, Any, type[Any]]:
    service_path = ROOT_DIR / "services" / service_dir
    for name in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
        sys.modules.pop(name, None)
    sys.path.insert(0, str(service_path))
    try:
        config_mod = importlib.import_module("app.config")
        main_mod = importlib.import_module("app.main")
        return config_mod, main_mod, getattr(config_mod, settings_attr)
    finally:
        if sys.path and sys.path[0] == str(service_path):
            sys.path.pop(0)


class _ScalarResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None


class _FakeAuthSession:
    def __init__(self, tenant: Tenant, users: dict[UUID, User]) -> None:
        self.tenant = tenant
        self.users = users
        self.committed = False

    async def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> _ScalarResult:
        sql = str(stmt)
        if "set_config('app.tenant_id'" in sql or "INSERT INTO audit_logs" in sql:
            return _ScalarResult([])
        desc = getattr(stmt, "column_descriptions", None) or []
        entity = desc[0].get("entity") if desc else None
        if entity is User:
            bound = list(stmt.compile().params.values())
            for val in bound:
                if isinstance(val, UUID) and val in self.users:
                    return _ScalarResult([self.users[val]])
            return _ScalarResult([])
        if entity is Tenant:
            return _ScalarResult([self.tenant])
        return _ScalarResult([])

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.committed = True

    async def __aenter__(self) -> _FakeAuthSession:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    @asynccontextmanager
    async def begin(self) -> Any:
        yield self


class _FakeTableGuardSession:
    def __init__(self, table: RestaurantTable, open_order_id: UUID | None) -> None:
        self.table = table
        self.open_order_id = open_order_id

    async def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> _ScalarResult:
        sql = str(stmt)
        if "set_config('app.tenant_id'" in sql:
            return _ScalarResult([])
        desc = getattr(stmt, "column_descriptions", None) or []
        first = desc[0] if desc else {}
        if first.get("entity") is RestaurantTable:
            return _ScalarResult([self.table])
        if first.get("entity") is Order or "FROM orders" in sql:
            return _ScalarResult([self.open_order_id] if self.open_order_id else [])
        raise AssertionError(f"Unexpected query: {sql}")

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def __aenter__(self) -> _FakeTableGuardSession:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    @asynccontextmanager
    async def begin(self) -> Any:
        yield self


@pytest.mark.asyncio
async def test_p0_anonymize_staff_user_revokes_api_and_publishes_ws_cutoff() -> None:
    """P0 #1: KVKK anonymization writes user_revoked_after, publishes control event, blocks API."""
    now = datetime.now(UTC)
    tenant = Tenant(id=uuid4(), slug="bistro", name="Bistro", currency="TRY", is_active=True)
    manager = User(
        id=uuid4(),
        tenant_id=tenant.id,
        full_name="Manager",
        email="mgr@bistro.local",
        password_hash=hash_password("DemoPass123!"),
        role=UserRole.MANAGER.value,
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    waiter = User(
        id=uuid4(),
        tenant_id=tenant.id,
        full_name="Temp Waiter",
        email="temp@bistro.local",
        password_hash=hash_password("DemoPass123!"),
        role=UserRole.WAITER.value,
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    session = _FakeAuthSession(tenant, {manager.id: manager, waiter.id: waiter})
    redis = InMemoryRedis(healthy=True)

    _, auth_main, auth_settings_cls = _load_service("auth-service", "AuthServiceSettings")
    cfg = auth_settings_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    app = auth_main.create_app(cfg, redis_client=redis, db_session_factory=lambda: session)

    mgr_tok = create_access_token(
        user_id=manager.id, tenant_id=tenant.id, role=UserRole.MANAGER, settings=cfg
    )
    waiter_tok = create_access_token(
        user_id=waiter.id, tenant_id=tenant.id, role=UserRole.WAITER, settings=cfg
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://auth-test") as client:
        me_before = await client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {waiter_tok}"},
        )
        assert me_before.status_code == 200

        anon_res = await client.delete(
            f"/api/v1/auth/users/{waiter.id}",
            headers={"Authorization": f"Bearer {mgr_tok}"},
        )
        assert anon_res.status_code == 200
        assert session.committed is True
        assert f"user_revoked_after:{waiter.id}" in redis.store
        assert any(
            ch == SESSION_REVOKED_CHANNEL
            and json.loads(msg).get("user_id") == str(waiter.id)
            for ch, msg in redis.published
        )

        # Anonymized user's existing access JWT must immediately fail with 401
        me_after = await client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {waiter_tok}"},
        )
        assert me_after.status_code == 401


def test_p1_ws_proactive_disconnect_on_logout_and_anonymize_and_oversized_frame() -> None:
    """P0 #1, P1 #2, P1 #3, P2 #16: proactive 4401 disconnect, exact close codes, 1009 cap."""
    _, gw_main, gw_settings_cls = _load_service("realtime-gateway", "RealtimeGatewaySettings")
    cfg = gw_settings_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        ws_pubsub_poll_timeout_seconds=0.01,
        ws_max_message_bytes=512,
    )
    redis = FakePubSubRedis(healthy=True)
    app = gw_main.create_app(cfg, redis_client=redis)

    token_cfg = BaseServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    tenant_id = uuid4()
    waiter_id = uuid4()
    waiter_tok = create_access_token(
        user_id=waiter_id, tenant_id=tenant_id, role=UserRole.WAITER, settings=token_cfg
    )
    chef_tok = create_access_token(
        user_id=uuid4(), tenant_id=tenant_id, role=UserRole.CHEF, settings=token_cfg
    )

    with TestClient(app) as client:
        assert client.portal is not None

        # P1 #2: open socket proactively closed with 4401 on control:session_revoked (user cutoff)
        with client.websocket_connect(f"/ws?token={waiter_tok}&channels=tables") as ws:
            assert ws.receive_json()["type"] == "connected"

            async def _revoke_and_publish() -> None:
                cutoff = await revoke_user_sessions(redis, waiter_id, 300)
                await publish_session_revocation(redis, user_id=waiter_id, revoked_after=cutoff)
                await asyncio.sleep(0.05)

            client.portal.call(_revoke_and_publish)
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_json()
            assert exc.value.code == 4401

        # New WS handshake after user revocation fails with real 4401 close code
        with pytest.raises(WebSocketDisconnect) as exc_new:
            with client.websocket_connect(f"/ws?token={waiter_tok}&channels=tables") as ws_new:
                ws_new.receive_json()
        assert exc_new.value.code == 4401

        # P1 #3: forbidden channel returns real 4403 close code
        with pytest.raises(WebSocketDisconnect) as exc_4403:
            with client.websocket_connect(f"/ws?token={chef_tok}&channels=tables") as ws_4403:
                ws_4403.receive_json()
        assert exc_4403.value.code == 4403

        # P2 #16: oversized text frame closes with 1009
        with client.websocket_connect(f"/ws?token={chef_tok}&channels=kds") as ws_big:
            assert ws_big.receive_json()["type"] == "connected"
            ws_big.send_text("x" * 1024)
            with pytest.raises(WebSocketDisconnect) as exc_1009:
                ws_big.receive_json()
            assert exc_1009.value.code == 1009


def test_p1_order_schemas_reject_quantity_overflow_and_nul_bytes() -> None:
    """P1 #4 & #5: quantity > 999 and NUL bytes in notes/reason fail validation (422)."""
    order_path = ROOT_DIR / "services" / "order-service"
    for name in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
        sys.modules.pop(name, None)
    sys.path.insert(0, str(order_path))
    try:
        schemas = importlib.import_module("app.schemas")
    finally:
        if sys.path and sys.path[0] == str(order_path):
            sys.path.pop(0)

    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        schemas.OrderItemIn(menu_item_id=uuid4(), quantity=2147483648)

    with pytest.raises(ValidationError):
        schemas.OrderItemIn(menu_item_id=uuid4(), quantity=1, notes="no onion\x00drop")

    with pytest.raises(ValidationError):
        schemas.OrderCancelRequest(reason="mistake\x00bad")

    valid = schemas.OrderItemIn(menu_item_id=uuid4(), quantity=2, notes="Extra spicy")
    assert valid.quantity == 2


@pytest.mark.asyncio
async def test_p1_table_force_empty_blocked_when_open_orders_exist() -> None:
    """P1 #6: PATCH table -> empty returns 409 when active unpaid order exists, 200 when clear."""
    now = datetime.now(UTC)
    tenant_id = uuid4()
    table = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant_id,
        table_number=3,
        name="Table 3",
        capacity=4,
        status=TableStatus.AWAITING_ORDER.value,
        qr_version=1,
        created_at=now,
        updated_at=now,
    )
    _, menu_main, menu_settings_cls = _load_service(
        "menu-stock-service", "MenuStockServiceSettings"
    )
    cfg = menu_settings_cls(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET)
    redis = InMemoryRedis(healthy=True)
    waiter_tok = create_access_token(
        user_id=uuid4(), tenant_id=tenant_id, role=UserRole.WAITER, settings=cfg
    )

    blocked_app = menu_main.create_app(
        cfg,
        redis_client=redis,
        db_session_factory=lambda: _FakeTableGuardSession(table, open_order_id=uuid4()),
    )
    async with AsyncClient(
        transport=ASGITransport(app=blocked_app), base_url="http://menu-test"
    ) as client:
        res_409 = await client.patch(
            f"/api/v1/tables/{table.id}",
            headers={"Authorization": f"Bearer {waiter_tok}"},
            json={"status": "empty"},
        )
        assert res_409.status_code == 409
        assert table.status == TableStatus.AWAITING_ORDER.value

    clear_app = menu_main.create_app(
        cfg,
        redis_client=redis,
        db_session_factory=lambda: _FakeTableGuardSession(table, open_order_id=None),
    )
    async with AsyncClient(
        transport=ASGITransport(app=clear_app), base_url="http://menu-test"
    ) as client:
        res_200 = await client.patch(
            f"/api/v1/tables/{table.id}",
            headers={"Authorization": f"Bearer {waiter_tok}"},
            json={"status": "empty"},
        )
        assert res_200.status_code == 200
        assert res_200.json()["status"] == "empty"


@pytest.mark.asyncio
async def test_p2_invalid_qr_order_without_idempotency_key_returns_401() -> None:
    """P2 #15: POST /api/v1/qr/badtoken/orders without Idempotency-Key returns 401 (not 400)."""
    _, order_main, order_settings_cls = _load_service("order-service", "OrderServiceSettings")
    cfg = order_settings_cls(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET)
    app = order_main.create_app(cfg, redis_client=InMemoryRedis(healthy=True))

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://order-test"
    ) as client:
        res = await client.post(
            "/api/v1/qr/badtoken/orders",
            json={"items": [{"menu_item_id": str(uuid4()), "quantity": 1}]},
        )
        assert res.status_code == 401


def test_p1_order_preparing_fanout_to_chef_manager_waiter_only() -> None:
    """P1 #7: order_preparing fans out to chef, manager, waiter — not cashier or other tenant."""
    _, gw_main, gw_settings_cls = _load_service("realtime-gateway", "RealtimeGatewaySettings")
    cfg = gw_settings_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        ws_pubsub_poll_timeout_seconds=0.01,
    )
    redis = FakePubSubRedis(healthy=True)
    app = gw_main.create_app(cfg, redis_client=redis)

    token_cfg = BaseServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    tenant_a = uuid4()
    tenant_b = uuid4()
    tok_chef = create_access_token(
        user_id=uuid4(), tenant_id=tenant_a, role=UserRole.CHEF, settings=token_cfg
    )
    tok_waiter = create_access_token(
        user_id=uuid4(), tenant_id=tenant_a, role=UserRole.WAITER, settings=token_cfg
    )
    tok_cashier = create_access_token(
        user_id=uuid4(), tenant_id=tenant_a, role=UserRole.CASHIER, settings=token_cfg
    )
    tok_b_chef = create_access_token(
        user_id=uuid4(), tenant_id=tenant_b, role=UserRole.CHEF, settings=token_cfg
    )

    def _drain_until_pong(ws: Any) -> list[dict[str, Any]]:
        ws.send_json({"type": "ping"})
        out: list[dict[str, Any]] = []
        while True:
            msg = ws.receive_json()
            if msg.get("type") == "pong":
                return out
            out.append(msg)

    with TestClient(app) as client:
        with (
            client.websocket_connect(f"/ws?token={tok_chef}&channels=kds") as ws_chef,
            client.websocket_connect(f"/ws?token={tok_waiter}&channels=kds,tables") as ws_waiter,
            client.websocket_connect(f"/ws?token={tok_cashier}&channels=kds,tables") as ws_cashier,
            client.websocket_connect(f"/ws?token={tok_b_chef}&channels=kds") as ws_b_chef,
        ):
            for ws in (ws_chef, ws_waiter, ws_cashier, ws_b_chef):
                assert ws.receive_json()["type"] == "connected"

            assert client.portal is not None

            async def _emit() -> None:
                await publish_event(
                    redis,
                    kds_channel(tenant_a),
                    {
                        "event": "order_preparing",
                        "tenant_id": str(tenant_a),
                        "order_id": str(uuid4()),
                        "table_id": str(uuid4()),
                        "table_number": 5,
                        "table_name": "Table 5",
                        "status": "preparing",
                        "timestamp": (datetime.now(UTC) - timedelta(seconds=1))
                        .isoformat()
                        .replace("+00:00", "Z"),
                    },
                )
                await asyncio.sleep(0.05)

            client.portal.call(_emit)
            assert [e["event"] for e in _drain_until_pong(ws_chef)] == ["order_preparing"]
            assert [e["event"] for e in _drain_until_pong(ws_waiter)] == ["order_preparing"]
            assert _drain_until_pong(ws_cashier) == []
            assert _drain_until_pong(ws_b_chef) == []
