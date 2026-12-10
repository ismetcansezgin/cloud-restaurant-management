"""Unit tests for Day 07 menu-stock-service stock updates, table CRUD, and QR tokens."""

from __future__ import annotations

import importlib
import json
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import IntegrityError
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis

from shared.audit import AuditAction
from shared.models import MenuItem, RestaurantTable, StockLedger, TableStatus, Tenant, UserRole
from shared.security import create_access_token, decode_qr_token

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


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

    def scalars(self) -> _FakeScalarSequence:
        return _FakeScalarSequence(self._rows)


class _InMemoryMenuTableSession:
    """AsyncSession double enforcing RLS and tracking stock ledger, tables, and audit logs."""

    def __init__(
        self,
        tenants: list[Tenant],
        items: list[MenuItem],
        tables: list[RestaurantTable],
    ) -> None:
        self._tenants = tenants
        self._items = items
        self._tables = tables
        self.stock_ledger: list[StockLedger] = []
        self.audit_logs: list[dict[str, Any]] = []
        self._pending: list[Any] = []
        self.bound_tenant_id: str | None = None

    def add(self, instance: Any) -> None:
        self._pending.append(instance)

    async def flush(self) -> None:
        for obj in self._pending:
            if isinstance(obj, MenuItem):
                if obj.id is None:
                    obj.id = uuid4()
                if obj not in self._items:
                    self._items.append(obj)
            elif isinstance(obj, RestaurantTable):
                if obj.id is None:
                    obj.id = uuid4()
                duplicate = any(
                    t is not obj
                    and t.tenant_id == obj.tenant_id
                    and t.table_number == obj.table_number
                    for t in self._tables
                )
                if duplicate:
                    raise IntegrityError("duplicate table_number", {}, Exception("unique"))
                if obj not in self._tables:
                    self._tables.append(obj)
            elif isinstance(obj, StockLedger):
                if obj.id is None:
                    obj.id = uuid4()
                if obj not in self.stock_ledger:
                    self.stock_ledger.append(obj)
        self._pending.clear()

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        sql = str(statement)
        if "set_config('app.tenant_id'" in sql and params is not None:
            self.bound_tenant_id = str(params["tenant_id"])
            return _FakeExecuteResult([])

        if "INSERT INTO audit_logs" in sql and params is not None:
            if self.bound_tenant_id is None or str(params["tenant_id"]) != self.bound_tenant_id:
                raise AssertionError("Audit log write violated tenant RLS binding.")
            self.audit_logs.append(
                {
                    "id": params["id"],
                    "tenant_id": params["tenant_id"],
                    "user_id": params["user_id"],
                    "action": params["action"],
                    "entity_type": params["entity_type"],
                    "entity_id": params["entity_id"],
                    "metadata": json.loads(params["metadata"]),
                    "created_at": params["created_at"],
                }
            )
            return _FakeExecuteResult([])

        if getattr(statement, "is_update", False) and getattr(statement, "table", None) is not None:
            if statement.table.name == "tables":
                matched = self._match_tables(statement)
                if not matched:
                    return _FakeExecuteResult([])
                table = matched[0]
                table.qr_version += 1
                table.updated_at = datetime.now(UTC)
                return _FakeExecuteResult([table])

        column_descriptions = getattr(statement, "column_descriptions", None)
        first_desc = column_descriptions[0] if column_descriptions else {}
        entity = first_desc.get("entity")
        expr = first_desc.get("expr")

        if entity is Tenant and getattr(expr, "name", None) == "currency":
            criteria = self._extract_criteria(statement)
            target_id = criteria.get("id")
            matched_currencies = [t.currency for t in self._tenants if t.id == target_id]
            return _FakeExecuteResult(matched_currencies)

        if entity is MenuItem:
            return _FakeExecuteResult(self._match_items(statement))

        if entity is RestaurantTable:
            return _FakeExecuteResult(self._match_tables(statement))

        raise AssertionError(f"Unexpected statement in test double: {sql}")

    def _extract_criteria(self, statement: Any) -> dict[str, Any]:
        values: dict[str, Any] = {}
        for criterion in getattr(statement, "_where_criteria", ()):
            left = getattr(criterion, "left", None)
            right = getattr(criterion, "right", None)
            col_name = getattr(left, "name", None)
            if col_name is not None and hasattr(right, "value"):
                values[col_name] = right.value
        return values

    def _match_items(self, statement: Any) -> list[MenuItem]:
        if self.bound_tenant_id is None:
            return []
        criteria = self._extract_criteria(statement)
        matched = [
            item
            for item in self._items
            if str(item.tenant_id) == self.bound_tenant_id
            and ("id" not in criteria or item.id == criteria["id"])
            and ("tenant_id" not in criteria or item.tenant_id == criteria["tenant_id"])
        ]
        matched.sort(key=lambda it: (it.category, it.name))
        return matched

    def _match_tables(self, statement: Any) -> list[RestaurantTable]:
        if self.bound_tenant_id is None:
            return []
        criteria = self._extract_criteria(statement)
        matched = [
            table
            for table in self._tables
            if str(table.tenant_id) == self.bound_tenant_id
            and ("id" not in criteria or table.id == criteria["id"])
            and ("tenant_id" not in criteria or table.tenant_id == criteria["tenant_id"])
            and (
                "table_number" not in criteria
                or table.table_number == criteria["table_number"]
            )
        ]
        matched.sort(key=lambda t: t.table_number)
        return matched

    async def __aenter__(self) -> _InMemoryMenuTableSession:
        self.bound_tenant_id = None
        self._pending = []
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if exc_type is not None:
            self._pending.clear()
        self.bound_tenant_id = None

    def begin(self) -> _InMemoryMenuTableSession:
        return self


