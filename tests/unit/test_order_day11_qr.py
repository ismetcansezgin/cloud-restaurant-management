"""Unit tests for Day 11 Customer QR Self-Ordering routes, security, & rate limiting."""

from __future__ import annotations

import importlib
import json
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis

from shared.audit import AuditAction
from shared.models import (
    IdempotencyKey,
    MenuItem,
    Order,
    OrderItem,
    OrderSource,
    OrderStatus,
    RestaurantTable,
    TableStatus,
    Tenant,
    UserRole,
)
from shared.redis_client import (
    STOCK_DEDUCTION_QUEUE,
    kds_channel,
    menu_cache_key,
    tables_channel,
)
from shared.security import create_access_token, create_qr_token

ROOT_DIR = Path(__file__).resolve().parents[2]
ORDER_SERVICE_DIR = ROOT_DIR / "services" / "order-service"
MENU_STOCK_SERVICE_DIR = ROOT_DIR / "services" / "menu-stock-service"

EXPECTED_INVALID_QR_DETAIL = (
    "This table QR code is invalid or has expired. Please ask your waiter for assistance."
)


def _load_order_modules() -> tuple[ModuleType, ModuleType]:
    for name in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
        sys.modules.pop(name, None)
    sys.path.insert(0, str(ORDER_SERVICE_DIR))
    try:
        config_mod = importlib.import_module("app.config")
        main_mod = importlib.import_module("app.main")
        return config_mod, main_mod
    finally:
        if sys.path and sys.path[0] == str(ORDER_SERVICE_DIR):
            sys.path.pop(0)


def _load_menu_item_out_schema() -> Any:
    for name in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
        sys.modules.pop(name, None)
    sys.path.insert(0, str(MENU_STOCK_SERVICE_DIR))
    try:
        schemas_mod = importlib.import_module("app.schemas")
        return schemas_mod.MenuItemOut
    finally:
        if sys.path and sys.path[0] == str(MENU_STOCK_SERVICE_DIR):
            sys.path.pop(0)


class _FakeScalarSequence:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)


