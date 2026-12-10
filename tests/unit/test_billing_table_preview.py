"""Unit tests for Day 08 GET /api/v1/bills/table/{table_id} preview endpoint."""

from __future__ import annotations

import importlib
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from tests.conftest import TEST_JWT_SECRET, InMemoryRedis

from shared.models import (
    Order,
    OrderItem,
    OrderSource,
    OrderStatus,
    RestaurantTable,
    TableStatus,
    Tenant,
    UserRole,
)
from shared.security import create_access_token, decode_jwt_token

ROOT_DIR = Path(__file__).resolve().parents[2]
BILLING_DIR = ROOT_DIR / "services" / "billing-reports-service"


def _load_billing_modules() -> tuple[ModuleType, ModuleType]:
    for name in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
        sys.modules.pop(name, None)
    sys.path.insert(0, str(BILLING_DIR))
    try:
        config_mod = importlib.import_module("app.config")
        main_mod = importlib.import_module("app.main")
        return config_mod, main_mod
    finally:
        if sys.path and sys.path[0] == str(BILLING_DIR):
            sys.path.pop(0)


class _FakeScalarSequence:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)


class _FakeExecuteResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    def one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    def scalars(self) -> _FakeScalarSequence:
        return _FakeScalarSequence(self._rows)


class _InMemoryBillingSession:
    """AsyncSession double tracking tenant RLS context and filtering table/order/item rows."""

    def __init__(
        self,
        *,
        tenants: list[Tenant],
        tables: list[RestaurantTable],
        orders: list[Order],
        order_items: list[OrderItem],
    ) -> None:
        self._tenants = tenants
        self._tables = tables
        self._orders = orders
        self._order_items = order_items
        self.bound_tenant_id: str | None = None

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        sql = str(statement)
        if "set_config('app.tenant_id'" in sql and params is not None:
            self.bound_tenant_id = str(params["tenant_id"])
            return _FakeExecuteResult([])

        column_descriptions = getattr(statement, "column_descriptions", None) or []
        first_desc = column_descriptions[0] if column_descriptions else {}
        entity = first_desc.get("entity")

        if entity is Tenant:
            criteria = self._extract_predicates(statement)
            matched = [
                (tenant.tax_rate, tenant.currency)
                for tenant in self._tenants
                if self._matches(tenant, criteria)
            ]
            return _FakeExecuteResult(matched)

        if self.bound_tenant_id is None:
            return _FakeExecuteResult([])

        criteria = self._extract_predicates(statement)

        if entity is RestaurantTable:
            matched_tables = [
                table
                for table in self._tables
                if str(table.tenant_id) == self.bound_tenant_id and self._matches(table, criteria)
            ]
            return _FakeExecuteResult(matched_tables)

        if entity is Order:
            matched_orders = [
                order
                for order in self._orders
                if str(order.tenant_id) == self.bound_tenant_id and self._matches(order, criteria)
            ]
            matched_orders.sort(key=lambda o: (o.created_at, str(o.id)))
            return _FakeExecuteResult(matched_orders)

        if entity is OrderItem:
            matched_items = [
                item
                for item in self._order_items
                if str(item.tenant_id) == self.bound_tenant_id and self._matches(item, criteria)
            ]
            matched_items.sort(key=lambda it: (it.created_at, str(it.id)))
            return _FakeExecuteResult(matched_items)

        raise AssertionError(f"Unexpected statement in test double: {sql}")

    @staticmethod
    def _extract_predicates(statement: Any) -> list[tuple[str, str, Any]]:
        predicates: list[tuple[str, str, Any]] = []
        for criterion in getattr(statement, "_where_criteria", ()):
            left = getattr(criterion, "left", None)
            right = getattr(criterion, "right", None)
            op = getattr(criterion, "operator", None)
            col_name = getattr(left, "name", None)
            op_name = getattr(op, "__name__", "")
            if col_name is None:
                continue
            if op_name == "is_":
                predicates.append((col_name, "is", getattr(right, "value", None)))
            elif op_name == "in_op":
                predicates.append((col_name, "in", tuple(getattr(right, "value", ()))))
            elif hasattr(right, "value"):
                predicates.append((col_name, "eq", right.value))
        return predicates

    @staticmethod
    def _matches(obj: Any, predicates: list[tuple[str, str, Any]]) -> bool:
        for col_name, op_kind, expected in predicates:
            actual = getattr(obj, col_name)
            if op_kind == "is":
                if actual is not expected:
                    return False
            elif op_kind == "in":
                if actual not in expected:
                    return False
            elif actual != expected:
                return False
        return True

    async def __aenter__(self) -> _InMemoryBillingSession:
        self.bound_tenant_id = None
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.bound_tenant_id = None

    def begin(self) -> _InMemoryBillingSession:
        return self