def _load_menu_modules() -> tuple[ModuleType, ModuleType]:
    service_path = ROOT_DIR / "services" / "menu-stock-service"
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


@pytest.mark.asyncio
async def test_stock_update_ledger_audit_cache_invalidation_and_pubsub(
    fake_redis: InMemoryRedis,
) -> None:
    config_mod, main_mod = _load_menu_modules()
    settings = config_mod.MenuStockServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    now = datetime.now(UTC)
    tenant_a = Tenant(id=uuid4(), slug="bistro", name="Bistro", currency="TRY", is_active=True)
    tenant_b = Tenant(id=uuid4(), slug="aegean", name="Aegean", currency="TRY", is_active=True)

    item_a = MenuItem(
        id=uuid4(),
        tenant_id=tenant_a.id,
        name="Adana Kebap",
        category="Main Course",
        description="Spiced lamb kebab",
        price=Decimal("180.00"),
        stock_qty=12,
        is_available=True,
        created_at=now,
        updated_at=now,
    )
    item_b = MenuItem(
        id=uuid4(),
        tenant_id=tenant_b.id,
        name="Sea Bass",
        category="Main Course",
        description=None,
        price=Decimal("240.00"),
        stock_qty=8,
        is_available=True,
        created_at=now,
        updated_at=now,
    )

    session = _InMemoryMenuTableSession([tenant_a, tenant_b], [item_a, item_b], [])
    app = main_mod.create_app(
        settings,
        redis_client=fake_redis,
        db_session_factory=lambda: session,
    )

    manager_id = uuid4()
    manager_token = create_access_token(
        user_id=manager_id,
        tenant_id=tenant_a.id,
        role=UserRole.MANAGER,
        settings=settings,
    )
    mgr_headers = {"Authorization": f"Bearer {manager_token}"}

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Unauthenticated -> 401.
        assert (
            await client.patch(f"/api/v1/menu/{item_a.id}/stock", json={"stock_qty": 0})
        ).status_code == 401

        # Non-manager roles -> 403.
        for role in (UserRole.WAITER, UserRole.CHEF, UserRole.CASHIER):
            token = create_access_token(
                user_id=uuid4(),
                tenant_id=tenant_a.id,
                role=role,
                settings=settings,
            )
            res = await client.patch(
                f"/api/v1/menu/{item_a.id}/stock",
                headers={"Authorization": f"Bearer {token}"},
                json={"stock_qty": 0},
            )
            assert res.status_code == 403

        # Negative stock -> 422.
        bad_res = await client.patch(
            f"/api/v1/menu/{item_a.id}/stock",
            headers=mgr_headers,
            json={"stock_qty": -1},
        )
        assert bad_res.status_code == 422

        # Cross-tenant update -> 404 with zero side effects.
        cross_res = await client.patch(
            f"/api/v1/menu/{item_b.id}/stock",
            headers=mgr_headers,
            json={"stock_qty": 0},
        )
        assert cross_res.status_code == 404
        assert len(session.stock_ledger) == 0
        assert len(session.audit_logs) == 0

        # Warm menu cache first, then mark item sold out (stock_qty = 0).
        await client.get("/api/v1/menu", headers=mgr_headers)
        cache_key = f"tenant:{tenant_a.id}:menu"
        assert cache_key in fake_redis.store

        zero_res = await client.patch(
            f"/api/v1/menu/{item_a.id}/stock",
            headers=mgr_headers,
            json={"stock_qty": 0, "reason": "  Manual kitchen 86 adjustment  "},
        )
        assert zero_res.status_code == 200
        zero_body = zero_res.json()
        assert zero_body["id"] == str(item_a.id)
        assert zero_body["stock_qty"] == 0
        assert zero_body["is_available"] is True
        assert zero_body["is_sold_out"] is True

        assert cache_key not in fake_redis.store
        assert len(session.stock_ledger) == 1
        ledger_entry = session.stock_ledger[0]
        assert ledger_entry.delta_qty == -12
        assert ledger_entry.remaining_stock == 0
        assert ledger_entry.created_by_user_id == manager_id
        assert ledger_entry.reason == "Manual kitchen 86 adjustment"

        assert len(session.audit_logs) == 1
        audit_entry = session.audit_logs[0]
        assert audit_entry["action"] == AuditAction.STOCK_UPDATED.value
        assert audit_entry["entity_type"] == "menu_item"
        assert audit_entry["entity_id"] == str(item_a.id)
        assert audit_entry["metadata"] == {
            "previous_stock": 12,
            "stock_qty": 0,
            "delta_qty": -12,
            "reason": "Manual kitchen 86 adjustment",
        }

        assert len(fake_redis.published) == 1
        channel, raw_payload = fake_redis.published[0]
        assert channel == f"tenant:{tenant_a.id}:tables"
        event_payload = json.loads(raw_payload)
        assert event_payload["event"] == "stock_updated"
        assert event_payload["tenant_id"] == str(tenant_a.id)
        assert event_payload["menu_item_id"] == str(item_a.id)
        assert event_payload["stock_qty"] == 0
        assert event_payload["is_sold_out"] is True
        assert event_payload["timestamp"].endswith("Z")

        # Restock item -> is_sold_out becomes False, delta +15, blank reason normalized to None.
        restock_res = await client.patch(
            f"/api/v1/menu/{item_a.id}/stock",
            headers=mgr_headers,
            json={"stock_qty": 15, "reason": "   "},
        )
        assert restock_res.status_code == 200
        restock_body = restock_res.json()
        assert restock_body["stock_qty"] == 15
        assert restock_body["is_sold_out"] is False
        assert session.stock_ledger[1].delta_qty == 15
        assert session.stock_ledger[1].reason is None
        assert len(fake_redis.published) == 2