class _FakeMappingSequence:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def first(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None


class _FakeExecuteResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    def scalars(self) -> _FakeScalarSequence:
        return _FakeScalarSequence(self._rows)

    def mappings(self) -> _FakeMappingSequence:
        return _FakeMappingSequence([dict(row) for row in self._rows if isinstance(row, dict)])


class _InMemoryQrSession:
    """In-memory AsyncSession double enforcing tenant RLS across QR routes."""

    def __init__(
        self,
        tenants: list[Tenant],
        tables: list[RestaurantTable],
        menu_items: list[MenuItem],
        orders: list[Order] | None = None,
        order_items: list[OrderItem] | None = None,
    ) -> None:
        self._tenants = tenants
        self._tables = tables
        self._menu_items = menu_items
        self.orders: list[Order] = list(orders or [])
        self.order_items: list[OrderItem] = list(order_items or [])
        self.idempotency_keys: list[IdempotencyKey] = []
        self.audit_logs: list[dict[str, Any]] = []
        self.menu_queries = 0
        self.bound_tenant_id: str | None = None
        self._pending_add: list[Any] = []
        self._pending_delete: list[Any] = []
        self._pending_audit_logs: list[dict[str, Any]] = []
        self._table_snapshot: dict[UUID, tuple[str, Any]] = {}
        self._menu_snapshot: dict[UUID, tuple[int, Any]] = {}

    def add(self, instance: Any) -> None:
        self._pending_add.append(instance)

    def add_all(self, instances: list[Any]) -> None:
        self._pending_add.extend(instances)

    async def delete(self, instance: Any) -> None:
        self._pending_delete.append(instance)

    async def flush(self) -> None:
        for obj in self._pending_delete:
            if isinstance(obj, IdempotencyKey) and obj in self.idempotency_keys:
                self.idempotency_keys.remove(obj)
        self._pending_delete.clear()

        for obj in self._pending_add:
            if isinstance(obj, Order) and obj not in self.orders:
                self.orders.append(obj)
            elif isinstance(obj, OrderItem) and obj not in self.order_items:
                self.order_items.append(obj)
            elif isinstance(obj, IdempotencyKey) and obj not in self.idempotency_keys:
                self.idempotency_keys.append(obj)
        self._pending_add.clear()

        if self._pending_audit_logs:
            self.audit_logs.extend(self._pending_audit_logs)
            self._pending_audit_logs.clear()

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        sql = str(statement)
        if "set_config('app.tenant_id'" in sql and params is not None:
            self.bound_tenant_id = str(params["tenant_id"])
            return _FakeExecuteResult([])

        if "pg_advisory_xact_lock" in sql:
            return _FakeExecuteResult([])

        if "UPDATE menu_items" in sql and params is not None:
            return _FakeExecuteResult(self._reserve_menu_item_stock(params))

        if "INSERT INTO audit_logs" in sql and params is not None:
            self._pending_audit_logs.append(dict(params))
            return _FakeExecuteResult([])

        column_descriptions = getattr(statement, "column_descriptions", None)
        first_desc = column_descriptions[0] if column_descriptions else {}
        entity = first_desc.get("entity")
        expr = first_desc.get("expr")

        if entity is Tenant:
            criteria = self._extract_criteria(statement)
            target_id = criteria.get("id")
            matched = [
                t
                for t in self._tenants
                if (target_id is None or t.id == target_id)
                and ("is_active" not in criteria or t.is_active is criteria["is_active"])
            ]
            if getattr(expr, "name", None) == "currency":
                return _FakeExecuteResult([t.currency for t in matched])
            return _FakeExecuteResult(matched)

        if entity is IdempotencyKey:
            if self.bound_tenant_id is None:
                return _FakeExecuteResult([])
            criteria = self._extract_criteria(statement)
            return _FakeExecuteResult(
                [
                    row
                    for row in self.idempotency_keys
                    if str(row.tenant_id) == self.bound_tenant_id
                    and ("tenant_id" not in criteria or row.tenant_id == criteria["tenant_id"])
                    and ("key" not in criteria or row.key == criteria["key"])
                ]
            )

        if entity is RestaurantTable:
            if self.bound_tenant_id is None:
                return _FakeExecuteResult([])
            criteria = self._extract_criteria(statement)
            return _FakeExecuteResult(
                [
                    tbl
                    for tbl in self._tables
                    if str(tbl.tenant_id) == self.bound_tenant_id
                    and ("id" not in criteria or tbl.id == criteria["id"])
                    and ("tenant_id" not in criteria or tbl.tenant_id == criteria["tenant_id"])
                ]
            )

        if entity is MenuItem:
            if self.bound_tenant_id is None:
                return _FakeExecuteResult([])
            criteria = self._extract_criteria(statement)
            id_filter = criteria.get("id")
            matched_items = [
                item
                for item in self._menu_items
                if str(item.tenant_id) == self.bound_tenant_id
                and (id_filter is None or item.id == id_filter)
            ]
            matched_items.sort(key=lambda item: (item.category, item.name))
            if getattr(expr, "name", None) == "id":
                return _FakeExecuteResult([item.id for item in matched_items])
            self.menu_queries += 1
            return _FakeExecuteResult(matched_items)

        if entity is Order:
            if self.bound_tenant_id is None:
                return _FakeExecuteResult([])
            criteria = self._extract_criteria(statement)
            matched_orders: list[Order] = []
            for order in self.orders:
                if str(order.tenant_id) != self.bound_tenant_id:
                    continue
                if "id" in criteria and order.id != criteria["id"]:
                    continue
                if "tenant_id" in criteria and order.tenant_id != criteria["tenant_id"]:
                    continue
                if "table_id" in criteria and order.table_id != criteria["table_id"]:
                    continue
                order.items = [oi for oi in self.order_items if oi.order_id == order.id]
                matched_orders.append(order)
            return _FakeExecuteResult(matched_orders)

        raise AssertionError(f"Unexpected statement in test double: {sql}")

    def _reserve_menu_item_stock(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        if self.bound_tenant_id is None:
            return []
        target_id = params["item_id"]
        target_tenant = str(params["tenant_id"])
        qty = int(params["qty"])
        if target_tenant != self.bound_tenant_id:
            return []
        for item in self._menu_items:
            if (
                item.id == target_id
                and str(item.tenant_id) == self.bound_tenant_id
                and item.is_available
                and item.stock_qty >= qty
            ):
                item.stock_qty -= qty
                item.updated_at = params["now"]
                return [
                    {
                        "id": item.id,
                        "name": item.name,
                        "price": item.price,
                        "stock_qty": item.stock_qty,
                    }
                ]
        return []

    def _extract_criteria(self, statement: Any) -> dict[str, Any]:
        values: dict[str, Any] = {}
        for criterion in getattr(statement, "_where_criteria", ()):
            left = getattr(criterion, "left", None)
            right = getattr(criterion, "right", None)
            col_name = getattr(left, "name", None)
            if col_name is not None:
                if hasattr(right, "value"):
                    values[col_name] = right.value
                elif type(right).__name__ == "True_":
                    values[col_name] = True
                elif type(right).__name__ == "False_":
                    values[col_name] = False
        return values

    @asynccontextmanager
    async def begin(self) -> Any:
        yield self

    async def __aenter__(self) -> _InMemoryQrSession:
        self.bound_tenant_id = None
        self._pending_add = []
        self._pending_delete = []
        self._pending_audit_logs = []
        self._table_snapshot = {tbl.id: (tbl.status, tbl.updated_at) for tbl in self._tables}
        self._menu_snapshot = {
            item.id: (item.stock_qty, item.updated_at) for item in self._menu_items
        }
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if exc_type is not None:
            self._pending_add.clear()
            self._pending_delete.clear()
            self._pending_audit_logs.clear()
            for tbl in self._tables:
                if tbl.id in self._table_snapshot:
                    tbl.status, tbl.updated_at = self._table_snapshot[tbl.id]
            for item in self._menu_items:
                if item.id in self._menu_snapshot:
                    item.stock_qty, item.updated_at = self._menu_snapshot[item.id]
        else:
            await self.flush()
        self.bound_tenant_id = None


def _build_fixture_entities() -> tuple[Tenant, RestaurantTable, RestaurantTable, list[MenuItem]]:
    now = datetime.now(UTC)
    tenant = Tenant(
        id=uuid4(),
        slug="bistro-istanbul",
        name="Bistro Istanbul",
        currency="TRY",
        is_active=True,
    )
    table_one = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant.id,
        table_number=5,
        name="Table 5",
        capacity=4,
        status=TableStatus.EMPTY.value,
        qr_version=1,
        created_at=now,
        updated_at=now,
    )
    table_two = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant.id,
        table_number=6,
        name="Table 6",
        capacity=2,
        status=TableStatus.EMPTY.value,
        qr_version=1,
        created_at=now,
        updated_at=now,
    )
    items = [
        MenuItem(
            id=UUID("00000000-0000-4000-8000-000000000010"),
            tenant_id=tenant.id,
            name="Adana Kebap",
            category="Main Course",
            description="Charcoal-grilled spiced lamb kebab",
            price=Decimal("180.00"),
            stock_qty=8,
            is_available=True,
            created_at=now,
            updated_at=now,
        ),
        MenuItem(
            id=UUID("00000000-0000-4000-8000-000000000020"),
            tenant_id=tenant.id,
            name="Kunefe",
            category="Dessert",
            description="Warm crispy cheese pastry",
            price=Decimal("120.50"),
            stock_qty=0,
            is_available=True,
            created_at=now,
            updated_at=now,
        ),
        MenuItem(
            id=UUID("00000000-0000-4000-8000-000000000030"),
            tenant_id=tenant.id,
            name="Ayran",
            category="Beverage",
            description="Cold yogurt drink",
            price=Decimal("30.00"),
            stock_qty=10,
            is_available=False,
            created_at=now,
            updated_at=now,
        ),
    ]
    return tenant, table_one, table_two, items


