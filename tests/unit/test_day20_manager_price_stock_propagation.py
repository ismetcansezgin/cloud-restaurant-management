"""Day 20 offline unit tests for Manager price/stock edits propagating to Waiter & QR views.

Covers `@Nizco07` Day 20 deliverable (`docs/IMPLEMENTATION_PLAN.md`):
- Manager `PATCH /api/v1/menu/{id}` price/name/description edits immediately evict Redis
  `tenant:{tenant_id}:menu`, propagate to Waiter `GET /api/v1/menu` (`Cache-Control: no-store`)
  and Customer QR `GET /api/v1/qr/{token}/menu` (stripping staff-only fields), and are
  snapshotted accurately into Waiter & QR order `unit_price`/`line_total`/`subtotal`.
- Bidirectional cache consistency: cache warmed by QR is evicted by Manager edits and refreshed
  for both Waiter and QR views.
- Manager `PATCH /api/v1/menu/{id}/stock`, `is_available` toggles, and `POST /api/v1/menu`
  propagate to Waiter WS (`stock_updated` in `< 1 s`, excluding other tenants/roles),
  Waiter menu (`available_only=true/false`), Customer QR menu (`is_sold_out`), and order
  sold-out guards (`400 "This item is currently sold out"`).
- Strict RBAC (`403` for non-managers) and multi-tenant cache/data isolation (`404` cross-tenant).
- Static frontend contract alignment on `dev` for Waiter and Customer QR consumers.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID, uuid4

import jwt
import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET
from tests.unit.test_menu_stock_day07 import _InMemoryMenuTableSession
from tests.unit.test_order_day11_qr import _InMemoryQrSession
from tests.unit.test_realtime_gateway_day09 import FakePubSubRedis

from shared.models import MenuItem, RestaurantTable, TableStatus, Tenant, UserRole
from shared.redis_client import menu_cache_key
from shared.security import create_qr_token

ROOT_DIR = Path(__file__).resolve().parents[2]
SOLD_OUT_DETAIL = "This item is currently sold out"
STAFF_ONLY_QR_FIELDS = {"stock_qty", "is_available", "updated_at"}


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


def _make_jwt(*, tenant_id: UUID, role: str, user_id: UUID | None = None) -> str:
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


def _build_fixture_world() -> dict[str, Any]:
    now = datetime.now(UTC)
    tenant_a = Tenant(
        id=uuid4(),
        slug="bistro-istanbul",
        name="Bistro Istanbul",
        currency="TRY",
        is_active=True,
    )
    tenant_b = Tenant(
        id=uuid4(),
        slug="aegean-kitchen",
        name="Aegean Kitchen",
        currency="TRY",
        is_active=True,
    )
    table_a = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant_a.id,
        table_number=1,
        name="Table 1",
        capacity=4,
        status=TableStatus.EMPTY.value,
        qr_version=1,
        created_at=now,
        updated_at=now,
    )
    table_b = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant_b.id,
        table_number=1,
        name="Aegean Table 1",
        capacity=4,
        status=TableStatus.EMPTY.value,
        qr_version=1,
        created_at=now,
        updated_at=now,
    )
    item_a = MenuItem(
        id=uuid4(),
        tenant_id=tenant_a.id,
        name="Adana Kebap",
        category="Main Course",
        description="Charcoal lamb kebab",
        price=Decimal("180.00"),
        stock_qty=10,
        is_available=True,
        created_at=now,
        updated_at=now,
    )
    item_b = MenuItem(
        id=uuid4(),
        tenant_id=tenant_b.id,
        name="Grilled Sea Bass",
        category="Main Course",
        description="Fresh Aegean sea bass",
        price=Decimal("320.00"),
        stock_qty=8,
        is_available=True,
        created_at=now,
        updated_at=now,
    )
    tenants = [tenant_a, tenant_b]
    tables = [table_a, table_b]
    items = [item_a, item_b]

    redis = FakePubSubRedis(healthy=True)
    menu_session = _InMemoryMenuTableSession(tenants, items, tables)
    qr_session = _InMemoryQrSession(tenants, tables, items)

    _, menu_main, menu_settings_cls = _load_service(
        "menu-stock-service", "MenuStockServiceSettings"
    )
    menu_settings = menu_settings_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    menu_app = menu_main.create_app(
        menu_settings,
        redis_client=redis,
        db_session_factory=lambda: menu_session,
    )

    _, order_main, order_settings_cls = _load_service("order-service", "OrderServiceSettings")
    order_settings = order_settings_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    order_app = order_main.create_app(
        order_settings,
        redis_client=redis,
        db_session_factory=lambda: qr_session,
    )

    qr_token_a = create_qr_token(
        tenant_id=tenant_a.id,
        table_id=table_a.id,
        table_number=table_a.table_number,
        qr_version=table_a.qr_version,
        settings=order_settings,
    )
    qr_token_b = create_qr_token(
        tenant_id=tenant_b.id,
        table_id=table_b.id,
        table_number=table_b.table_number,
        qr_version=table_b.qr_version,
        settings=order_settings,
    )

    return {
        "tenant_a": tenant_a,
        "tenant_b": tenant_b,
        "table_a": table_a,
        "table_b": table_b,
        "item_a": item_a,
        "item_b": item_b,
        "redis": redis,
        "menu_app": menu_app,
        "order_app": order_app,
        "qr_token_a": qr_token_a,
        "qr_token_b": qr_token_b,
        "menu_session": menu_session,
        "order_session": qr_session,
    }


@pytest.mark.asyncio
async def test_manager_price_and_metadata_edits_propagate_to_waiter_and_qr_menus_and_orders() -> (
    None
):
    """Price/metadata edits evict shared Redis cache and snapshot into Waiter & QR orders."""
    world = _build_fixture_world()
    tenant_a: Tenant = world["tenant_a"]
    table_a: RestaurantTable = world["table_a"]
    item_a: MenuItem = world["item_a"]
    redis: FakePubSubRedis = world["redis"]
    qr_token_a: str = world["qr_token_a"]

    mgr_hdrs = {"Authorization": f"Bearer {_make_jwt(tenant_id=tenant_a.id, role='manager')}"}
    waiter_hdrs = {"Authorization": f"Bearer {_make_jwt(tenant_id=tenant_a.id, role='waiter')}"}

    async with (
        AsyncClient(
            transport=ASGITransport(app=world["menu_app"]), base_url="http://menu"
        ) as menu_cli,
        AsyncClient(
            transport=ASGITransport(app=world["order_app"]), base_url="http://order"
        ) as order_cli,
    ):
        # Waiter warms shared Redis menu cache
        waiter_initial = await menu_cli.get("/api/v1/menu", headers=waiter_hdrs)
        assert waiter_initial.status_code == 200
        assert waiter_initial.headers.get("cache-control") == "no-store"
        assert menu_cache_key(tenant_a.id) in redis.store
        w_init_item = next(m for m in waiter_initial.json()["items"] if m["id"] == str(item_a.id))
        assert w_init_item["price"] == "180.00"

        # Customer QR reads the warmed cache without exposing staff-only fields
        qr_initial = await order_cli.get(f"/api/v1/qr/{qr_token_a}/menu")
        assert qr_initial.status_code == 200
        qr_init_item = next(m for m in qr_initial.json()["items"] if m["id"] == str(item_a.id))
        assert qr_init_item["price"] == "180.00"
        assert STAFF_ONLY_QR_FIELDS.isdisjoint(qr_init_item.keys())

        # Manager updates price, name, and description
        patch_res = await menu_cli.patch(
            f"/api/v1/menu/{item_a.id}",
            headers=mgr_hdrs,
            json={
                "name": "Adana Kebap Special",
                "description": "Double pistachio charcoal lamb",
                "price": "245.50",
            },
        )
        assert patch_res.status_code == 200
        assert patch_res.json()["price"] == "245.50"
        assert menu_cache_key(tenant_a.id) not in redis.store

        # Both Waiter and QR menus immediately show updated price and metadata
        waiter_after = await menu_cli.get("/api/v1/menu", headers=waiter_hdrs)
        assert waiter_after.status_code == 200
        assert waiter_after.headers.get("cache-control") == "no-store"
        w_item = next(m for m in waiter_after.json()["items"] if m["id"] == str(item_a.id))
        assert w_item["name"] == "Adana Kebap Special"
        assert w_item["description"] == "Double pistachio charcoal lamb"
        assert w_item["price"] == "245.50"

        qr_after = await order_cli.get(f"/api/v1/qr/{qr_token_a}/menu")
        assert qr_after.status_code == 200
        q_item = next(m for m in qr_after.json()["items"] if m["id"] == str(item_a.id))
        assert q_item["name"] == "Adana Kebap Special"
        assert q_item["description"] == "Double pistachio charcoal lamb"
        assert q_item["price"] == "245.50"
        assert STAFF_ONLY_QR_FIELDS.isdisjoint(q_item.keys())

        # Both Waiter and Customer QR orders snapshot the new unit_price & exact subtotal
        waiter_order = await order_cli.post(
            "/api/v1/orders",
            headers={**waiter_hdrs, "Idempotency-Key": str(uuid4())},
            json={
                "table_id": str(table_a.id),
                "items": [{"menu_item_id": str(item_a.id), "quantity": 2}],
            },
        )
        assert waiter_order.status_code == 201, waiter_order.text
        w_body = waiter_order.json()
        assert w_body["items"][0]["unit_price"] == "245.50"
        assert w_body["items"][0]["line_total"] == "491.00"
        assert w_body["subtotal"] == "491.00"

        qr_order = await order_cli.post(
            f"/api/v1/qr/{qr_token_a}/orders",
            headers={"Idempotency-Key": str(uuid4())},
            json={"items": [{"menu_item_id": str(item_a.id), "quantity": 2}]},
        )
        assert qr_order.status_code == 201, qr_order.text
        q_body = qr_order.json()
        assert q_body["items"][0]["unit_price"] == "245.50"
        assert q_body["items"][0]["line_total"] == "491.00"
        assert q_body["subtotal"] == "491.00"

        # Bidirectional cache check: QR warms cache -> Manager edits price -> Waiter & QR refresh
        assert menu_cache_key(tenant_a.id) not in redis.store
        await order_cli.get(f"/api/v1/qr/{qr_token_a}/menu")
        assert menu_cache_key(tenant_a.id) in redis.store

        patch_res_2 = await menu_cli.patch(
            f"/api/v1/menu/{item_a.id}",
            headers=mgr_hdrs,
            json={"price": "299.90"},
        )
        assert patch_res_2.status_code == 200
        assert menu_cache_key(tenant_a.id) not in redis.store

        waiter_after_2 = await menu_cli.get("/api/v1/menu", headers=waiter_hdrs)
        qr_after_2 = await order_cli.get(f"/api/v1/qr/{qr_token_a}/menu")
        assert (
            next(m for m in waiter_after_2.json()["items"] if m["id"] == str(item_a.id))["price"]
            == "299.90"
        )
        assert (
            next(m for m in qr_after_2.json()["items"] if m["id"] == str(item_a.id))["price"]
            == "299.90"
        )


def test_manager_stock_availability_and_new_item_propagate_to_waiter_ws_and_qr() -> None:
    """Stock, availability, and new items propagate to Waiter WS/menu, QR menu, and guards."""
    world = _build_fixture_world()
    tenant_a: Tenant = world["tenant_a"]
    tenant_b: Tenant = world["tenant_b"]
    table_a: RestaurantTable = world["table_a"]
    item_a: MenuItem = world["item_a"]
    redis: FakePubSubRedis = world["redis"]
    qr_token_a: str = world["qr_token_a"]

    _, gw_main, gw_settings_cls = _load_service("realtime-gateway", "RealtimeGatewaySettings")
    gw_app = gw_main.create_app(
        gw_settings_cls(jwt_secret_key=TEST_JWT_SECRET, ws_pubsub_poll_timeout_seconds=0.01),
        redis_client=redis,
    )

    mgr_tok = _make_jwt(tenant_id=tenant_a.id, role="manager")
    waiter_tok = _make_jwt(tenant_id=tenant_a.id, role="waiter")
    other_waiter_tok = _make_jwt(tenant_id=tenant_b.id, role="waiter")

    with TestClient(gw_app) as gw_client:
        with (
            gw_client.websocket_connect(f"/ws?token={waiter_tok}&channels=tables,kds") as ws_a,
            gw_client.websocket_connect(
                f"/ws?token={other_waiter_tok}&channels=tables,kds"
            ) as ws_b,
        ):
            assert ws_a.receive_json()["type"] == "connected"
            assert ws_b.receive_json()["type"] == "connected"

            async def _run_scenario() -> float:
                t0 = time.perf_counter()
                mgr_hdrs = {"Authorization": f"Bearer {mgr_tok}"}
                waiter_hdrs = {"Authorization": f"Bearer {waiter_tok}"}
                async with (
                    AsyncClient(
                        transport=ASGITransport(app=world["menu_app"]), base_url="http://menu"
                    ) as menu_cli,
                    AsyncClient(
                        transport=ASGITransport(app=world["order_app"]), base_url="http://order"
                    ) as order_cli,
                ):
                    # 1. Warm cache, then set stock = 0
                    warm_res = await menu_cli.get("/api/v1/menu", headers=waiter_hdrs)
                    assert warm_res.status_code == 200
                    assert menu_cache_key(tenant_a.id) in redis.store

                    s0 = await menu_cli.patch(
                        f"/api/v1/menu/{item_a.id}/stock",
                        headers=mgr_hdrs,
                        json={"stock_qty": 0, "reason": "Kitchen 86"},
                    )
                    assert s0.status_code == 200
                    assert menu_cache_key(tenant_a.id) not in redis.store

                    w_all = await menu_cli.get("/api/v1/menu", headers=waiter_hdrs)
                    w_avail = await menu_cli.get(
                        "/api/v1/menu?available_only=true", headers=waiter_hdrs
                    )
                    q_0 = await order_cli.get(f"/api/v1/qr/{qr_token_a}/menu")
                    assert (
                        next(m for m in w_all.json()["items"] if m["id"] == str(item_a.id))[
                            "is_sold_out"
                        ]
                        is True
                    )
                    assert all(m["id"] != str(item_a.id) for m in w_avail.json()["items"])
                    q_0_item = next(m for m in q_0.json()["items"] if m["id"] == str(item_a.id))
                    assert q_0_item["is_sold_out"] is True
                    assert STAFF_ONLY_QR_FIELDS.isdisjoint(q_0_item.keys())

                    # Both Waiter and QR orders blocked with 400
                    w_blocked = await order_cli.post(
                        "/api/v1/orders",
                        headers={**waiter_hdrs, "Idempotency-Key": str(uuid4())},
                        json={
                            "table_id": str(table_a.id),
                            "items": [{"menu_item_id": str(item_a.id), "quantity": 1}],
                        },
                    )
                    q_blocked = await order_cli.post(
                        f"/api/v1/qr/{qr_token_a}/orders",
                        headers={"Idempotency-Key": str(uuid4())},
                        json={"items": [{"menu_item_id": str(item_a.id), "quantity": 1}]},
                    )
                    for blocked in (w_blocked, q_blocked):
                        assert blocked.status_code == 400
                        assert blocked.json()["detail"] == SOLD_OUT_DETAIL
                        assert blocked.json()["menu_item_id"] == str(item_a.id)

                    # 2. Restock to 5 -> QR order succeeds
                    s5 = await menu_cli.patch(
                        f"/api/v1/menu/{item_a.id}/stock",
                        headers=mgr_hdrs,
                        json={"stock_qty": 5, "reason": "Prep restock"},
                    )
                    assert s5.status_code == 200
                    q_5 = await order_cli.get(f"/api/v1/qr/{qr_token_a}/menu")
                    assert (
                        next(m for m in q_5.json()["items"] if m["id"] == str(item_a.id))[
                            "is_sold_out"
                        ]
                        is False
                    )
                    q_ok = await order_cli.post(
                        f"/api/v1/qr/{qr_token_a}/orders",
                        headers={"Idempotency-Key": str(uuid4())},
                        json={"items": [{"menu_item_id": str(item_a.id), "quantity": 1}]},
                    )
                    assert q_ok.status_code == 201

                    # 3. Toggle is_available = False (while stock_qty == 4 > 0) -> blocked again
                    off_res = await menu_cli.patch(
                        f"/api/v1/menu/{item_a.id}",
                        headers=mgr_hdrs,
                        json={"is_available": False},
                    )
                    assert off_res.status_code == 200
                    q_off = await order_cli.get(f"/api/v1/qr/{qr_token_a}/menu")
                    assert (
                        next(m for m in q_off.json()["items"] if m["id"] == str(item_a.id))[
                            "is_sold_out"
                        ]
                        is True
                    )
                    w_off_blocked = await order_cli.post(
                        "/api/v1/orders",
                        headers={**waiter_hdrs, "Idempotency-Key": str(uuid4())},
                        json={
                            "table_id": str(table_a.id),
                            "items": [{"menu_item_id": str(item_a.id), "quantity": 1}],
                        },
                    )
                    q_off_blocked = await order_cli.post(
                        f"/api/v1/qr/{qr_token_a}/orders",
                        headers={"Idempotency-Key": str(uuid4())},
                        json={"items": [{"menu_item_id": str(item_a.id), "quantity": 1}]},
                    )
                    assert w_off_blocked.status_code == 400
                    assert q_off_blocked.status_code == 400

                    # 4. Create new item via POST /api/v1/menu -> appears immediately in both views
                    assert menu_cache_key(tenant_a.id) in redis.store
                    created = await menu_cli.post(
                        "/api/v1/menu",
                        headers=mgr_hdrs,
                        json={
                            "name": "Kunefe",
                            "category": "Dessert",
                            "description": "Warm pistachio cheese pastry",
                            "price": "165.00",
                            "stock_qty": 6,
                            "is_available": True,
                        },
                    )
                    assert created.status_code == 201
                    new_id = created.json()["id"]
                    assert menu_cache_key(tenant_a.id) not in redis.store

                    w_with_new = await menu_cli.get("/api/v1/menu", headers=waiter_hdrs)
                    q_with_new = await order_cli.get(f"/api/v1/qr/{qr_token_a}/menu")
                    w_new = next(m for m in w_with_new.json()["items"] if m["id"] == new_id)
                    q_new = next(m for m in q_with_new.json()["items"] if m["id"] == new_id)
                    assert w_new["price"] == "165.00" and w_new["is_sold_out"] is False
                    assert q_new["price"] == "165.00" and q_new["is_sold_out"] is False

                await asyncio.sleep(0.05)
                return time.perf_counter() - t0

            assert gw_client.portal is not None
            elapsed = gw_client.portal.call(_run_scenario)
            assert elapsed < 1.0

            events_a = _drain_events_until_pong(ws_a)
            stock_events = [ev for ev in events_a if ev.get("event") == "stock_updated"]
            assert len(stock_events) == 3
            expected = [(0, True), (5, False), (4, True)]
            for ev, (exp_qty, exp_sold_out) in zip(stock_events, expected, strict=True):
                assert ev["event"] == "stock_updated"
                assert ev["tenant_id"] == str(tenant_a.id)
                assert ev["menu_item_id"] == str(item_a.id)
                assert ev["stock_qty"] == exp_qty
                assert ev["is_sold_out"] is exp_sold_out

            assert _drain_events_until_pong(ws_b) == []


@pytest.mark.asyncio
async def test_manager_edits_enforce_rbac_and_strict_multi_tenant_isolation() -> None:
    """Non-managers receive 403; Tenant A edits never affect Tenant B cache or menus."""
    world = _build_fixture_world()
    tenant_a: Tenant = world["tenant_a"]
    tenant_b: Tenant = world["tenant_b"]
    item_a: MenuItem = world["item_a"]
    item_b: MenuItem = world["item_b"]
    redis: FakePubSubRedis = world["redis"]
    qr_token_b: str = world["qr_token_b"]

    mgr_a_hdrs = {"Authorization": f"Bearer {_make_jwt(tenant_id=tenant_a.id, role='manager')}"}
    waiter_b_hdrs = {"Authorization": f"Bearer {_make_jwt(tenant_id=tenant_b.id, role='waiter')}"}

    async with (
        AsyncClient(
            transport=ASGITransport(app=world["menu_app"]), base_url="http://menu"
        ) as menu_cli,
        AsyncClient(
            transport=ASGITransport(app=world["order_app"]), base_url="http://order"
        ) as order_cli,
    ):
        # Warm Tenant B cache
        w_b_init = await menu_cli.get("/api/v1/menu", headers=waiter_b_hdrs)
        assert w_b_init.status_code == 200
        assert menu_cache_key(tenant_b.id) in redis.store

        # Non-managers cannot mutate menu or stock
        for role in (UserRole.WAITER.value, UserRole.CHEF.value, UserRole.CASHIER.value):
            hdrs = {"Authorization": f"Bearer {_make_jwt(tenant_id=tenant_a.id, role=role)}"}
            assert (
                await menu_cli.post(
                    "/api/v1/menu",
                    headers=hdrs,
                    json={
                        "name": "Unauthorized Dish",
                        "category": "Test",
                        "price": "10.00",
                        "stock_qty": 1,
                    },
                )
            ).status_code == 403
            assert (
                await menu_cli.patch(
                    f"/api/v1/menu/{item_a.id}",
                    headers=hdrs,
                    json={"price": "999.00"},
                )
            ).status_code == 403
            assert (
                await menu_cli.patch(
                    f"/api/v1/menu/{item_a.id}/stock",
                    headers=hdrs,
                    json={"stock_qty": 0, "reason": "Unauthorized"},
                )
            ).status_code == 403

        # Tenant A manager cannot modify Tenant B's item (404)
        assert (
            await menu_cli.patch(
                f"/api/v1/menu/{item_b.id}",
                headers=mgr_a_hdrs,
                json={"price": "1.00"},
            )
        ).status_code == 404
        assert (
            await menu_cli.patch(
                f"/api/v1/menu/{item_b.id}/stock",
                headers=mgr_a_hdrs,
                json={"stock_qty": 0, "reason": "Cross-tenant attempt"},
            )
        ).status_code == 404

        # Tenant A edits leave Tenant B Redis cache and Waiter/QR views completely intact
        assert (
            await menu_cli.patch(
                f"/api/v1/menu/{item_a.id}",
                headers=mgr_a_hdrs,
                json={"price": "250.00"},
            )
        ).status_code == 200
        assert (
            await menu_cli.patch(
                f"/api/v1/menu/{item_a.id}/stock",
                headers=mgr_a_hdrs,
                json={"stock_qty": 0, "reason": "Sold out in Bistro"},
            )
        ).status_code == 200

        assert menu_cache_key(tenant_b.id) in redis.store
        w_b_after = await menu_cli.get("/api/v1/menu", headers=waiter_b_hdrs)
        q_b_after = await order_cli.get(f"/api/v1/qr/{qr_token_b}/menu")
        assert w_b_after.status_code == 200 and q_b_after.status_code == 200
        w_b_item = next(m for m in w_b_after.json()["items"] if m["id"] == str(item_b.id))
        q_b_item = next(m for m in q_b_after.json()["items"] if m["id"] == str(item_b.id))
        assert w_b_item["price"] == "320.00" and w_b_item["is_sold_out"] is False
        assert q_b_item["price"] == "320.00" and q_b_item["is_sold_out"] is False


def test_frontend_waiter_and_qr_contracts_support_manager_price_stock_propagation() -> None:
    """Verify frontend files on `dev` honor menu update, stock_updated, and QR refresh flows."""
    api_endpoints_src = (ROOT_DIR / "frontend" / "src" / "lib" / "apiEndpoints.ts").read_text(
        encoding="utf-8"
    )
    waiter_hook_src = (
        ROOT_DIR / "frontend" / "src" / "hooks" / "useWaiterOrderDrawer.ts"
    ).read_text(encoding="utf-8")
    qr_hook_src = (ROOT_DIR / "frontend" / "src" / "hooks" / "useQrOrdering.ts").read_text(
        encoding="utf-8"
    )
    qr_cart_src = (ROOT_DIR / "frontend" / "src" / "lib" / "qrCart.ts").read_text(encoding="utf-8")

    # Shared API client exposes Manager menu & stock mutations
    assert "async update(" in api_endpoints_src
    assert "`/menu/${itemId}`" in api_endpoints_src
    assert "async updateStock(" in api_endpoints_src
    assert "`/menu/${itemId}/stock`" in api_endpoints_src

    # Waiter drawer consumes live stock_updated events and handles 400 sold-out responses
    assert 'realtime.subscribe(' in waiter_hook_src
    assert '"stock_updated"' in waiter_hook_src
    assert "applyStockUpdatedToMenu" in waiter_hook_src
    assert "markMenuItemSoldOutById" in waiter_hook_src
    assert "err.status === 400" in waiter_hook_src

    # Customer QR hook refreshes menu, prunes sold-out items from cart, and reacts to 400/409
    assert "refreshMenu" in qr_hook_src
    assert "pruneSoldOutItemsFromQrCart" in qr_hook_src
    assert "markQrMenuItemSoldOut" in qr_hook_src
    assert "err.status === 409" in qr_hook_src
    assert "err.status === 400" in qr_hook_src
    assert "void refreshMenu({ silent: true });" in qr_hook_src
    assert "export function pruneSoldOutItemsFromQrCart(" in qr_cart_src
