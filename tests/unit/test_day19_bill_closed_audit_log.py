"""Day 19 offline unit tests verifying BILL_CLOSED audit logs capture required metadata.

Covers `@Nizco07` Day 19 deliverable (`docs/IMPLEMENTATION_PLAN.md`):
- Verify `BILL_CLOSED` audit log captures cashier `user_id`, `tenant_id`, timestamp, and total.
- Verify JSON and CSV exports from `GET /api/v1/audit-logs?action=BILL_CLOSED` return
  `Cache-Control: no-store`, strict tenant isolation, Manager-only RBAC, and date filtering.
- Verify structured JSON records emitted on the `audit` logger match persisted audit rows.
- Verify failed, unauthorized, cross-tenant, and duplicate close-bill attempts write zero
  extra `BILL_CLOSED` audit log entries.
- Verify contract alignment across `docs/api-contract.md`, backend routers, and frontend types.
"""

from __future__ import annotations

import csv
import io
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.sql.elements import BinaryExpression, ColumnElement
from sqlalchemy.sql.selectable import Join, Select
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis
from tests.integration.test_concurrent_stock_and_rls import load_service_modules

from shared.audit import AuditAction, JsonLogFormatter
from shared.models import (
    AuditLog,
    Bill,
    Order,
    OrderItem,
    OrderSource,
    OrderStatus,
    RestaurantTable,
    TableStatus,
    Tenant,
    UserRole,
)
from shared.security import create_access_token

ROOT_DIR = Path(__file__).resolve().parents[2]


@dataclass
class _SharedBillingAuditStore:
    """In-memory multi-tenant store shared by billing-reports-service and menu-stock-service."""

    tenants: list[Tenant] = field(default_factory=list)
    tables: list[RestaurantTable] = field(default_factory=list)
    orders: list[Order] = field(default_factory=list)
    order_items: list[OrderItem] = field(default_factory=list)
    bills: list[Bill] = field(default_factory=list)
    audit_logs: list[AuditLog] = field(default_factory=list)

    def session_factory(self) -> _InMemoryBillingAuditSession:
        return _InMemoryBillingAuditSession(self)


def _eval_clause(row_by_table: dict[str, Any], clause: ColumnElement[Any]) -> bool:
    if not isinstance(clause, BinaryExpression):
        return True
    left_table = getattr(clause.left, "table", None)
    tname = left_table.name if left_table is not None else next(iter(row_by_table))
    obj = row_by_table[tname]
    col_name = clause.left.name
    val = getattr(obj, col_name)
    op_name = getattr(clause.operator, "__name__", "")
    right = getattr(clause.right, "value", None)

    if op_name == "eq":
        return bool(val == right)
    if op_name == "ge":
        return bool(val >= right)
    if op_name == "le":
        return bool(val <= right)
    if op_name == "lt":
        return bool(val < right)
    if op_name == "is_":
        return bool(val is right)
    if op_name == "in_op":
        return val in set(right or ())
    return True


def _matches_all(row_by_table: dict[str, Any], criteria: tuple[ColumnElement[Any], ...]) -> bool:
    return all(_eval_clause(row_by_table, clause) for clause in criteria)


class _ScalarResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)

    def one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None


class _ExecuteResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _ScalarResult:
        return _ScalarResult(self._rows)

    def all(self) -> list[Any]:
        return list(self._rows)

    def scalar_one(self) -> Any:
        return self._rows[0]

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    def one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None