@pytest.mark.asyncio
async def test_qr_menu_cache_miss_hit_and_customer_safe_projection() -> None:
    menu_item_out_cls = _load_menu_item_out_schema()
    config_mod, main_mod = _load_order_modules()
    settings = config_mod.OrderServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
        menu_cache_ttl_seconds=180,
    )
    tenant, table_one, _, items = _build_fixture_entities()
    fake_redis = InMemoryRedis()
    session = _InMemoryQrSession([tenant], [table_one], items)
    app = main_mod.create_app(
        settings,
        redis_client=fake_redis,
        db_session_factory=lambda: session,
    )

    qr_token = create_qr_token(
        tenant_id=tenant.id,
        table_id=table_one.id,
        table_number=table_one.table_number,
        qr_version=table_one.qr_version,
        settings=settings,
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first_res = await client.get(f"/api/v1/qr/{qr_token}/menu")
        assert first_res.status_code == 200
        assert session.menu_queries == 1

        cached_raw = fake_redis.store.get(menu_cache_key(tenant.id))
        assert cached_raw is not None
        assert fake_redis.ttls[menu_cache_key(tenant.id)] == 180
        cached_entries = json.loads(cached_raw)
        assert len(cached_entries) == 3
        # Shared cache key remains 100% compatible with menu-stock-service MenuItemOut.
        for cached_entry in cached_entries:
            menu_item_out_cls.model_validate(cached_entry)

        second_res = await client.get(f"/api/v1/qr/{qr_token}/menu")
        assert second_res.status_code == 200
        assert session.menu_queries == 1

    payload = second_res.json()
    assert payload["tenant_name"] == "Bistro Istanbul"
    assert payload["table_id"] == str(table_one.id)
    assert payload["table_number"] == 5
    assert payload["table_name"] == "Table 5"
    assert payload["currency"] == "TRY"

    by_name = {entry["name"]: entry for entry in payload["items"]}
    assert set(by_name.keys()) == {"Adana Kebap", "Kunefe", "Ayran"}
    assert by_name["Adana Kebap"]["is_sold_out"] is False
    assert by_name["Adana Kebap"]["price"] == "180.00"
    assert by_name["Kunefe"]["is_sold_out"] is True
    assert by_name["Ayran"]["is_sold_out"] is True

    # Strictly strip internal staff fields from customer menu responses.
    for entry in payload["items"]:
        assert set(entry.keys()) == {
            "id",
            "name",
            "category",
            "description",
            "price",
            "is_sold_out",
        }


@pytest.mark.asyncio
async def test_qr_token_rejection_returns_exact_401_across_all_routes() -> None:
    config_mod, main_mod = _load_order_modules()
    settings = config_mod.OrderServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    wrong_secret_settings = config_mod.OrderServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key="completely-different-qr-secret-key",
    )
    tenant, table_one, _, items = _build_fixture_entities()
    session = _InMemoryQrSession([tenant], [table_one], items)
    factory_calls = 0

    def _session_factory() -> _InMemoryQrSession:
        nonlocal factory_calls
        factory_calls += 1
        return session

    app = main_mod.create_app(
        settings,
        redis_client=InMemoryRedis(),
        db_session_factory=_session_factory,
    )

    expired_token = create_qr_token(
        tenant_id=tenant.id,
        table_id=table_one.id,
        table_number=table_one.table_number,
        qr_version=table_one.qr_version,
        settings=settings,
        expires_delta=timedelta(minutes=-5),
    )
    tampered_token = create_qr_token(
        tenant_id=tenant.id,
        table_id=table_one.id,
        table_number=table_one.table_number,
        qr_version=table_one.qr_version,
        settings=wrong_secret_settings,
    )
    staff_jwt = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant.id,
        role=UserRole.WAITER,
        settings=settings,
    )
    rotated_stale_token = create_qr_token(
        tenant_id=tenant.id,
        table_id=table_one.id,
        table_number=table_one.table_number,
        qr_version=table_one.qr_version,
        settings=settings,
    )
    missing_table_token = create_qr_token(
        tenant_id=tenant.id,
        table_id=uuid4(),
        table_number=99,
        qr_version=1,
        settings=settings,
    )

    async def _assert_all_routes_401(client: AsyncClient, tok: str) -> None:
        r_menu = await client.get(f"/api/v1/qr/{tok}/menu")
        assert r_menu.status_code == 401
        assert r_menu.json() == {"detail": EXPECTED_INVALID_QR_DETAIL}

        r_order = await client.post(
            f"/api/v1/qr/{tok}/orders",
            headers={"Idempotency-Key": str(uuid4())},
            json={"items": [{"menu_item_id": str(items[0].id), "quantity": 1}]},
        )
        assert r_order.status_code == 401
        assert r_order.json() == {"detail": EXPECTED_INVALID_QR_DETAIL}

        r_poll = await client.get(f"/api/v1/qr/{tok}/orders/{uuid4()}")
        assert r_poll.status_code == 401
        assert r_poll.json() == {"detail": EXPECTED_INVALID_QR_DETAIL}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Cryptographic / expiry failures must not touch the DB session factory.
        for bad_tok in (expired_token, tampered_token, staff_jwt, "not-a-jwt"):
            await _assert_all_routes_401(client, bad_tok)
        assert factory_calls == 0

        # Rotated QR version & missing table must return identical 401.
        table_one.qr_version = 2
        await _assert_all_routes_401(client, rotated_stale_token)
        await _assert_all_routes_401(client, missing_table_token)

        # Inactive tenant with matching qr_version must also return 401.
        table_one.qr_version = 1
        tenant.is_active = False
        await _assert_all_routes_401(client, rotated_stale_token)