class _InMemorySessionFactory:
    def __init__(self, session: _InMemoryBillingSession) -> None:
        self._session = session

    def __call__(self) -> _InMemoryBillingSession:
        return self._session


def _build_test_app(
    *,
    tenants: list[Tenant],
    tables: list[RestaurantTable],
    orders: list[Order],
    order_items: list[OrderItem],
    redis_client: InMemoryRedis | None = None,
    default_tax_rate: Decimal = Decimal("0.10"),
    default_currency: str = "TRY",
) -> tuple[Any, Any, InMemoryRedis]:
    config_mod, main_mod = _load_billing_modules()
    settings = config_mod.BillingReportsServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        default_tax_rate=default_tax_rate,
        default_currency=default_currency,
    )
    redis = redis_client if redis_client is not None else InMemoryRedis(healthy=True)
    session = _InMemoryBillingSession(
        tenants=tenants,
        tables=tables,
        orders=orders,
        order_items=order_items,
    )
    app = main_mod.create_app(
        settings,
        redis_client=redis,
        db_session_factory=_InMemorySessionFactory(session),
    )
    return app, settings, redis


def _make_order(
    *,
    tenant_id: UUID,
    table_id: UUID,
    source: OrderSource,
    status: OrderStatus,
    created_at: datetime,
    bill_id: UUID | None = None,
) -> Order:
    return Order(
        id=uuid4(),
        tenant_id=tenant_id,
        table_id=table_id,
        bill_id=bill_id,
        source=source.value,
        status=status.value,
        subtotal=Decimal("0.00"),
        created_at=created_at,
        updated_at=created_at,
    )


def _make_order_item(
    *,
    tenant_id: UUID,
    order_id: UUID,
    menu_item_id: UUID,
    name: str,
    quantity: int,
    unit_price: Decimal,
    created_at: datetime,
) -> OrderItem:
    return OrderItem(
        id=uuid4(),
        tenant_id=tenant_id,
        order_id=order_id,
        menu_item_id=menu_item_id,
        item_name=name,
        quantity=quantity,
        unit_price=unit_price,
        line_total=(unit_price * quantity).quantize(Decimal("0.01")),
        created_at=created_at,
    )


