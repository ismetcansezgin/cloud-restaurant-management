"""Day 15 offline unit tests for GET /api/v1/tables clean state & per-table QR links.

Covers `@Nizco07` Day 15 deliverable (`docs/IMPLEMENTATION_PLAN.md`):
- Verify `GET /api/v1/tables` returns clean state & QR links per table.
- Verify deterministic ordering, `Cache-Control: no-store`, FR-5 status integrity,
  and signed rotatable `/qr/<token>` links matching `GET /api/v1/tables/{id}/qr-token`.
- Verify RBAC (`waiter`/`manager` receive `qr_path`, `cashier` receives clean state
  with `qr_path=None`, `chef` gets `403`, unauthenticated gets `401`) and strict
  cross-tenant isolation.
- Verify table `qr_path` links resolve against `order-service` `GET /api/v1/qr/{token}/menu`
  and refresh immediately upon table creation, status transition, and QR rotation.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import IntegrityError
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis
from tests.integration.test_concurrent_stock_and_rls import load_service_modules

from shared.audit import AuditAction
from shared.models import (
    MenuItem,
    RestaurantTable,
    TableStatus,
    Tenant,
    UserRole,
)
from shared.security import create_access_token, decode_qr_token

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from scripts.seed import build_seed_plan  # noqa: E402

EXPECTED_TABLE_KEYS: frozenset[str] = frozenset(
    {
        "id",
        "table_number",
        "name",
        "capacity",
        "status",
        "qr_version",
        "qr_path",
        "updated_at",
    }
)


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


class _SharedTableStore:
    """In-memory multi-tenant store shared across `menu-stock-service` and `order-service`."""

    def __init__(
        self,
        tenants: list[Tenant],
        tables: list[RestaurantTable],
        menu_items: list[MenuItem],
    ) -> None:
        self.tenants = tenants
        self.tables = tables
        self.menu_items = menu_items
        self.audit_logs: list[dict[str, Any]] = []

    def session_factory(self) -> _InMemoryTableOrderSession:
        return _InMemoryTableOrderSession(self)


class _InMemoryTableOrderSession:
    """AsyncSession double enforcing RLS and handling table, menu, tenant, and audit queries."""

    def __init__(self, store: _SharedTableStore) -> None:
        self._store = store
        self._pending: list[Any] = []
        self._tx_audit_logs: list[dict[str, Any]] = []
        self.bound_tenant_id: str | None = None

    def add(self, instance: Any) -> None:
        self._pending.append(instance)

    async def flush(self) -> None:
        for obj in self._pending:
            if isinstance(obj, RestaurantTable):
                if obj.id is None:
                    obj.id = uuid4()
                duplicate = any(
                    t is not obj
                    and t.tenant_id == obj.tenant_id
                    and t.table_number == obj.table_number
                    for t in self._store.tables
                )
                if duplicate:
                    raise IntegrityError("duplicate table_number", {}, Exception("unique"))
                if obj not in self._store.tables:
                    self._store.tables.append(obj)
        self._pending.clear()

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        sql = str(statement)
        if "set_config('app.tenant_id'" in sql and params is not None:
            self.bound_tenant_id = str(params["tenant_id"])
            return _FakeExecuteResult([])

        if "INSERT INTO audit_logs" in sql and params is not None:
            if self.bound_tenant_id is None or str(params["tenant_id"]) != self.bound_tenant_id:
                raise AssertionError("Audit log write violated tenant RLS binding.")
            self._tx_audit_logs.append(
                {
                    "id": params["id"],
                    "tenant_id": params["tenant_id"],
                    "user_id": params["user_id"],
                    "action": params["action"],
                    "entity_type": params["entity_type"],
                    "entity_id": params["entity_id"],
                    "metadata": json.loads(params["metadata"]),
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

        if entity is Tenant:
            return _FakeExecuteResult(self._match_tenants(statement))

        if entity is RestaurantTable:
            return _FakeExecuteResult(self._match_tables(statement))

        if entity is MenuItem:
            return _FakeExecuteResult(self._match_menu_items(statement))

        if "FROM orders" in sql:
            return _FakeExecuteResult([])

        raise AssertionError(f"Unexpected statement in test double: {sql}")

    def _extract_criteria(self, statement: Any) -> dict[str, Any]:
        values: dict[str, Any] = {}
        for criterion in getattr(statement, "_where_criteria", ()):
            left = getattr(criterion, "left", None)
            right = getattr(criterion, "right", None)
            col_name = getattr(left, "name", None)
            if col_name is None:
                continue
            if hasattr(right, "value"):
                values[col_name] = right.value
            else:
                values[col_name] = True
        return values

    def _match_tenants(self, statement: Any) -> list[Tenant]:
        criteria = self._extract_criteria(statement)
        matched: list[Tenant] = []
        for tenant in self._store.tenants:
            if "id" in criteria and tenant.id != criteria["id"]:
                continue
            if criteria.get("is_active") is True and not tenant.is_active:
                continue
            matched.append(tenant)
        return matched

    def _match_tables(self, statement: Any) -> list[RestaurantTable]:
        if self.bound_tenant_id is None:
            return []
        criteria = self._extract_criteria(statement)
        matched = [
            table
            for table in self._store.tables
            if str(table.tenant_id) == self.bound_tenant_id
            and ("id" not in criteria or table.id == criteria["id"])
            and ("tenant_id" not in criteria or table.tenant_id == criteria["tenant_id"])
            and (
                "table_number" not in criteria
                or table.table_number == criteria["table_number"]
            )
        ]
        matched.sort(key=lambda t: (t.table_number, str(t.id)))
        return matched

    def _match_menu_items(self, statement: Any) -> list[MenuItem]:
        if self.bound_tenant_id is None:
            return []
        criteria = self._extract_criteria(statement)
        matched = [
            item
            for item in self._store.menu_items
            if str(item.tenant_id) == self.bound_tenant_id
            and ("id" not in criteria or item.id == criteria["id"])
            and ("tenant_id" not in criteria or item.tenant_id == criteria["tenant_id"])
        ]
        matched.sort(key=lambda it: (it.category, it.name))
        return matched

    async def __aenter__(self) -> _InMemoryTableOrderSession:
        self.bound_tenant_id = None
        self._pending = []
        self._tx_audit_logs = []
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if exc_type is None:
            self._store.audit_logs.extend(self._tx_audit_logs)
        else:
            self._pending.clear()
        self._tx_audit_logs = []
        self.bound_tenant_id = None

    def begin(self) -> _InMemoryTableOrderSession:
        return self


def _build_seeded_store(*, shuffle_tables: bool = True) -> _SharedTableStore:
    now = datetime.now(UTC)
    tenants: list[Tenant] = []
    tables: list[RestaurantTable] = []
    menu_items: list[MenuItem] = []

    for tenant_spec in build_seed_plan():
        tenants.append(
            Tenant(
                id=tenant_spec.id,
                slug=tenant_spec.slug,
                name=tenant_spec.name,
                currency=tenant_spec.currency,
                tax_rate=tenant_spec.tax_rate,
                is_active=True,
                created_at=now,
                updated_at=now,
            )
        )
        tenant_tables = [
            RestaurantTable(
                id=table_spec.id,
                tenant_id=tenant_spec.id,
                table_number=table_spec.table_number,
                name=table_spec.name,
                capacity=table_spec.capacity,
                status=TableStatus.EMPTY.value,
                qr_version=1,
                created_at=now,
                updated_at=now,
            )
            for table_spec in tenant_spec.tables
        ]
        if shuffle_tables:
            tenant_tables.reverse()
        tables.extend(tenant_tables)

        for item_spec in tenant_spec.menu_items:
            menu_items.append(
                MenuItem(
                    id=item_spec.id,
                    tenant_id=tenant_spec.id,
                    name=item_spec.name,
                    category=item_spec.category,
                    description=item_spec.description,
                    price=item_spec.price,
                    stock_qty=item_spec.stock_qty,
                    is_available=item_spec.is_available,
                    created_at=now,
                    updated_at=now,
                )
            )

    return _SharedTableStore(tenants, tables, menu_items)


@pytest.mark.asyncio
async def test_get_tables_returns_clean_sorted_state_and_valid_qr_links_for_waiter_and_manager(
    fake_redis: InMemoryRedis,
) -> None:
    store = _build_seeded_store(shuffle_tables=True)
    bistro = next(t for t in store.tenants if t.slug == "bistro-istanbul")
    aegean = next(t for t in store.tenants if t.slug == "aegean-kitchen")

    # Vary statuses on Bistro tables to verify clean FR-5 representation.
    for table in store.tables:
        if table.tenant_id == bistro.id and table.table_number == 2:
            table.status = TableStatus.OCCUPIED.value
        elif table.tenant_id == bistro.id and table.table_number == 5:
            table.status = TableStatus.AWAITING_ORDER.value

    menu_cfg_cls, create_menu_app = load_service_modules(
        "menu-stock-service", "MenuStockServiceSettings"
    )
    settings = menu_cfg_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    app = create_menu_app(
        settings,
        redis_client=fake_redis,
        db_session_factory=store.session_factory,
    )

    waiter_tok = create_access_token(
        user_id=uuid4(), tenant_id=bistro.id, role=UserRole.WAITER, settings=settings
    )
    manager_tok = create_access_token(
        user_id=uuid4(), tenant_id=bistro.id, role=UserRole.MANAGER, settings=settings
    )
    aegean_waiter_tok = create_access_token(
        user_id=uuid4(), tenant_id=aegean.id, role=UserRole.WAITER, settings=settings
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        bistro_table_ids: set[str] = set()
        for role_label, token in (("waiter", waiter_tok), ("manager", manager_tok)):
            res = await client.get(
                "/api/v1/tables",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Origin": "https://localhost",
                },
            )
            assert res.status_code == 200, f"{role_label} failed: {res.text}"
            assert res.headers.get("cache-control") == "no-store"
            assert res.headers.get("access-control-allow-origin") == "https://localhost"

            items = res.json()["items"]
            assert len(items) == 12
            assert [it["table_number"] for it in items] == list(range(1, 13))
            bistro_table_ids = {it["id"] for it in items}

            seen_tokens: set[str] = set()
            for item in items:
                assert set(item.keys()) == EXPECTED_TABLE_KEYS
                assert "tenant_id" not in item
                assert "created_at" not in item
                assert item["table_number"] > 0
                assert item["capacity"] > 0
                assert item["status"] in {"empty", "occupied", "awaiting_order"}
                assert item["qr_version"] >= 1
                datetime.fromisoformat(item["updated_at"])

                qr_path = item["qr_path"]
                assert isinstance(qr_path, str) and qr_path.startswith("/qr/")
                qr_token = qr_path.removeprefix("/qr/")
                assert qr_token not in seen_tokens
                seen_tokens.add(qr_token)

                claims = decode_qr_token(qr_token, settings=settings)
                assert claims.typ == "table_qr"
                assert claims.tenant_id == bistro.id
                assert str(claims.table_id) == item["id"]
                assert claims.table_number == item["table_number"]
                assert claims.qr_version == item["qr_version"]
                assert claims.exp > claims.iat

            status_by_num = {it["table_number"]: it["status"] for it in items}
            assert status_by_num[1] == "empty"
            assert status_by_num[2] == "occupied"
            assert status_by_num[5] == "awaiting_order"

            # Verify parity against GET /api/v1/tables/{id}/qr-token for Table 5.
            table5 = next(it for it in items if it["table_number"] == 5)
            qr_ep = await client.get(
                f"/api/v1/tables/{table5['id']}/qr-token",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert qr_ep.status_code == 200
            qr_ep_body = qr_ep.json()
            assert qr_ep_body["table_id"] == table5["id"]
            assert qr_ep_body["table_number"] == table5["table_number"]
            assert qr_ep_body["qr_version"] == table5["qr_version"]
            assert qr_ep_body["qr_path"].startswith("/qr/")
            ep_claims = decode_qr_token(qr_ep_body["qr_token"], settings=settings)
            list_claims = decode_qr_token(
                table5["qr_path"].removeprefix("/qr/"), settings=settings
            )
            assert (
                ep_claims.tenant_id,
                ep_claims.table_id,
                ep_claims.table_number,
                ep_claims.qr_version,
            ) == (
                list_claims.tenant_id,
                list_claims.table_id,
                list_claims.table_number,
                list_claims.qr_version,
            )

        # Cross-tenant isolation: Aegean receives only Aegean's 12 tables and QR tokens.
        aegean_res = await client.get(
            "/api/v1/tables",
            headers={"Authorization": f"Bearer {aegean_waiter_tok}"},
        )
        assert aegean_res.status_code == 200
        aegean_items = aegean_res.json()["items"]
        assert len(aegean_items) == 12
        assert bistro_table_ids.isdisjoint({it["id"] for it in aegean_items})
        for item in aegean_items:
            claims = decode_qr_token(item["qr_path"].removeprefix("/qr/"), settings=settings)
            assert claims.tenant_id == aegean.id


@pytest.mark.asyncio
async def test_get_tables_rbac_cashier_gets_clean_state_without_qr_links_and_chef_denied(
    fake_redis: InMemoryRedis,
) -> None:
    store = _build_seeded_store()
    bistro = next(t for t in store.tenants if t.slug == "bistro-istanbul")

    menu_cfg_cls, create_menu_app = load_service_modules(
        "menu-stock-service", "MenuStockServiceSettings"
    )
    settings = menu_cfg_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    app = create_menu_app(
        settings,
        redis_client=fake_redis,
        db_session_factory=store.session_factory,
    )

    cashier_tok = create_access_token(
        user_id=uuid4(), tenant_id=bistro.id, role=UserRole.CASHIER, settings=settings
    )
    chef_tok = create_access_token(
        user_id=uuid4(), tenant_id=bistro.id, role=UserRole.CHEF, settings=settings
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/api/v1/tables")).status_code == 401
        assert (
            await client.get(
                "/api/v1/tables",
                headers={"Authorization": f"Bearer {chef_tok}"},
            )
        ).status_code == 403

        cashier_res = await client.get(
            "/api/v1/tables",
            headers={"Authorization": f"Bearer {cashier_tok}"},
        )
        assert cashier_res.status_code == 200
        assert cashier_res.headers.get("cache-control") == "no-store"
        items = cashier_res.json()["items"]
        assert len(items) == 12
        assert [it["table_number"] for it in items] == list(range(1, 13))
        for item in items:
            assert set(item.keys()) == EXPECTED_TABLE_KEYS
            assert item["status"] in {"empty", "occupied", "awaiting_order"}
            assert item["qr_path"] is None


@pytest.mark.asyncio
async def test_tables_qr_links_work_with_order_service_and_refresh_after_mutations_and_rotation(
    fake_redis: InMemoryRedis,
) -> None:
    store = _build_seeded_store()
    bistro = next(t for t in store.tenants if t.slug == "bistro-istanbul")

    menu_cfg_cls, create_menu_app = load_service_modules(
        "menu-stock-service", "MenuStockServiceSettings"
    )
    menu_settings = menu_cfg_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    menu_app = create_menu_app(
        menu_settings,
        redis_client=fake_redis,
        db_session_factory=store.session_factory,
    )

    order_cfg_cls, create_order_app = load_service_modules(
        "order-service", "OrderServiceSettings"
    )
    order_settings = order_cfg_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    order_app = create_order_app(
        order_settings,
        redis_client=fake_redis,
        db_session_factory=store.session_factory,
    )

    waiter_tok = create_access_token(
        user_id=uuid4(), tenant_id=bistro.id, role=UserRole.WAITER, settings=menu_settings
    )
    manager_tok = create_access_token(
        user_id=uuid4(), tenant_id=bistro.id, role=UserRole.MANAGER, settings=menu_settings
    )
    waiter_hdrs = {"Authorization": f"Bearer {waiter_tok}"}
    manager_hdrs = {"Authorization": f"Bearer {manager_tok}"}

    async with (
        AsyncClient(transport=ASGITransport(app=menu_app), base_url="http://menu") as menu_client,
        AsyncClient(
            transport=ASGITransport(app=order_app), base_url="http://order"
        ) as order_client,
    ):
        initial = (await menu_client.get("/api/v1/tables", headers=waiter_hdrs)).json()["items"]
        table5 = next(it for it in initial if it["table_number"] == 5)
        old_token = table5["qr_path"].removeprefix("/qr/")

        # 1. QR link from GET /api/v1/tables opens the customer menu in order-service.
        qr_menu_res = await order_client.get(f"/api/v1/qr/{old_token}/menu")
        assert qr_menu_res.status_code == 200
        qr_menu = qr_menu_res.json()
        assert qr_menu["tenant_name"] == "Bistro Istanbul"
        assert qr_menu["table_id"] == table5["id"]
        assert qr_menu["table_number"] == 5
        assert len(qr_menu["items"]) == 15
        assert all("stock_qty" not in it for it in qr_menu["items"])

        # 2. Manager creates Table 13 -> POST returns qr_path & GET /tables includes it sorted.
        created = await menu_client.post(
            "/api/v1/tables",
            headers=manager_hdrs,
            json={"table_number": 13, "name": "Terrace 13", "capacity": 6},
        )
        assert created.status_code == 201
        created_body = created.json()
        assert created_body["qr_path"].startswith("/qr/")
        created_claims = decode_qr_token(
            created_body["qr_path"].removeprefix("/qr/"), settings=menu_settings
        )
        assert created_claims.table_number == 13
        assert created_claims.qr_version == 1

        after_create = (
            await menu_client.get("/api/v1/tables", headers=waiter_hdrs)
        ).json()["items"]
        assert [it["table_number"] for it in after_create] == list(range(1, 14))

        # 3. Status transitions reflect immediately in PATCH response and GET /api/v1/tables.
        for next_status in ("occupied", "awaiting_order", "empty"):
            patched = await menu_client.patch(
                f"/api/v1/tables/{table5['id']}",
                headers=waiter_hdrs,
                json={"status": next_status},
            )
            assert patched.status_code == 200
            assert patched.json()["status"] == next_status
            assert patched.json()["qr_path"].startswith("/qr/")

            refetched = (
                await menu_client.get("/api/v1/tables", headers=waiter_hdrs)
            ).json()["items"]
            refetched_t5 = next(it for it in refetched if it["id"] == table5["id"])
            assert refetched_t5["status"] == next_status

        # 4. Rotating Table 5 QR invalidates old link and refreshes GET /api/v1/tables qr_path.
        rot_res = await menu_client.post(
            f"/api/v1/tables/{table5['id']}/qr-token/rotate",
            headers=manager_hdrs,
        )
        assert rot_res.status_code == 200
        assert rot_res.json()["qr_version"] == 2
        assert any(
            log["action"] == AuditAction.QR_TOKEN_ROTATED.value for log in store.audit_logs
        )

        refreshed = (await menu_client.get("/api/v1/tables", headers=waiter_hdrs)).json()["items"]
        refreshed_t5 = next(it for it in refreshed if it["id"] == table5["id"])
        assert refreshed_t5["qr_version"] == 2
        new_token = refreshed_t5["qr_path"].removeprefix("/qr/")
        assert new_token != old_token

        assert (await order_client.get(f"/api/v1/qr/{old_token}/menu")).status_code == 401
        new_qr_menu = await order_client.get(f"/api/v1/qr/{new_token}/menu")
        assert new_qr_menu.status_code == 200
        assert new_qr_menu.json()["table_id"] == table5["id"]


def test_frontend_table_plan_contracts_remain_aligned_with_tables_endpoint() -> None:
    api_types = (ROOT_DIR / "frontend" / "src" / "types" / "api.ts").read_text(encoding="utf-8")
    api_smoke = (ROOT_DIR / "frontend" / "src" / "lib" / "apiSmoke.ts").read_text(encoding="utf-8")
    api_endpoints = (ROOT_DIR / "frontend" / "src" / "lib" / "apiEndpoints.ts").read_text(
        encoding="utf-8"
    )
    table_plan = (ROOT_DIR / "frontend" / "src" / "lib" / "tablePlan.ts").read_text(
        encoding="utf-8"
    )
    api_contract = (ROOT_DIR / "docs" / "api-contract.md").read_text(encoding="utf-8")

    assert "export interface TableDto" in api_types
    assert "export interface TableListResponse" in api_types
    assert "export function validateTableDto" in api_smoke
    assert "tablesApi" in api_endpoints
    assert '"/tables"' in api_endpoints
    assert "getQrToken" in api_endpoints
    for status_name in ("empty", "occupied", "awaiting_order"):
        assert f'"{status_name}"' in table_plan
    assert '"qr_path": "/qr/' in api_contract