@pytest.mark.asyncio
async def test_qr_order_idempotency_events_and_sold_out_rollback() -> None:
    config_mod, main_mod = _load_order_modules()
    settings = config_mod.OrderServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    tenant, table_one, _, items = _build_fixture_entities()
    kebap, kunefe, _ = items
    fake_redis = InMemoryRedis()
    await fake_redis.set(menu_cache_key(tenant.id), json.dumps([{"id": str(kebap.id)}]), ex=300)

    session = _InMemoryQrSession([tenant], [table_one], items)
    app = main_mod.create_app(
        settings,
        redis_client=fake_redis,
        db_session_factory=lambda: session,
    )
    qr_token = create_qr_token(
        tenant_id=tenant.id,
        table_id=table_one.id,
        table_number=table_one.table_number,
        qr_version=table_one.qr_version,
        settings=settings,
    )
    idem_key = str(uuid4())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        missing_key_res = await client.post(
            f"/api/v1/qr/{qr_token}/orders",
            json={"items": [{"menu_item_id": str(kebap.id), "quantity": 1}]},
        )
        assert missing_key_res.status_code == 400
        assert missing_key_res.json()["detail"] == "Valid Idempotency-Key UUID header is required."

        order_res = await client.post(
            f"/api/v1/qr/{qr_token}/orders",
            headers={"Idempotency-Key": idem_key},
            json={
                "items": [
                    {"menu_item_id": str(kebap.id), "quantity": 2, "notes": "Extra spicy"}
                ]
            },
        )
        assert order_res.status_code == 201
        body = order_res.json()
        assert body["source"] == OrderSource.QR.value
        assert body["status"] == OrderStatus.PENDING.value
        assert body["message"] == "Your order has been sent to the kitchen"
        assert body["subtotal"] == "360.00"
        assert kebap.stock_qty == 6
        assert table_one.status == TableStatus.AWAITING_ORDER.value
        assert menu_cache_key(tenant.id) not in fake_redis.store

        # Verify audit log uses user_id=None and source="qr"
        assert len(session.audit_logs) == 1
        audit = session.audit_logs[0]
        assert audit["action"] == AuditAction.ORDER_CREATED.value
        assert audit["user_id"] is None
        assert json.loads(audit["metadata"])["source"] == "qr"

        # Verify Redis Pub/Sub events & queue job
        published_events = [
            (ch, json.loads(raw)) for ch, raw in fake_redis.published
        ]
        assert (kds_channel(tenant.id), "new_order") in [
            (ch, payload["event"]) for ch, payload in published_events
        ]
        assert published_events[0][1]["source"] == "qr"
        assert (tables_channel(tenant.id), "table_status_changed") in [
            (ch, payload["event"]) for ch, payload in published_events
        ]
        assert published_events[1][1]["status"] == TableStatus.AWAITING_ORDER.value
        assert len(fake_redis.queues[STOCK_DEDUCTION_QUEUE]) == 1

        # Idempotent replay returns exact same 201 order without repeating side effects
        replay_res = await client.post(
            f"/api/v1/qr/{qr_token}/orders",
            headers={"Idempotency-Key": idem_key},
            json={
                "items": [
                    {"menu_item_id": str(kebap.id), "quantity": 2, "notes": "Extra spicy"}
                ]
            },
        )
        assert replay_res.status_code == 201
        assert replay_res.json()["order_id"] == body["order_id"]
        assert kebap.stock_qty == 6
        assert len(session.orders) == 1
        assert len(fake_redis.queues[STOCK_DEDUCTION_QUEUE]) == 1

        # Different payload with same Idempotency-Key returns 409 Conflict
        conflict_res = await client.post(
            f"/api/v1/qr/{qr_token}/orders",
            headers={"Idempotency-Key": idem_key},
            json={"items": [{"menu_item_id": str(kebap.id), "quantity": 3}]},
        )
        assert conflict_res.status_code == 409

        # Multi-item order referencing in-stock Kebap + sold-out Kunefe must roll back Kebap stock
        sold_out_res = await client.post(
            f"/api/v1/qr/{qr_token}/orders",
            headers={"Idempotency-Key": str(uuid4())},
            json={
                "items": [
                    {"menu_item_id": str(kebap.id), "quantity": 2},
                    {"menu_item_id": str(kunefe.id), "quantity": 1},
                ]
            },
        )
        assert sold_out_res.status_code == 400
        assert sold_out_res.json() == {
            "detail": "This item is currently sold out",
            "menu_item_id": str(kunefe.id),
        }
        assert kebap.stock_qty == 6