@pytest.mark.asyncio
async def test_preview_table_bill_aggregates_unpaid_orders_excludes_paid_and_cancelled_and_flags_blocking() -> (  # noqa: E501
    None
):
    tenant_id = uuid4()
    table_id = uuid4()
    kebap_id = uuid4()
    ayran_id = uuid4()
    base_time = datetime(2026, 12, 10, 18, 0, 0, tzinfo=UTC)

    tenant = Tenant(
        id=tenant_id,
        slug="bistro-istanbul",
        name="Bistro Istanbul",
        currency="TRY",
        tax_rate=Decimal("0.1000"),
    )
    table = RestaurantTable(
        id=table_id,
        tenant_id=tenant_id,
        table_number=5,
        name="Table 5",
        capacity=4,
        status=TableStatus.AWAITING_ORDER.value,
        qr_version=1,
    )

    order_ready = _make_order(
        tenant_id=tenant_id,
        table_id=table_id,
        source=OrderSource.WAITER,
        status=OrderStatus.READY,
        created_at=base_time,
    )
    order_preparing = _make_order(
        tenant_id=tenant_id,
        table_id=table_id,
        source=OrderSource.QR,
        status=OrderStatus.PREPARING,
        created_at=base_time + timedelta(minutes=7),
    )
    order_cancelled = _make_order(
        tenant_id=tenant_id,
        table_id=table_id,
        source=OrderSource.WAITER,
        status=OrderStatus.CANCELLED,
        created_at=base_time + timedelta(minutes=2),
    )
    order_paid = _make_order(
        tenant_id=tenant_id,
        table_id=table_id,
        source=OrderSource.WAITER,
        status=OrderStatus.PAID,
        created_at=base_time - timedelta(hours=2),
        bill_id=uuid4(),
    )

    items = [
        _make_order_item(
            tenant_id=tenant_id,
            order_id=order_ready.id,
            menu_item_id=kebap_id,
            name="Adana Kebap",
            quantity=1,
            unit_price=Decimal("180.00"),
            created_at=base_time,
        ),
        _make_order_item(
            tenant_id=tenant_id,
            order_id=order_ready.id,
            menu_item_id=ayran_id,
            name="Ayran",
            quantity=2,
            unit_price=Decimal("30.00"),
            created_at=base_time + timedelta(seconds=1),
        ),
        # Same item + same price in second active order -> merges with first Adana Kebap row.
        _make_order_item(
            tenant_id=tenant_id,
            order_id=order_preparing.id,
            menu_item_id=kebap_id,
            name="Adana Kebap",
            quantity=1,
            unit_price=Decimal("180.00"),
            created_at=base_time + timedelta(minutes=7),
        ),
        # Historical price change on Ayran -> stays a separate receipt line.
        _make_order_item(
            tenant_id=tenant_id,
            order_id=order_preparing.id,
            menu_item_id=ayran_id,
            name="Ayran",
            quantity=1,
            unit_price=Decimal("35.00"),
            created_at=base_time + timedelta(minutes=7, seconds=1),
        ),
        # Cancelled and paid order lines must never be included in preview totals.
        _make_order_item(
            tenant_id=tenant_id,
            order_id=order_cancelled.id,
            menu_item_id=kebap_id,
            name="Adana Kebap",
            quantity=5,
            unit_price=Decimal("180.00"),
            created_at=base_time + timedelta(minutes=2),
        ),
        _make_order_item(
            tenant_id=tenant_id,
            order_id=order_paid.id,
            menu_item_id=ayran_id,
            name="Ayran",
            quantity=4,
            unit_price=Decimal("30.00"),
            created_at=base_time - timedelta(hours=2),
        ),
    ]

    app, settings, _ = _build_test_app(
        tenants=[tenant],
        tables=[table],
        orders=[order_preparing, order_paid, order_ready, order_cancelled],
        order_items=items,
    )
    token = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant_id,
        role=UserRole.CASHIER,
        settings=settings,
    )

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        response = await client.get(
            f"/api/v1/bills/table/{table_id}",
            headers={"Authorization": f"Bearer {token}"},
        )

    assert response.status_code == 200
    payload = response.json()
    assert set(payload.keys()) == {
        "table_id",
        "table_number",
        "table_name",
        "table_status",
        "can_close",
        "blocking_orders",
        "orders",
        "items",
        "subtotal",
        "tax_rate",
        "tax_amount",
        "grand_total",
        "currency",
    }
    assert payload["table_id"] == str(table_id)
    assert payload["table_number"] == 5
    assert payload["table_name"] == "Table 5"
    assert payload["table_status"] == "awaiting_order"
    assert payload["can_close"] is False
    assert payload["blocking_orders"] == [
        {
            "order_id": str(order_preparing.id),
            "status": "preparing",
            "created_at": "2026-12-10T18:07:00Z",
        }
    ]
    assert payload["orders"] == [
        {
            "order_id": str(order_ready.id),
            "source": "waiter",
            "status": "ready",
            "created_at": "2026-12-10T18:00:00Z",
        },
        {
            "order_id": str(order_preparing.id),
            "source": "qr",
            "status": "preparing",
            "created_at": "2026-12-10T18:07:00Z",
        },
    ]
    assert payload["items"] == [
        {
            "menu_item_id": str(kebap_id),
            "name": "Adana Kebap",
            "quantity": 2,
            "unit_price": "180.00",
            "line_total": "360.00",
        },
        {
            "menu_item_id": str(ayran_id),
            "name": "Ayran",
            "quantity": 2,
            "unit_price": "30.00",
            "line_total": "60.00",
        },
        {
            "menu_item_id": str(ayran_id),
            "name": "Ayran",
            "quantity": 1,
            "unit_price": "35.00",
            "line_total": "35.00",
        },
    ]
    assert payload["subtotal"] == "455.00"
    assert payload["tax_rate"] == "0.10"
    assert payload["tax_amount"] == "45.50"
    assert payload["grand_total"] == "500.50"
    assert payload["currency"] == "TRY"