class _InMemoryBillingAuditSession:
    """AsyncSession double enforcing tenant RLS across billing and audit log queries."""

    def __init__(self, store: _SharedBillingAuditStore) -> None:
        self.store = store
        self.active_tenant_id: UUID | None = None
        self.committed = False

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[None]:
        yield

    async def __aenter__(self) -> _InMemoryBillingAuditSession:
        return self

    async def __aexit__(self, *args: Any) -> None:
        self.active_tenant_id = None

    def add(self, obj: Any) -> None:
        if isinstance(obj, Bill):
            self.store.bills.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.committed = True

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> _ExecuteResult:
        stmt_text = str(statement)
        if "set_config('app.tenant_id'" in stmt_text and params is not None:
            self.active_tenant_id = UUID(str(params["tenant_id"]))
            return _ExecuteResult([])

        if "INSERT INTO audit_logs" in stmt_text and params is not None:
            if self.active_tenant_id is None or UUID(str(params["tenant_id"])) != (
                self.active_tenant_id
            ):
                raise AssertionError("Audit log write violated tenant RLS binding.")
            self.store.audit_logs.append(
                AuditLog(
                    id=UUID(str(params["id"])),
                    tenant_id=UUID(str(params["tenant_id"])),
                    user_id=UUID(str(params["user_id"])) if params["user_id"] is not None else None,
                    action=str(params["action"]),
                    entity_type=str(params["entity_type"]),
                    entity_id=UUID(str(params["entity_id"])),
                    metadata_=json.loads(params["metadata"]),
                    created_at=params["created_at"],
                )
            )
            return _ExecuteResult([])

        assert isinstance(statement, Select), f"Unexpected statement: {statement!r}"
        froms = statement.get_final_froms()
        criteria = tuple(statement._where_criteria)
        first_from = froms[0]

        if isinstance(first_from, Join):
            left_name = first_from.left.name
            right_name = first_from.right.name
            if left_name == "order_items" and right_name == "orders":
                order_map = {
                    o.id: o for o in self.store.orders if o.tenant_id == self.active_tenant_id
                }
                matched_items: list[OrderItem] = []
                for oi in self.store.order_items:
                    if oi.tenant_id != self.active_tenant_id:
                        continue
                    order = order_map.get(oi.order_id)
                    if order is None:
                        continue
                    if _matches_all({"order_items": oi, "orders": order}, criteria):
                        matched_items.append(oi)
                matched_items.sort(key=lambda i: (i.created_at, str(i.id)))
                return _ExecuteResult(matched_items)

        table_name = first_from.name
        if table_name == "tenants":
            matched = [t for t in self.store.tenants if _matches_all({"tenants": t}, criteria)]
            return _ExecuteResult([(t.tax_rate, t.currency) for t in matched])

        if table_name == "tables":
            rows = [
                t
                for t in self.store.tables
                if t.tenant_id == self.active_tenant_id and _matches_all({"tables": t}, criteria)
            ]
            rows.sort(key=lambda t: (t.table_number, str(t.id)))
            return _ExecuteResult(rows)

        if table_name == "orders":
            rows = [
                o
                for o in self.store.orders
                if o.tenant_id == self.active_tenant_id and _matches_all({"orders": o}, criteria)
            ]
            rows.sort(key=lambda o: (o.created_at, str(o.id)))
            return _ExecuteResult(rows)

        if table_name == "order_items":
            rows = [
                i
                for i in self.store.order_items
                if i.tenant_id == self.active_tenant_id
                and _matches_all({"order_items": i}, criteria)
            ]
            rows.sort(key=lambda i: (i.created_at, str(i.id)))
            return _ExecuteResult(rows)

        if table_name == "bills":
            rows = [
                b
                for b in self.store.bills
                if b.tenant_id == self.active_tenant_id and _matches_all({"bills": b}, criteria)
            ]
            if "count(" in stmt_text.lower():
                return _ExecuteResult([len(rows)])
            rows.sort(key=lambda b: (b.closed_at, str(b.id)))
            return _ExecuteResult(rows)

        if table_name == "audit_logs":
            rows = [
                a
                for a in self.store.audit_logs
                if a.tenant_id == self.active_tenant_id
                and _matches_all({"audit_logs": a}, criteria)
            ]
            if "count(" in stmt_text.lower():
                return _ExecuteResult([len(rows)])
            rows.sort(key=lambda a: (a.created_at, str(a.id)), reverse=True)
            offset = int(getattr(statement, "_offset", None) or 0)
            limit = getattr(statement, "_limit", None)
            sliced = rows[offset:] if limit is None else rows[offset : offset + int(limit)]
            return _ExecuteResult(sliced)

        raise AssertionError(f"Unsupported table query: {table_name}")