@pytest.mark.asyncio
async def test_qr_order_rate_limit_scoped_per_ip_and_table() -> None:
    config_mod, main_mod = _load_order_modules()
    settings = config_mod.OrderServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
        qr_order_rate_limit_max_requests=2,
        qr_order_rate_limit_window_seconds=45,
    )
    tenant, table_one, table_two, items = _build_fixture_entities()
    kebap = items[0]
    fake_redis = InMemoryRedis()
    session = _InMemoryQrSession([tenant], [table_one, table_two], items)
    app = main_mod.create_app(
        settings,
        redis_client=fake_redis,
        db_session_factory=lambda: session,
    )
    t1_token = create_qr_token(
        tenant_id=tenant.id,
        table_id=table_one.id,
        table_number=table_one.table_number,
        qr_version=table_one.qr_version,
        settings=settings,
    )
    t2_token = create_qr_token(
        tenant_id=tenant.id,
        table_id=table_two.id,
        table_number=table_two.table_number,
        qr_version=table_two.qr_version,
        settings=settings,
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        spoofed_hops = ["10.0.0.1, 203.0.113.10", "10.0.0.2, 203.0.113.10"]
        for xff in spoofed_hops:
            res = await client.post(
                f"/api/v1/qr/{t1_token}/orders",
                headers={
                    "Idempotency-Key": str(uuid4()),
                    "X-Forwarded-For": xff,
                },
                json={"items": [{"menu_item_id": str(kebap.id), "quantity": 1}]},
            )
            assert res.status_code == 201
            assert res.headers["X-RateLimit-Limit"] == "2"

        blocked = await client.post(
            f"/api/v1/qr/{t1_token}/orders",
            headers={
                "Idempotency-Key": str(uuid4()),
                "X-Forwarded-For": "203.0.113.10",
            },
            json={"items": [{"menu_item_id": str(kebap.id), "quantity": 1}]},
        )
        assert blocked.status_code == 429
        assert int(blocked.headers["Retry-After"]) == 45
        assert blocked.headers["X-RateLimit-Limit"] == "2"

        # Different IP for same table succeeds
        other_ip_res = await client.post(
            f"/api/v1/qr/{t1_token}/orders",
            headers={
                "Idempotency-Key": str(uuid4()),
                "X-Forwarded-For": "203.0.113.99",
            },
            json={"items": [{"menu_item_id": str(kebap.id), "quantity": 1}]},
        )
        assert other_ip_res.status_code == 201

        # Same blocked IP for different table succeeds
        other_table_res = await client.post(
            f"/api/v1/qr/{t2_token}/orders",
            headers={
                "Idempotency-Key": str(uuid4()),
                "X-Forwarded-For": "203.0.113.10",
            },
            json={"items": [{"menu_item_id": str(kebap.id), "quantity": 1}]},
        )
        assert other_table_res.status_code == 201


@pytest.mark.asyncio
async def test_qr_order_status_poll_strictly_scoped_to_tenant_and_table() -> None:
    config_mod, main_mod = _load_order_modules()
    settings = config_mod.OrderServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    tenant_a, table_one, table_two, items = _build_fixture_entities()
    kebap = items[0]
    now = datetime.now(UTC)

    tenant_b = Tenant(
        id=uuid4(),
        slug="aegean-kitchen",
        name="Aegean Kitchen",
        currency="TRY",
        is_active=True,
    )
    tenant_b_table = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant_b.id,
        table_number=1,
        name="Table 1",
        capacity=4,
        status=TableStatus.EMPTY.value,
        qr_version=1,
        created_at=now,
        updated_at=now,
    )
    order = Order(
        id=uuid4(),
        tenant_id=tenant_a.id,
        table_id=table_one.id,
        created_by_user_id=None,
        source=OrderSource.QR.value,
        status=OrderStatus.PREPARING.value,
        subtotal=Decimal("360.00"),
        created_at=now,
        updated_at=now,
    )
    order_item = OrderItem(
        id=uuid4(),
        tenant_id=tenant_a.id,
        order_id=order.id,
        menu_item_id=kebap.id,
        item_name=kebap.name,
        quantity=2,
        unit_price=Decimal("180.00"),
        line_total=Decimal("360.00"),
        notes="No onions",
        created_at=now,
    )
    session = _InMemoryQrSession(
        [tenant_a, tenant_b],
        [table_one, table_two, tenant_b_table],
        items,
        orders=[order],
        order_items=[order_item],
    )
    app = main_mod.create_app(
        settings,
        redis_client=InMemoryRedis(),
        db_session_factory=lambda: session,
    )

    t1_token = create_qr_token(
        tenant_id=tenant_a.id,
        table_id=table_one.id,
        table_number=table_one.table_number,
        qr_version=1,
        settings=settings,
    )
    t2_token = create_qr_token(
        tenant_id=tenant_a.id,
        table_id=table_two.id,
        table_number=table_two.table_number,
        qr_version=1,
        settings=settings,
    )
    tenant_b_token = create_qr_token(
        tenant_id=tenant_b.id,
        table_id=tenant_b_table.id,
        table_number=tenant_b_table.table_number,
        qr_version=1,
        settings=settings,
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        ok_res = await client.get(f"/api/v1/qr/{t1_token}/orders/{order.id}")
        assert ok_res.status_code == 200
        body = ok_res.json()
        assert body["order_id"] == str(order.id)
        assert body["status"] == "preparing"
        assert body["items"] == [
            {
                "menu_item_id": str(kebap.id),
                "name": "Adana Kebap",
                "quantity": 2,
                "unit_price": "180.00",
                "line_total": "360.00",
                "notes": "No onions",
            }
        ]

        # Same tenant but different table cannot view Table 1's order
        other_table_res = await client.get(f"/api/v1/qr/{t2_token}/orders/{order.id}")
        assert other_table_res.status_code == 404

        # Cross-tenant QR token cannot view Tenant A's order
        cross_tenant_res = await client.get(f"/api/v1/qr/{tenant_b_token}/orders/{order.id}")
        assert cross_tenant_res.status_code == 404

        missing_res = await client.get(f"/api/v1/qr/{t1_token}/orders/{uuid4()}")
        assert missing_res.status_code == 404