@pytest.mark.asyncio
async def test_preview_table_bill_closable_when_all_active_orders_ready_or_delivered() -> None:
    tenant_id = uuid4()
    table_id = uuid4()
    item_id = uuid4()
    now = datetime(2026, 12, 10, 19, 0, 0, tzinfo=UTC)

    tenant = Tenant(
        id=tenant_id,
        slug="aegean-kitchen",
        name="Aegean Kitchen",
        currency="EUR",
        tax_rate=Decimal("0.0800"),
    )
    table = RestaurantTable(
        id=table_id,
        tenant_id=tenant_id,
        table_number=2,
        name="Patio 2",
        capacity=2,
        status=TableStatus.OCCUPIED.value,
        qr_version=1,
    )
    order_1 = _make_order(
        tenant_id=tenant_id,
        table_id=table_id,
        source=OrderSource.WAITER,
        status=OrderStatus.READY,
        created_at=now,
    )
    order_2 = _make_order(
        tenant_id=tenant_id,
        table_id=table_id,
        source=OrderSource.QR,
        status=OrderStatus.DELIVERED,
        created_at=now + timedelta(minutes=5),
    )
    items = [
        _make_order_item(
            tenant_id=tenant_id,
            order_id=order_1.id,
            menu_item_id=item_id,
            name="Sea Bass",
            quantity=1,
            unit_price=Decimal("25.00"),
            created_at=now,
        ),
        _make_order_item(
            tenant_id=tenant_id,
            order_id=order_2.id,
            menu_item_id=item_id,
            name="Sea Bass",
            quantity=1,
            unit_price=Decimal("25.00"),
            created_at=now + timedelta(minutes=5),
        ),
    ]

    app, settings, _ = _build_test_app(
        tenants=[tenant],
        tables=[table],
        orders=[order_1, order_2],
        order_items=items,
    )
    token = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant_id,
        role=UserRole.WAITER,
        settings=settings,
    )

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        response = await client.get(
            f"/api/v1/bills/table/{table_id}",
            headers={"Authorization": f"Bearer {token}"},
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["can_close"] is True
    assert payload["blocking_orders"] == []
    assert len(payload["orders"]) == 2
    assert payload["subtotal"] == "50.00"
    assert payload["tax_rate"] == "0.08"
    assert payload["tax_amount"] == "4.00"
    assert payload["grand_total"] == "54.00"
    assert payload["currency"] == "EUR"


@pytest.mark.asyncio
async def test_preview_table_bill_empty_table_returns_zero_totals_and_cannot_close() -> None:
    tenant_id = uuid4()
    table_id = uuid4()
    now = datetime(2026, 12, 10, 17, 0, 0, tzinfo=UTC)

    tenant = Tenant(
        id=tenant_id,
        slug="bistro-istanbul",
        name="Bistro Istanbul",
        currency="TRY",
        tax_rate=Decimal("0.1000"),
    )
    table = RestaurantTable(
        id=table_id,
        tenant_id=tenant_id,
        table_number=1,
        name="Table 1",
        capacity=4,
        status=TableStatus.EMPTY.value,
        qr_version=1,
    )
    # Only historical paid/cancelled orders exist; active unpaid set is empty.
    paid_order = _make_order(
        tenant_id=tenant_id,
        table_id=table_id,
        source=OrderSource.WAITER,
        status=OrderStatus.PAID,
        created_at=now,
        bill_id=uuid4(),
    )
    # Also ensure an order that has bill_id set even with an active status is excluded by SQL.
    orphaned_billed_order = _make_order(
        tenant_id=tenant_id,
        table_id=table_id,
        source=OrderSource.WAITER,
        status=OrderStatus.DELIVERED,
        created_at=now + timedelta(minutes=1),
        bill_id=uuid4(),
    )

    app, settings, _ = _build_test_app(
        tenants=[tenant],
        tables=[table],
        orders=[paid_order, orphaned_billed_order],
        order_items=[],
    )
    token = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant_id,
        role=UserRole.MANAGER,
        settings=settings,
    )

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        response = await client.get(
            f"/api/v1/bills/table/{table_id}",
            headers={"Authorization": f"Bearer {token}"},
        )

    assert response.status_code == 200
    assert response.json() == {
        "table_id": str(table_id),
        "table_number": 1,
        "table_name": "Table 1",
        "table_status": "empty",
        "can_close": False,
        "blocking_orders": [],
        "orders": [],
        "items": [],
        "subtotal": "0.00",
        "tax_rate": "0.10",
        "tax_amount": "0.00",
        "grand_total": "0.00",
        "currency": "TRY",
    }