@pytest.mark.asyncio
async def test_tables_list_create_update_rbac_isolation_and_events(
    fake_redis: InMemoryRedis,
) -> None:
    config_mod, main_mod = _load_menu_modules()
    settings = config_mod.MenuStockServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    now = datetime.now(UTC)
    tenant_a = Tenant(id=uuid4(), slug="bistro", name="Bistro", currency="TRY", is_active=True)
    tenant_b = Tenant(id=uuid4(), slug="aegean", name="Aegean", currency="TRY", is_active=True)

    table_a5 = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant_a.id,
        table_number=5,
        name="Table 5",
        capacity=4,
        status=TableStatus.EMPTY.value,
        qr_version=1,
        created_at=now,
        updated_at=now,
    )
    table_a1 = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant_a.id,
        table_number=1,
        name="Table 1",
        capacity=2,
        status=TableStatus.OCCUPIED.value,
        qr_version=1,
        created_at=now,
        updated_at=now,
    )
    table_b1 = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant_b.id,
        table_number=1,
        name="Aegean 1",
        capacity=6,
        status=TableStatus.EMPTY.value,
        qr_version=1,
        created_at=now,
        updated_at=now,
    )

    session = _InMemoryMenuTableSession(
        [tenant_a, tenant_b],
        [],
        [table_a5, table_a1, table_b1],
    )
    app = main_mod.create_app(
        settings,
        redis_client=fake_redis,
        db_session_factory=lambda: session,
    )

    manager_token = create_access_token(
        user_id=uuid4(), tenant_id=tenant_a.id, role=UserRole.MANAGER, settings=settings
    )
    waiter_token = create_access_token(
        user_id=uuid4(), tenant_id=tenant_a.id, role=UserRole.WAITER, settings=settings
    )
    cashier_token = create_access_token(
        user_id=uuid4(), tenant_id=tenant_a.id, role=UserRole.CASHIER, settings=settings
    )
    chef_token = create_access_token(
        user_id=uuid4(), tenant_id=tenant_a.id, role=UserRole.CHEF, settings=settings
    )
    tenant_b_mgr_token = create_access_token(
        user_id=uuid4(), tenant_id=tenant_b.id, role=UserRole.MANAGER, settings=settings
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # GET /tables: unauthenticated -> 401, chef -> 403, waiter/cashier/manager -> 200 sorted.
        assert (await client.get("/api/v1/tables")).status_code == 401
        assert (
            await client.get("/api/v1/tables", headers={"Authorization": f"Bearer {chef_token}"})
        ).status_code == 403

        for token in (waiter_token, cashier_token, manager_token):
            res = await client.get(
                "/api/v1/tables",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert res.status_code == 200
            items = res.json()["items"]
            assert [it["table_number"] for it in items] == [1, 5]
            assert all(it["name"] != "Aegean 1" for it in items)

        # POST /tables: non-managers -> 403.
        for token in (waiter_token, cashier_token, chef_token):
            res = await client.post(
                "/api/v1/tables",
                headers={"Authorization": f"Bearer {token}"},
                json={"table_number": 13, "name": "Terrace 13", "capacity": 6},
            )
            assert res.status_code == 403

        # Duplicate table_number in same tenant -> 409.
        dup_res = await client.post(
            "/api/v1/tables",
            headers={"Authorization": f"Bearer {manager_token}"},
            json={"table_number": 5, "name": "Duplicate 5", "capacity": 4},
        )
        assert dup_res.status_code == 409

        # Invalid payloads -> 422.
        assert (
            await client.post(
                "/api/v1/tables",
                headers={"Authorization": f"Bearer {manager_token}"},
                json={"table_number": 0, "name": "Zero", "capacity": 4},
            )
        ).status_code == 422
        assert (
            await client.post(
                "/api/v1/tables",
                headers={"Authorization": f"Bearer {manager_token}"},
                json={"table_number": 13, "name": "   ", "capacity": 4},
            )
        ).status_code == 422

        # Manager creates table 13 in tenant A -> 201; tenant B can also create table 13 -> 201.
        create_a = await client.post(
            "/api/v1/tables",
            headers={"Authorization": f"Bearer {manager_token}"},
            json={"table_number": 13, "name": "  Terrace 13  ", "capacity": 6},
        )
        assert create_a.status_code == 201
        created_a = create_a.json()
        assert created_a["table_number"] == 13
        assert created_a["name"] == "Terrace 13"
        assert created_a["status"] == "empty"
        assert created_a["qr_version"] == 1

        create_b = await client.post(
            "/api/v1/tables",
            headers={"Authorization": f"Bearer {tenant_b_mgr_token}"},
            json={"table_number": 13, "name": "Aegean Terrace", "capacity": 8},
        )
        assert create_b.status_code == 201

        # PATCH /tables/{id}: chef & cashier -> 403.
        for token in (chef_token, cashier_token):
            res = await client.patch(
                f"/api/v1/tables/{table_a5.id}",
                headers={"Authorization": f"Bearer {token}"},
                json={"status": "occupied"},
            )
            assert res.status_code == 403

        # Waiter cannot rename or change capacity -> 403.
        waiter_rename = await client.patch(
            f"/api/v1/tables/{table_a5.id}",
            headers={"Authorization": f"Bearer {waiter_token}"},
            json={"name": "VIP 5"},
        )
        assert waiter_rename.status_code == 403

        waiter_combo = await client.patch(
            f"/api/v1/tables/{table_a5.id}",
            headers={"Authorization": f"Bearer {waiter_token}"},
            json={"status": "occupied", "capacity": 8},
        )
        assert waiter_combo.status_code == 403

        # Explicit null / invalid status -> 422.
        assert (
            await client.patch(
                f"/api/v1/tables/{table_a5.id}",
                headers={"Authorization": f"Bearer {manager_token}"},
                json={"name": None},
            )
        ).status_code == 422
        assert (
            await client.patch(
                f"/api/v1/tables/{table_a5.id}",
                headers={"Authorization": f"Bearer {waiter_token}"},
                json={"status": "reserved"},
            )
        ).status_code == 422

        # Cross-tenant PATCH -> 404.
        assert (
            await client.patch(
                f"/api/v1/tables/{table_b1.id}",
                headers={"Authorization": f"Bearer {manager_token}"},
                json={"status": "occupied"},
            )
        ).status_code == 404

        # Waiter updates status empty -> occupied: publishes table_status_changed.
        waiter_status = await client.patch(
            f"/api/v1/tables/{table_a5.id}",
            headers={"Authorization": f"Bearer {waiter_token}"},
            json={"status": "occupied"},
        )
        assert waiter_status.status_code == 200
        assert waiter_status.json()["status"] == "occupied"
        assert len(fake_redis.published) == 1
        channel, raw_payload = fake_redis.published[0]
        assert channel == f"tenant:{tenant_a.id}:tables"
        evt = json.loads(raw_payload)
        assert evt["event"] == "table_status_changed"
        assert evt["tenant_id"] == str(tenant_a.id)
        assert evt["table_id"] == str(table_a5.id)
        assert evt["table_number"] == 5
        assert evt["status"] == "occupied"

        # Manager updates name/capacity only (no status change) -> no extra Pub/Sub event.
        mgr_rename = await client.patch(
            f"/api/v1/tables/{table_a5.id}",
            headers={"Authorization": f"Bearer {manager_token}"},
            json={"name": "Window Table 5", "capacity": 6},
        )
        assert mgr_rename.status_code == 200
        assert mgr_rename.json()["name"] == "Window Table 5"
        assert mgr_rename.json()["capacity"] == 6
        assert len(fake_redis.published) == 1

        # Manager updates status to same value -> no extra Pub/Sub event.
        same_status = await client.patch(
            f"/api/v1/tables/{table_a5.id}",
            headers={"Authorization": f"Bearer {manager_token}"},
            json={"status": "occupied"},
        )
        assert same_status.status_code == 200
        assert len(fake_redis.published) == 1


@pytest.mark.asyncio
async def test_table_qr_token_fetch_and_rotation(
    fake_redis: InMemoryRedis,
) -> None:
    config_mod, main_mod = _load_menu_modules()
    settings = config_mod.MenuStockServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    now = datetime.now(UTC)
    tenant_a = Tenant(id=uuid4(), slug="bistro", name="Bistro", currency="TRY", is_active=True)
    tenant_b = Tenant(id=uuid4(), slug="aegean", name="Aegean", currency="TRY", is_active=True)
    table_a = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant_a.id,
        table_number=5,
        name="Table 5",
        capacity=4,
        status=TableStatus.EMPTY.value,
        qr_version=1,
        created_at=now,
        updated_at=now,
    )
    table_b = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant_b.id,
        table_number=2,
        name="Table 2",
        capacity=4,
        status=TableStatus.EMPTY.value,
        qr_version=1,
        created_at=now,
        updated_at=now,
    )

    session = _InMemoryMenuTableSession([tenant_a, tenant_b], [], [table_a, table_b])
    app = main_mod.create_app(
        settings,
        redis_client=fake_redis,
        db_session_factory=lambda: session,
    )

    manager_id = uuid4()
    manager_token = create_access_token(
        user_id=manager_id, tenant_id=tenant_a.id, role=UserRole.MANAGER, settings=settings
    )
    waiter_token = create_access_token(
        user_id=uuid4(), tenant_id=tenant_a.id, role=UserRole.WAITER, settings=settings
    )
    cashier_token = create_access_token(
        user_id=uuid4(), tenant_id=tenant_a.id, role=UserRole.CASHIER, settings=settings
    )
    chef_token = create_access_token(
        user_id=uuid4(), tenant_id=tenant_a.id, role=UserRole.CHEF, settings=settings
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # GET /tables/{id}/qr-token: chef & cashier -> 403, cross-tenant -> 404.
        for token in (chef_token, cashier_token):
            assert (
                await client.get(
                    f"/api/v1/tables/{table_a.id}/qr-token",
                    headers={"Authorization": f"Bearer {token}"},
                )
            ).status_code == 403

        assert (
            await client.get(
                f"/api/v1/tables/{table_b.id}/qr-token",
                headers={"Authorization": f"Bearer {manager_token}"},
            )
        ).status_code == 404

        # Waiter and Manager receive valid signed QR token matching qr_version=1.
        for token in (waiter_token, manager_token):
            qr_res = await client.get(
                f"/api/v1/tables/{table_a.id}/qr-token",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert qr_res.status_code == 200
            body = qr_res.json()
            assert body["table_id"] == str(table_a.id)
            assert body["table_number"] == 5
            assert body["table_name"] == "Table 5"
            assert body["qr_version"] == 1
            assert body["qr_path"] == f"/qr/{body['qr_token']}"

            claims = decode_qr_token(body["qr_token"], settings=settings)
            assert claims.typ == "table_qr"
            assert claims.tenant_id == tenant_a.id
            assert claims.table_id == table_a.id
            assert claims.table_number == 5
            assert claims.qr_version == 1
            assert datetime.fromisoformat(body["expires_at"]) == datetime.fromtimestamp(
                claims.exp, tz=UTC
            )

        # POST /tables/{id}/qr-token/rotate: waiter/chef/cashier -> 403.
        for token in (waiter_token, chef_token, cashier_token):
            assert (
                await client.post(
                    f"/api/v1/tables/{table_a.id}/qr-token/rotate",
                    headers={"Authorization": f"Bearer {token}"},
                )
            ).status_code == 403

        # Cross-tenant rotate -> 404.
        assert (
            await client.post(
                f"/api/v1/tables/{table_b.id}/qr-token/rotate",
                headers={"Authorization": f"Bearer {manager_token}"},
            )
        ).status_code == 404

        # Manager rotates QR token -> qr_version becomes 2 + QR_TOKEN_ROTATED audit log.
        rot_res = await client.post(
            f"/api/v1/tables/{table_a.id}/qr-token/rotate",
            headers={"Authorization": f"Bearer {manager_token}"},
        )
        assert rot_res.status_code == 200
        rot_body = rot_res.json()
        assert rot_body["qr_version"] == 2
        assert rot_body["qr_path"] == f"/qr/{rot_body['qr_token']}"

        rotated_claims = decode_qr_token(rot_body["qr_token"], settings=settings)
        assert rotated_claims.qr_version == 2
        assert rotated_claims.table_id == table_a.id
        assert rotated_claims.tenant_id == tenant_a.id

        assert len(session.audit_logs) == 1
        audit = session.audit_logs[0]
        assert audit["action"] == AuditAction.QR_TOKEN_ROTATED.value
        assert audit["entity_type"] == "table"
        assert audit["entity_id"] == str(table_a.id)
        assert audit["user_id"] == str(manager_id)
        assert audit["metadata"] == {
            "table_number": 5,
            "previous_qr_version": 1,
            "qr_version": 2,
        }
