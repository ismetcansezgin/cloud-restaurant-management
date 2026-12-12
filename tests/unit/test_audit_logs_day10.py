"""Unit tests for Day 10 manager-only GET /api/v1/audit-logs endpoint and CSV export."""

from __future__ import annotations

import csv
import importlib
import io
import json
import operator
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis

from shared.audit import AuditAction, write_audit_log
from shared.models import AuditLog, UserRole
from shared.redis_client import revoked_jti_key
from shared.security import create_access_token, decode_jwt_token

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

    def scalar_one(self) -> Any:
        return self._rows[0]

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    def scalars(self) -> _FakeScalarSequence:
        return _FakeScalarSequence(self._rows)


class _InMemoryAuditSession:
    """AsyncSession double enforcing RLS and evaluating audit_logs filter/count/page queries."""

    def __init__(self, rows: list[AuditLog] | None = None) -> None:
        self.rows: list[AuditLog] = rows if rows is not None else []
        self.bound_tenant_id: str | None = None

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        sql = str(statement)
        if "set_config('app.tenant_id'" in sql and params is not None:
            self.bound_tenant_id = str(params["tenant_id"])
            return _FakeExecuteResult([])

        if "INSERT INTO audit_logs" in sql and params is not None:
            if self.bound_tenant_id is None or str(params["tenant_id"]) != self.bound_tenant_id:
                raise AssertionError("Audit log write violated tenant RLS binding.")
            self.rows.append(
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
            return _FakeExecuteResult([])

        filtered = self._filter_rows(statement)
        column_descriptions = getattr(statement, "column_descriptions", None)
        first_desc = column_descriptions[0] if column_descriptions else {}
        expr = first_desc.get("expr")
        entity = first_desc.get("entity")

        if getattr(expr, "name", None) == "count":
            return _FakeExecuteResult([len(filtered)])

        if entity is AuditLog:
            filtered.sort(key=lambda row: (row.created_at, str(row.id)), reverse=True)
            offset = int(getattr(statement, "_offset", None) or 0)
            limit = getattr(statement, "_limit", None)
            sliced = filtered[offset:] if limit is None else filtered[offset : offset + int(limit)]
            return _FakeExecuteResult(sliced)

        raise AssertionError(f"Unexpected statement in test double: {sql}")

    def _filter_rows(self, statement: Any) -> list[AuditLog]:
        if self.bound_tenant_id is None:
            return []

        matched = [row for row in self.rows if str(row.tenant_id) == self.bound_tenant_id]
        for criterion in getattr(statement, "_where_criteria", ()):
            col_name = getattr(getattr(criterion, "left", None), "name", None)
            right = getattr(criterion, "right", None)
            op = getattr(criterion, "operator", None)
            if col_name is None or not hasattr(right, "value"):
                continue
            target = right.value
            if col_name == "tenant_id" and op is operator.eq:
                matched = [row for row in matched if row.tenant_id == target]
            elif col_name == "action" and op is operator.eq:
                matched = [row for row in matched if row.action == target]
            elif col_name == "created_at":
                if op is operator.ge:
                    matched = [row for row in matched if row.created_at >= target]
                elif op is operator.le:
                    matched = [row for row in matched if row.created_at <= target]
                elif op is operator.lt:
                    matched = [row for row in matched if row.created_at < target]
        return matched

    async def __aenter__(self) -> _InMemoryAuditSession:
        self.bound_tenant_id = None
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        del exc_type, exc, tb
        self.bound_tenant_id = None

    def begin(self) -> _InMemoryAuditSession:
        return self


class _FakeSessionFactory:
    def __init__(self, rows: list[AuditLog] | None = None) -> None:
        self.rows: list[AuditLog] = rows if rows is not None else []

    def __call__(self) -> _InMemoryAuditSession:
        return _InMemoryAuditSession(self.rows)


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


def _build_app(
    fake_redis: InMemoryRedis,
    rows: list[AuditLog] | None = None,
) -> tuple[Any, Any, _FakeSessionFactory]:
    config_mod, main_mod = _load_menu_modules()
    settings = config_mod.MenuStockServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    factory = _FakeSessionFactory(rows)
    app = main_mod.create_app(
        settings,
        redis_client=fake_redis,
        db_session_factory=factory,
    )
    return app, settings, factory


def _headers(
    *,
    settings: Any,
    tenant_id: UUID,
    role: UserRole,
    user_id: UUID | None = None,
    expires_delta: timedelta | None = None,
) -> dict[str, str]:
    token = create_access_token(
        user_id=user_id or uuid4(),
        tenant_id=tenant_id,
        role=role,
        settings=settings,
        expires_delta=expires_delta,
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_audit_logs_enforces_manager_rbac_and_jwt_validation(
    fake_redis: InMemoryRedis,
) -> None:
    tenant_id = uuid4()
    app, settings, _ = _build_app(fake_redis)

    revoked_token = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant_id,
        role=UserRole.MANAGER,
        settings=settings,
    )
    revoked_claims = decode_jwt_token(revoked_token, expected_type="access", settings=settings)
    await fake_redis.set(revoked_jti_key(revoked_claims.jti), "1", ex=600)

    expired_headers = _headers(
        settings=settings,
        tenant_id=tenant_id,
        role=UserRole.MANAGER,
        expires_delta=timedelta(seconds=-10),
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/api/v1/audit-logs")).status_code == 401
        assert (
            await client.get(
                "/api/v1/audit-logs",
                headers={"Authorization": "Bearer not-a-jwt"},
            )
        ).status_code == 401
        assert (await client.get("/api/v1/audit-logs", headers=expired_headers)).status_code == 401
        assert (
            await client.get(
                "/api/v1/audit-logs",
                headers={"Authorization": f"Bearer {revoked_token}"},
            )
        ).status_code == 401

        for non_manager in (UserRole.WAITER, UserRole.CHEF, UserRole.CASHIER):
            resp = await client.get(
                "/api/v1/audit-logs",
                headers=_headers(settings=settings, tenant_id=tenant_id, role=non_manager),
            )
            assert resp.status_code == 403

        ok_resp = await client.get(
            "/api/v1/audit-logs",
            headers=_headers(settings=settings, tenant_id=tenant_id, role=UserRole.MANAGER),
        )
        assert ok_resp.status_code == 200
        assert ok_resp.json() == {"total": 0, "items": []}


@pytest.mark.asyncio
async def test_audit_logs_verifies_order_lifecycle_entries_and_filters(
    fake_redis: InMemoryRedis,
) -> None:
    tenant_a = uuid4()
    tenant_b = uuid4()
    waiter_id = uuid4()
    chef_id = uuid4()
    manager_a_id = uuid4()
    manager_b_id = uuid4()
    order_waiter_id = uuid4()
    order_qr_id = uuid4()
    table_id = uuid4()

    app, settings, factory = _build_app(fake_redis)

    # Write canonical entries through shared.audit.write_audit_log under RLS binding.
    async with factory() as session_a:
        await session_a.execute(
            "SELECT set_config('app.tenant_id', :tenant_id, true)",
            {"tenant_id": str(tenant_a)},
        )
        created_id = await write_audit_log(
            session_a,
            tenant_id=tenant_a,
            action=AuditAction.ORDER_CREATED,
            entity_type="order",
            entity_id=order_waiter_id,
            user_id=waiter_id,
            metadata={
                "table_id": str(table_id),
                "table_number": 5,
                "source": "waiter",
                "item_count": 2,
                "subtotal": "360.00",
            },
        )
        qr_created_id = await write_audit_log(
            session_a,
            tenant_id=tenant_a,
            action=AuditAction.ORDER_CREATED,
            entity_type="order",
            entity_id=order_qr_id,
            user_id=None,
            metadata={"table_number": 5, "source": "qr"},
        )
        ready_id = await write_audit_log(
            session_a,
            tenant_id=tenant_a,
            action=AuditAction.ORDER_READY,
            entity_type="order",
            entity_id=order_waiter_id,
            user_id=chef_id,
            metadata={"table_number": 5, "table_status": "occupied"},
        )
        cancelled_id = await write_audit_log(
            session_a,
            tenant_id=tenant_a,
            action=AuditAction.ORDER_CANCELLED,
            entity_type="order",
            entity_id=order_qr_id,
            user_id=waiter_id,
            metadata={"table_number": 5, "reason": "Customer changed mind"},
        )

    async with factory() as session_b:
        await session_b.execute(
            "SELECT set_config('app.tenant_id', :tenant_id, true)",
            {"tenant_id": str(tenant_b)},
        )
        other_tenant_audit_id = await write_audit_log(
            session_b,
            tenant_id=tenant_b,
            action=AuditAction.ORDER_CREATED,
            entity_type="order",
            entity_id=uuid4(),
            user_id=manager_b_id,
            metadata={"table_number": 1, "source": "waiter"},
        )

    # Set deterministic timestamps to verify newest-first ordering and pagination.
    t0 = datetime(2026, 12, 12, 10, 0, 0, tzinfo=UTC)
    by_id = {row.id: row for row in factory.rows}
    by_id[created_id].created_at = t0
    by_id[qr_created_id].created_at = t0 + timedelta(minutes=1)
    by_id[ready_id].created_at = t0 + timedelta(minutes=2)
    by_id[cancelled_id].created_at = t0 + timedelta(minutes=3)
    by_id[other_tenant_audit_id].created_at = t0 + timedelta(minutes=4)

    mgr_a_headers = _headers(
        settings=settings,
        tenant_id=tenant_a,
        role=UserRole.MANAGER,
        user_id=manager_a_id,
    )
    mgr_b_headers = _headers(
        settings=settings,
        tenant_id=tenant_b,
        role=UserRole.MANAGER,
        user_id=manager_b_id,
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Full list for Tenant A (newest first, never leaks Tenant B).
        all_resp = await client.get("/api/v1/audit-logs", headers=mgr_a_headers)
        assert all_resp.status_code == 200
        payload = all_resp.json()
        assert payload["total"] == 4
        assert [item["action"] for item in payload["items"]] == [
            "ORDER_CANCELLED",
            "ORDER_READY",
            "ORDER_CREATED",
            "ORDER_CREATED",
        ]
        assert all(item["tenant_id"] == str(tenant_a) for item in payload["items"])

        # Contract keys & nullable user_id on QR ORDER_CREATED.
        qr_entry = next(item for item in payload["items"] if item["id"] == str(qr_created_id))
        assert set(qr_entry.keys()) == {
            "id",
            "tenant_id",
            "user_id",
            "action",
            "entity_type",
            "entity_id",
            "metadata",
            "created_at",
        }
        assert qr_entry["user_id"] is None
        assert qr_entry["entity_type"] == "order"
        assert qr_entry["entity_id"] == str(order_qr_id)
        assert qr_entry["metadata"] == {"table_number": 5, "source": "qr"}

        # Action filters for ORDER_CREATED, ORDER_READY, ORDER_CANCELLED (case/space normalized).
        created_resp = await client.get(
            "/api/v1/audit-logs",
            params={"action": "ORDER_CREATED"},
            headers=mgr_a_headers,
        )
        assert created_resp.status_code == 200
        assert created_resp.json()["total"] == 2
        assert {item["entity_id"] for item in created_resp.json()["items"]} == {
            str(order_waiter_id),
            str(order_qr_id),
        }

        ready_resp = await client.get(
            "/api/v1/audit-logs",
            params={"action": "ORDER_READY"},
            headers=mgr_a_headers,
        )
        assert ready_resp.status_code == 200
        assert ready_resp.json()["total"] == 1
        assert ready_resp.json()["items"][0]["user_id"] == str(chef_id)
        assert ready_resp.json()["items"][0]["metadata"] == {
            "table_number": 5,
            "table_status": "occupied",
        }

        cancelled_resp = await client.get(
            "/api/v1/audit-logs",
            params={"action": " order_cancelled "},
            headers=mgr_a_headers,
        )
        assert cancelled_resp.status_code == 200
        assert cancelled_resp.json()["total"] == 1
        assert cancelled_resp.json()["items"][0]["metadata"] == {
            "table_number": 5,
            "reason": "Customer changed mind",
        }

        # Pagination keeps full filtered `total` while slicing `items`.
        page_resp = await client.get(
            "/api/v1/audit-logs",
            params={"limit": 2, "offset": 1},
            headers=mgr_a_headers,
        )
        assert page_resp.status_code == 200
        assert page_resp.json()["total"] == 4
        assert [item["id"] for item in page_resp.json()["items"]] == [
            str(ready_id),
            str(qr_created_id),
        ]

        # Tenant B manager sees only Tenant B's 1 row.
        b_resp = await client.get("/api/v1/audit-logs", headers=mgr_b_headers)
        assert b_resp.status_code == 200
        assert b_resp.json()["total"] == 1
        assert b_resp.json()["items"][0]["id"] == str(other_tenant_audit_id)


@pytest.mark.asyncio
async def test_audit_logs_date_range_filtering_validation_and_csv_export(
    fake_redis: InMemoryRedis,
) -> None:
    tenant_a = uuid4()
    tenant_b = uuid4()
    mgr_id = uuid4()
    row_before_id = uuid4()
    row_day1_start_id = uuid4()
    row_day2_end_id = uuid4()
    row_after_id = uuid4()

    rows = [
        AuditLog(
            id=row_before_id,
            tenant_id=tenant_a,
            user_id=mgr_id,
            action=AuditAction.ORDER_CREATED.value,
            entity_type="order",
            entity_id=uuid4(),
            metadata_={"seq": 1},
            created_at=datetime(2026, 12, 9, 23, 59, 59, tzinfo=UTC),
        ),
        AuditLog(
            id=row_day1_start_id,
            tenant_id=tenant_a,
            user_id=mgr_id,
            action=AuditAction.ORDER_READY.value,
            entity_type="order",
            entity_id=uuid4(),
            metadata_={"seq": 2},
            created_at=datetime(2026, 12, 10, 0, 0, 0, tzinfo=UTC),
        ),
        AuditLog(
            id=row_day2_end_id,
            tenant_id=tenant_a,
            user_id=None,
            action=AuditAction.ORDER_CANCELLED.value,
            entity_type="order",
            entity_id=uuid4(),
            metadata_={"reason": "Out of prep", "seq": 3},
            created_at=datetime(2026, 12, 11, 23, 59, 59, tzinfo=UTC),
        ),
        AuditLog(
            id=row_after_id,
            tenant_id=tenant_a,
            user_id=mgr_id,
            action=AuditAction.BILL_CLOSED.value,
            entity_type="bill",
            entity_id=uuid4(),
            metadata_={"seq": 4},
            created_at=datetime(2026, 12, 12, 0, 0, 0, tzinfo=UTC),
        ),
        AuditLog(
            id=uuid4(),
            tenant_id=tenant_b,
            user_id=uuid4(),
            action=AuditAction.ORDER_CANCELLED.value,
            entity_type="order",
            entity_id=uuid4(),
            metadata_={"seq": 99},
            created_at=datetime(2026, 12, 11, 12, 0, 0, tzinfo=UTC),
        ),
    ]

    app, settings, _ = _build_app(fake_redis, rows=rows)
    mgr_headers = _headers(
        settings=settings,
        tenant_id=tenant_a,
        role=UserRole.MANAGER,
        user_id=mgr_id,
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Date-only `to` bound includes the full calendar day (< 2026-12-12T00:00Z).
        date_range_resp = await client.get(
            "/api/v1/audit-logs",
            params={"from": "2026-12-10", "to": "2026-12-11"},
            headers=mgr_headers,
        )
        assert date_range_resp.status_code == 200
        assert date_range_resp.json()["total"] == 2
        assert [item["id"] for item in date_range_resp.json()["items"]] == [
            str(row_day2_end_id),
            str(row_day1_start_id),
        ]

        # Full ISO timestamps filter inclusively on both ends.
        ts_range_resp = await client.get(
            "/api/v1/audit-logs",
            params={"from": "2026-12-11T23:59:59Z", "to": "2026-12-12T00:00:00Z"},
            headers=mgr_headers,
        )
        assert ts_range_resp.status_code == 200
        assert [item["id"] for item in ts_range_resp.json()["items"]] == [
            str(row_after_id),
            str(row_day2_end_id),
        ]

        # Invalid query parameters return 422.
        invalid_cases = [
            {"from": "not-a-date"},
            {"to": ""},
            {"from": "2026-12-15", "to": "2026-12-10"},
            {"from": "2026-12-12T12:00:00Z", "to": "2026-12-12T11:59:59Z"},
            {"format": "xml"},
            {"limit": 0},
            {"offset": -1},
        ]
        for params in invalid_cases:
            bad_resp = await client.get("/api/v1/audit-logs", params=params, headers=mgr_headers)
            assert bad_resp.status_code == 422, f"Expected 422 for params={params}"

        # CSV export respects filters, tenant isolation, nullable user_id, and UTC Z timestamps.
        csv_resp = await client.get(
            "/api/v1/audit-logs",
            params={"action": "ORDER_CANCELLED", "format": "csv"},
            headers=mgr_headers,
        )
        assert csv_resp.status_code == 200
        assert csv_resp.headers["content-type"].startswith("text/csv")
        assert 'attachment; filename="audit-logs.csv"' in csv_resp.headers["content-disposition"]

        parsed = list(csv.DictReader(io.StringIO(csv_resp.text)))
        assert len(parsed) == 1
        csv_row = parsed[0]
        assert tuple(csv_row.keys()) == (
            "id",
            "tenant_id",
            "user_id",
            "action",
            "entity_type",
            "entity_id",
            "metadata",
            "created_at",
        )
        assert csv_row["id"] == str(row_day2_end_id)
        assert csv_row["tenant_id"] == str(tenant_a)
        assert csv_row["user_id"] == ""
        assert csv_row["action"] == "ORDER_CANCELLED"
        assert csv_row["entity_type"] == "order"
        assert json.loads(csv_row["metadata"]) == {"reason": "Out of prep", "seq": 3}
        assert csv_row["created_at"] == "2026-12-11T23:59:59Z"