@pytest.mark.asyncio
async def test_preview_table_bill_rbac_allows_cashier_waiter_manager_and_denies_chef_or_unauth() -> (  # noqa: E501
    None
):
    tenant_id = uuid4()
    table_id = uuid4()
    tenant = Tenant(
        id=tenant_id,
        slug="bistro-istanbul",
        name="Bistro Istanbul",
        currency="TRY",
        tax_rate=Decimal("0.1000"),
    )
    table = RestaurantTable(
        id=table_id,
        tenant_id=tenant_id,
        table_number=3,
        name="Table 3",
        capacity=4,
        status=TableStatus.EMPTY.value,
        qr_version=1,
    )
    app, settings, redis = _build_test_app(
        tenants=[tenant],
        tables=[table],
        orders=[],
        order_items=[],
    )

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        for role in (UserRole.CASHIER, UserRole.WAITER, UserRole.MANAGER):
            tok = create_access_token(
                user_id=uuid4(),
                tenant_id=tenant_id,
                role=role,
                settings=settings,
            )
            res = await client.get(
                f"/api/v1/bills/table/{table_id}",
                headers={"Authorization": f"Bearer {tok}"},
            )
            assert res.status_code == 200

        chef_tok = create_access_token(
            user_id=uuid4(),
            tenant_id=tenant_id,
            role=UserRole.CHEF,
            settings=settings,
        )
        chef_res = await client.get(
            f"/api/v1/bills/table/{table_id}",
            headers={"Authorization": f"Bearer {chef_tok}"},
        )
        assert chef_res.status_code == 403

        unauth_res = await client.get(f"/api/v1/bills/table/{table_id}")
        assert unauth_res.status_code == 401

        bad_tok_res = await client.get(
            f"/api/v1/bills/table/{table_id}",
            headers={"Authorization": "Bearer not-a-jwt"},
        )
        assert bad_tok_res.status_code == 401

        expired_tok = create_access_token(
            user_id=uuid4(),
            tenant_id=tenant_id,
            role=UserRole.CASHIER,
            settings=settings,
            expires_delta=timedelta(minutes=-5),
        )
        expired_res = await client.get(
            f"/api/v1/bills/table/{table_id}",
            headers={"Authorization": f"Bearer {expired_tok}"},
        )
        assert expired_res.status_code == 401

        revoked_tok = create_access_token(
            user_id=uuid4(),
            tenant_id=tenant_id,
            role=UserRole.CASHIER,
            settings=settings,
        )
        payload = decode_jwt_token(revoked_tok, expected_type="access", settings=settings)
        await redis.set(f"revoked_jti:{payload.jti}", "1", ex=60)
        revoked_res = await client.get(
            f"/api/v1/bills/table/{table_id}",
            headers={"Authorization": f"Bearer {revoked_tok}"},
        )
        assert revoked_res.status_code == 401