class _JsonLogCaptureHandler(logging.Handler):
    """Captures formatted JSON log lines emitted on the `audit` logger."""

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.setFormatter(JsonLogFormatter(service_name="audit"))
        self.records: list[dict[str, Any]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(json.loads(self.format(record)))


def _seed_order_with_item(
    store: _SharedBillingAuditStore,
    *,
    tenant_id: UUID,
    table_id: UUID,
    source: OrderSource,
    status: OrderStatus,
    item_name: str,
    unit_price: str,
    quantity: int,
    created_at: datetime,
) -> Order:
    price = Decimal(unit_price)
    order = Order(
        id=uuid4(),
        tenant_id=tenant_id,
        table_id=table_id,
        source=source.value,
        status=status.value,
        created_by_user_id=None if source == OrderSource.QR else uuid4(),
        bill_id=None,
        created_at=created_at,
        updated_at=created_at,
    )
    store.orders.append(order)
    store.order_items.append(
        OrderItem(
            id=uuid4(),
            tenant_id=tenant_id,
            order_id=order.id,
            menu_item_id=uuid4(),
            item_name=item_name,
            unit_price=price,
            quantity=quantity,
            line_total=price * quantity,
            notes=None,
            created_at=created_at,
        )
    )
    return order


def _build_apps(
    store: _SharedBillingAuditStore,
    redis: InMemoryRedis,
) -> tuple[Any, Any, Any]:
    billing_cfg_cls, create_billing_app = load_service_modules(
        "billing-reports-service", "BillingReportsServiceSettings"
    )
    billing_settings = billing_cfg_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    billing_app = create_billing_app(
        billing_settings,
        redis_client=redis,
        db_session_factory=store.session_factory,
    )

    menu_cfg_cls, create_menu_app = load_service_modules(
        "menu-stock-service", "MenuStockServiceSettings"
    )
    menu_settings = menu_cfg_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    menu_app = create_menu_app(
        menu_settings,
        redis_client=redis,
        db_session_factory=store.session_factory,
    )
    return billing_app, menu_app, menu_settings


def _build_two_tenant_fixture() -> tuple[
    _SharedBillingAuditStore,
    Tenant,
    Tenant,
    RestaurantTable,
    RestaurantTable,
    RestaurantTable,
]:
    now = datetime.now(UTC)
    bistro = Tenant(
        id=uuid4(),
        slug="bistro-istanbul",
        name="Bistro Istanbul",
        currency="TRY",
        tax_rate=Decimal("0.1000"),
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    aegean = Tenant(
        id=uuid4(),
        slug="aegean-kitchen",
        name="Aegean Kitchen",
        currency="TRY",
        tax_rate=Decimal("0.1000"),
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    bistro_t5 = RestaurantTable(
        id=uuid4(),
        tenant_id=bistro.id,
        table_number=5,
        name="Table 5",
        capacity=4,
        status=TableStatus.OCCUPIED.value,
        qr_version=1,
        created_at=now,
        updated_at=now,
    )
    bistro_t6 = RestaurantTable(
        id=uuid4(),
        tenant_id=bistro.id,
        table_number=6,
        name="Table 6",
        capacity=4,
        status=TableStatus.OCCUPIED.value,
        qr_version=1,
        created_at=now,
        updated_at=now,
    )
    aegean_t1 = RestaurantTable(
        id=uuid4(),
        tenant_id=aegean.id,
        table_number=1,
        name="Aegean Table 1",
        capacity=2,
        status=TableStatus.OCCUPIED.value,
        qr_version=1,
        created_at=now,
        updated_at=now,
    )
    store = _SharedBillingAuditStore(
        tenants=[bistro, aegean],
        tables=[bistro_t5, bistro_t6, aegean_t1],
    )
    return store, bistro, aegean, bistro_t5, bistro_t6, aegean_t1


@pytest.mark.asyncio
async def test_bill_closed_audit_log_captures_cashier_tenant_timestamp_total_and_stdout_json(
    fake_redis: InMemoryRedis,
) -> None:
    store, bistro, aegean, bistro_t5, bistro_t6, aegean_t1 = _build_two_tenant_fixture()
    t0 = datetime.now(UTC) - timedelta(minutes=15)

    # Merged multi-order bill on Bistro Table 5 (Waiter ready + QR delivered)
    order_t5_w = _seed_order_with_item(
        store,
        tenant_id=bistro.id,
        table_id=bistro_t5.id,
        source=OrderSource.WAITER,
        status=OrderStatus.READY,
        item_name="Adana Kebap",
        unit_price="260.00",
        quantity=2,
        created_at=t0,
    )
    order_t5_q = _seed_order_with_item(
        store,
        tenant_id=bistro.id,
        table_id=bistro_t5.id,
        source=OrderSource.QR,
        status=OrderStatus.DELIVERED,
        item_name="Ayran",
        unit_price="40.00",
        quantity=3,
        created_at=t0 + timedelta(minutes=2),
    )
    # Second Bistro bill on Table 6
    order_t6 = _seed_order_with_item(
        store,
        tenant_id=bistro.id,
        table_id=bistro_t6.id,
        source=OrderSource.WAITER,
        status=OrderStatus.READY,
        item_name="Kunefe",
        unit_price="165.00",
        quantity=1,
        created_at=t0 + timedelta(minutes=4),
    )
    # Separate Aegean bill on Table 1
    order_aegean = _seed_order_with_item(
        store,
        tenant_id=aegean.id,
        table_id=aegean_t1.id,
        source=OrderSource.QR,
        status=OrderStatus.READY,
        item_name="Kalamar Tava",
        unit_price="220.00",
        quantity=1,
        created_at=t0 + timedelta(minutes=5),
    )

    billing_app, menu_app, settings = _build_apps(store, fake_redis)

    bistro_cashier_1 = uuid4()
    bistro_cashier_2 = uuid4()
    bistro_mgr = uuid4()
    aegean_cashier = uuid4()
    aegean_mgr = uuid4()

    def _hdrs(user_id: UUID, tenant_id: UUID, role: UserRole) -> dict[str, str]:
        tok = create_access_token(
            user_id=user_id, tenant_id=tenant_id, role=role, settings=settings
        )
        return {"Authorization": f"Bearer {tok}", "Origin": "https://localhost"}

    audit_logger = logging.getLogger("audit")
    capture = _JsonLogCaptureHandler()
    audit_logger.addHandler(capture)
    try:
        async with (
            AsyncClient(
                transport=ASGITransport(app=billing_app), base_url="http://billing"
            ) as bill_c,
            AsyncClient(
                transport=ASGITransport(app=menu_app), base_url="http://menu"
            ) as menu_c,
        ):
            cases = (
                (
                    bistro,
                    bistro_t5,
                    bistro_cashier_1,
                    bistro_mgr,
                    "card",
                    {str(order_t5_w.id), str(order_t5_q.id)},
                ),
                (
                    bistro,
                    bistro_t6,
                    bistro_cashier_2,
                    bistro_mgr,
                    "cash",
                    {str(order_t6.id)},
                ),
                (
                    aegean,
                    aegean_t1,
                    aegean_cashier,
                    aegean_mgr,
                    "card",
                    {str(order_aegean.id)},
                ),
            )
            closed_records: list[
                tuple[Tenant, RestaurantTable, UUID, UUID, str, set[str], dict[str, Any], Any, Any]
            ] = []

            for tenant, table, cashier_id, mgr_id, pay_method, expected_oids in cases:
                before = datetime.now(UTC)
                close_res = await bill_c.post(
                    "/api/v1/bills/close",
                    headers=_hdrs(cashier_id, tenant.id, UserRole.CASHIER),
                    json={"table_id": str(table.id), "payment_method": pay_method},
                )
                after = datetime.now(UTC)
                assert close_res.status_code == 201, close_res.text
                receipt = close_res.json()
                assert set(receipt["closed_order_ids"]) == expected_oids
                closed_records.append(
                    (
                        tenant,
                        table,
                        cashier_id,
                        mgr_id,
                        pay_method,
                        expected_oids,
                        receipt,
                        before,
                        after,
                    )
                )

            # Verify JSON & CSV audit logs + captured structured stdout JSON for every bill
            for (
                tenant,
                table,
                cashier_id,
                mgr_id,
                pay_method,
                _expected_oids,
                receipt,
                before,
                after,
            ) in closed_records:
                mgr_hdrs = _hdrs(mgr_id, tenant.id, UserRole.MANAGER)
                json_res = await menu_c.get(
                    "/api/v1/audit-logs?action=BILL_CLOSED&format=json",
                    headers=mgr_hdrs,
                )
                assert json_res.status_code == 200
                assert json_res.headers.get("cache-control") == "no-store"
                assert json_res.headers.get("access-control-allow-origin") == "https://localhost"

                entry = next(
                    item
                    for item in json_res.json()["items"]
                    if item["entity_id"] == receipt["bill_id"]
                )
                assert entry["action"] == AuditAction.BILL_CLOSED.value
                assert entry["entity_type"] == "bill"
                assert entry["user_id"] == str(cashier_id)
                assert entry["tenant_id"] == str(tenant.id)

                audit_dt = datetime.fromisoformat(entry["created_at"])
                closed_dt = datetime.fromisoformat(receipt["closed_at"])
                assert audit_dt.tzinfo is not None
                assert before - timedelta(seconds=2) <= audit_dt <= after + timedelta(seconds=2)
                assert abs((audit_dt - closed_dt).total_seconds()) <= 5.0

                meta = entry["metadata"]
                assert meta["grand_total"] == receipt["grand_total"]
                assert meta["subtotal"] == receipt["subtotal"]
                assert meta["tax_amount"] == receipt["tax_amount"]
                assert Decimal(meta["grand_total"]) == (
                    Decimal(meta["subtotal"]) + Decimal(meta["tax_amount"])
                )
                assert meta["currency"] == receipt["currency"]
                assert meta["payment_method"] == pay_method
                assert meta["table_id"] == str(table.id)
                assert meta["table_number"] == table.table_number
                assert meta["closed_order_ids"] == receipt["closed_order_ids"]

                # CSV export verification
                csv_res = await menu_c.get(
                    "/api/v1/audit-logs?action=BILL_CLOSED&format=csv",
                    headers=mgr_hdrs,
                )
                assert csv_res.status_code == 200
                assert csv_res.headers.get("cache-control") == "no-store"
                assert csv_res.headers.get("content-type", "").startswith("text/csv")
                assert (
                    csv_res.headers.get("content-disposition")
                    == 'attachment; filename="audit-logs.csv"'
                )
                parsed_rows = list(csv.DictReader(io.StringIO(csv_res.text)))
                csv_row = next(r for r in parsed_rows if r["entity_id"] == receipt["bill_id"])
                assert csv_row["action"] == "BILL_CLOSED"
                assert csv_row["tenant_id"] == str(tenant.id)
                assert csv_row["user_id"] == str(cashier_id)
                assert csv_row["created_at"].endswith("Z")
                assert json.loads(csv_row["metadata"])["grand_total"] == receipt["grand_total"]

                # Structured stdout JSON log verification
                log_rec = next(
                    rec
                    for rec in capture.records
                    if rec.get("action") == "BILL_CLOSED"
                    and rec.get("entity_id") == receipt["bill_id"]
                )
                assert log_rec["tenant_id"] == str(tenant.id)
                assert log_rec["user_id"] == str(cashier_id)
                assert log_rec["timestamp"].endswith("Z")
                assert log_rec["metadata"]["grand_total"] == receipt["grand_total"]
    finally:
        audit_logger.removeHandler(capture)


@pytest.mark.asyncio
async def test_failed_and_unauthorized_close_bill_attempts_write_zero_bill_closed_audit_logs(
    fake_redis: InMemoryRedis,
) -> None:
    store, bistro, aegean, bistro_t5, bistro_t6, _ = _build_two_tenant_fixture()
    now = datetime.now(UTC)

    # Table 5 has a pending order (Scenario 2 Alt Flow A); Table 6 is empty.
    _seed_order_with_item(
        store,
        tenant_id=bistro.id,
        table_id=bistro_t5.id,
        source=OrderSource.WAITER,
        status=OrderStatus.PENDING,
        item_name="Urfa Kebap",
        unit_price="260.00",
        quantity=1,
        created_at=now,
    )
    billing_app, _, settings = _build_apps(store, fake_redis)

    def _hdrs(tenant_id: UUID, role: UserRole) -> dict[str, str]:
        tok = create_access_token(
            user_id=uuid4(), tenant_id=tenant_id, role=role, settings=settings
        )
        return {"Authorization": f"Bearer {tok}"}

    async with AsyncClient(
        transport=ASGITransport(app=billing_app), base_url="http://billing"
    ) as client:
        # Alt Flow A: unready order -> 409, zero audit logs
        res_unready = await client.post(
            "/api/v1/bills/close",
            headers=_hdrs(bistro.id, UserRole.CASHIER),
            json={"table_id": str(bistro_t5.id), "payment_method": "card"},
        )
        assert res_unready.status_code == 409

        # Empty table -> 409, zero audit logs
        res_empty = await client.post(
            "/api/v1/bills/close",
            headers=_hdrs(bistro.id, UserRole.CASHIER),
            json={"table_id": str(bistro_t6.id), "payment_method": "cash"},
        )
        assert res_empty.status_code == 409

        # Alt Flow B: non-cashier roles -> 403, zero audit logs
        for role in (UserRole.WAITER, UserRole.CHEF, UserRole.MANAGER):
            res_forbidden = await client.post(
                "/api/v1/bills/close",
                headers=_hdrs(bistro.id, role),
                json={"table_id": str(bistro_t5.id), "payment_method": "card"},
            )
            assert res_forbidden.status_code == 403

        # Cross-tenant close -> 404, zero audit logs
        res_cross = await client.post(
            "/api/v1/bills/close",
            headers=_hdrs(aegean.id, UserRole.CASHIER),
            json={"table_id": str(bistro_t5.id), "payment_method": "card"},
        )
        assert res_cross.status_code == 404
        assert [a for a in store.audit_logs if a.action == "BILL_CLOSED"] == []

        # Mark order ready, close once -> 201 (1 audit log); duplicate close -> 409 (still 1)
        store.orders[0].status = OrderStatus.READY.value
        cashier_hdrs = _hdrs(bistro.id, UserRole.CASHIER)
        first_close = await client.post(
            "/api/v1/bills/close",
            headers=cashier_hdrs,
            json={"table_id": str(bistro_t5.id), "payment_method": "card"},
        )
        assert first_close.status_code == 201
        dup_close = await client.post(
            "/api/v1/bills/close",
            headers=cashier_hdrs,
            json={"table_id": str(bistro_t5.id), "payment_method": "card"},
        )
        assert dup_close.status_code == 409
        assert len([a for a in store.audit_logs if a.action == "BILL_CLOSED"]) == 1


@pytest.mark.asyncio
async def test_bill_closed_audit_log_rbac_date_range_filtering_and_tenant_isolation(
    fake_redis: InMemoryRedis,
) -> None:
    store, bistro, aegean, bistro_t5, _, aegean_t1 = _build_two_tenant_fixture()
    _, menu_app, settings = _build_apps(store, fake_redis)

    cashier_a = uuid4()
    cashier_b = uuid4()
    bill_a_old = uuid4()
    bill_a_new = uuid4()
    bill_b = uuid4()

    store.audit_logs.extend(
        [
            AuditLog(
                id=uuid4(),
                tenant_id=bistro.id,
                user_id=cashier_a,
                action="BILL_CLOSED",
                entity_type="bill",
                entity_id=bill_a_old,
                metadata_={"grand_total": "110.00", "payment_method": "cash"},
                created_at=datetime(2026, 12, 10, 12, 0, tzinfo=UTC),
            ),
            AuditLog(
                id=uuid4(),
                tenant_id=bistro.id,
                user_id=cashier_a,
                action="BILL_CLOSED",
                entity_type="bill",
                entity_id=bill_a_new,
                metadata_={
                    "grand_total": "220.00",
                    "table_id": str(bistro_t5.id),
                    "payment_method": "card",
                },
                created_at=datetime(2026, 12, 21, 18, 30, tzinfo=UTC),
            ),
            AuditLog(
                id=uuid4(),
                tenant_id=aegean.id,
                user_id=cashier_b,
                action="BILL_CLOSED",
                entity_type="bill",
                entity_id=bill_b,
                metadata_={
                    "grand_total": "330.00",
                    "table_id": str(aegean_t1.id),
                    "payment_method": "card",
                },
                created_at=datetime(2026, 12, 21, 19, 0, tzinfo=UTC),
            ),
        ]
    )

    def _hdrs(tenant_id: UUID, role: UserRole) -> dict[str, str]:
        tok = create_access_token(
            user_id=uuid4(), tenant_id=tenant_id, role=role, settings=settings
        )
        return {"Authorization": f"Bearer {tok}"}

    async with AsyncClient(transport=ASGITransport(app=menu_app), base_url="http://menu") as client:
        assert (await client.get("/api/v1/audit-logs?action=BILL_CLOSED")).status_code == 401
        for non_mgr in (UserRole.WAITER, UserRole.CHEF, UserRole.CASHIER):
            for fmt in ("json", "csv"):
                denied = await client.get(
                    f"/api/v1/audit-logs?action=BILL_CLOSED&format={fmt}",
                    headers=_hdrs(bistro.id, non_mgr),
                )
                assert denied.status_code == 403

        # Case-insensitive action & date filtering on Bistro
        mgr_a = _hdrs(bistro.id, UserRole.MANAGER)
        all_a = (
            await client.get("/api/v1/audit-logs?action=bill_closed", headers=mgr_a)
        ).json()["items"]
        assert {it["entity_id"] for it in all_a} == {str(bill_a_old), str(bill_a_new)}
        assert str(bill_b) not in {it["entity_id"] for it in all_a}

        day_a = (
            await client.get(
                "/api/v1/audit-logs?action=bill_closed&from=2026-12-21&to=2026-12-21",
                headers=mgr_a,
            )
        ).json()["items"]
        assert [it["entity_id"] for it in day_a] == [str(bill_a_new)]

        # Inverted date range -> 422
        bad_range = await client.get(
            "/api/v1/audit-logs?action=BILL_CLOSED&from=2026-12-22&to=2026-12-21",
            headers=mgr_a,
        )
        assert bad_range.status_code == 422

        # Aegean Manager sees only Aegean BILL_CLOSED row in JSON and CSV
        mgr_b = _hdrs(aegean.id, UserRole.MANAGER)
        all_b = (
            await client.get("/api/v1/audit-logs?action=BILL_CLOSED&format=json", headers=mgr_b)
        ).json()["items"]
        assert [it["entity_id"] for it in all_b] == [str(bill_b)]

        csv_b = await client.get(
            "/api/v1/audit-logs?action=BILL_CLOSED&format=csv",
            headers=mgr_b,
        )
        assert csv_b.status_code == 200
        csv_ids = {r["entity_id"] for r in csv.DictReader(io.StringIO(csv_b.text))}
        assert csv_ids == {str(bill_b)}


def test_bill_closed_audit_contract_alignment_across_docs_backend_and_frontend() -> None:
    api_contract = (ROOT_DIR / "docs" / "api-contract.md").read_text(encoding="utf-8")
    shared_audit = (ROOT_DIR / "services" / "shared" / "audit.py").read_text(encoding="utf-8")
    billing_router = (
        ROOT_DIR / "services" / "billing-reports-service" / "app" / "router.py"
    ).read_text(encoding="utf-8")
    audit_router = (
        ROOT_DIR / "services" / "menu-stock-service" / "app" / "audit_router.py"
    ).read_text(encoding="utf-8")
    ts_types = (ROOT_DIR / "frontend" / "src" / "types" / "api.ts").read_text(encoding="utf-8")

    assert "BILL_CLOSED" in api_contract
    assert "cashier_user_id" in api_contract
    assert "grand_total" in api_contract
    assert 'BILL_CLOSED = "BILL_CLOSED"' in shared_audit
    assert "write_audit_log(" in billing_router
    assert "AuditAction.BILL_CLOSED" in billing_router
    assert '"grand_total": format_money(calculation.totals.grand_total)' in billing_router
    assert "Cache-Control" in audit_router
    assert '"no-store"' in audit_router
    assert '"BILL_CLOSED"' in ts_types
    assert "export interface AuditLogEntry" in ts_types
    assert "export interface ClosedBillResponse" in ts_types