@pytest.mark.asyncio
async def test_preview_table_bill_enforces_tenant_isolation_and_404_on_unknown_table() -> None:
    tenant_a_id = uuid4()
    tenant_b_id = uuid4()
    table_b_id = uuid4()

    tenant_a = Tenant(
        id=tenant_a_id,
        slug="bistro-istanbul",
        name="Bistro Istanbul",
        currency="TRY",
        tax_rate=Decimal("0.1000"),
    )
    tenant_b = Tenant(
        id=tenant_b_id,
        slug="aegean-kitchen",
        name="Aegean Kitchen",
        currency="TRY",
        tax_rate=Decimal("0.1000"),
    )
    table_b = RestaurantTable(
        id=table_b_id,
        tenant_id=tenant_b_id,
        table_number=8,
        name="Aegean Table 8",
        capacity=6,
        status=TableStatus.OCCUPIED.value,
        qr_version=1,
    )

    app, settings, _ = _build_test_app(
        tenants=[tenant_a, tenant_b],
        tables=[table_b],
        orders=[],
        order_items=[],
    )
    tenant_a_cashier = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant_a_id,
        role=UserRole.CASHIER,
        settings=settings,
    )

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        cross_tenant_res = await client.get(
            f"/api/v1/bills/table/{table_b_id}",
            headers={"Authorization": f"Bearer {tenant_a_cashier}"},
        )
        assert cross_tenant_res.status_code == 404
        assert cross_tenant_res.json()["detail"] == "Table not found."

        missing_res = await client.get(
            f"/api/v1/bills/table/{uuid4()}",
            headers={"Authorization": f"Bearer {tenant_a_cashier}"},
        )
        assert missing_res.status_code == 404

        invalid_uuid_res = await client.get(
            "/api/v1/bills/table/not-a-uuid",
            headers={"Authorization": f"Bearer {tenant_a_cashier}"},
        )
        assert invalid_uuid_res.status_code == 422


@pytest.mark.asyncio
async def test_preview_table_bill_falls_back_to_service_settings_when_tenant_row_missing() -> None:
    tenant_id = uuid4()
    table_id = uuid4()
    item_id = uuid4()
    now = datetime(2026, 12, 10, 20, 0, 0, tzinfo=UTC)

    table = RestaurantTable(
        id=table_id,
        tenant_id=tenant_id,
        table_number=4,
        name="Table 4",
        capacity=4,
        status=TableStatus.OCCUPIED.value,
        qr_version=1,
    )
    order = _make_order(
        tenant_id=tenant_id,
        table_id=table_id,
        source=OrderSource.WAITER,
        status=OrderStatus.READY,
        created_at=now,
    )
    item = _make_order_item(
        tenant_id=tenant_id,
        order_id=order.id,
        menu_item_id=item_id,
        name="Baklava",
        quantity=1,
        unit_price=Decimal("100.00"),
        created_at=now,
    )

    app, settings, _ = _build_test_app(
        tenants=[],
        tables=[table],
        orders=[order],
        order_items=[item],
        default_tax_rate=Decimal("0.18"),
        default_currency="USD",
    )
    token = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant_id,
        role=UserRole.CASHIER,
        settings=settings,
    )

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        response = await client.get(
            f"/api/v1/bills/table/{table_id}",
            headers={"Authorization": f"Bearer {token}"},
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["subtotal"] == "100.00"
    assert payload["tax_rate"] == "0.18"
    assert payload["tax_amount"] == "18.00"
    assert payload["grand_total"] == "118.00"
    assert payload["currency"] == "USD"
