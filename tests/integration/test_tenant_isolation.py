"""Day 13 Milestone 2 Gate cross-tenant RLS, REST, and WebSocket penetration suite.

Verifies `FR-1`..`FR-9`, `NFR-1`, `NFR-4`, `NFR-8`, and `NFR-11` across four layers:
1. Direct PostgreSQL 16 Row-Level Security (`app.tenant_id`, `ENABLE` + `FORCE` RLS) across
   all 9 `TENANT_SCOPED_TABLES` under `restaurant_app` (`NOSUPERUSER NOBYPASSRLS`).
2. Exhaustive bidirectional cross-tenant REST API penetration across `auth-service`,
   `menu-stock-service`, `order-service` (Waiter, KDS, QR), and `billing-reports-service`.
3. JWT tampering (`tenant_id` payload swap, `alg=none`, wrong secret, expired, refresh-for-access)
   and HTTP header/query spoofing (`X-Tenant-Id`, `X-Forwarded-Tenant`, `?tenant_id=`).
4. Live Nginx TLS 1.3 REST & WSS (`realtime-gateway`) tenant room isolation, including
   forged Redis Pub/Sub payload injection defense.
"""

from __future__ import annotations

import asyncio
import base64
import csv
import io
import json
import os
import ssl
import time
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import urlparse
from uuid import UUID, uuid4

import httpx
import jwt
import pytest
import websockets
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis, IsolatedTestDB
from tests.integration.test_concurrent_stock_and_rls import load_service_modules

from shared.audit import AuditAction
from shared.db import create_db_engine, create_session_factory, set_tenant_context
from shared.models import (
    TENANT_SCOPED_TABLES,
    AuditLog,
    Bill,
    IdempotencyKey,
    MenuItem,
    Order,
    OrderItem,
    OrderSource,
    OrderStatus,
    PaymentMethod,
    RestaurantTable,
    StockLedger,
    Tenant,
    User,
    UserRole,
)
from shared.redis_client import (
    close_redis,
    create_redis_client,
    kds_channel,
    menu_cache_key,
    ping_redis,
    publish_event,
    tables_channel,
)
from shared.security import create_access_token, create_qr_token

EXPECTED_RLS_TABLES: tuple[str, ...] = TENANT_SCOPED_TABLES


def spoofed_tenant_headers(
    bearer_token: str,
    foreign_tenant_id: UUID | str,
) -> dict[str, str]:
    """Build Authorization headers paired with adversarial tenant-spoofing HTTP headers."""
    foreign_tid = str(foreign_tenant_id)
    return {
        "Authorization": f"Bearer {bearer_token}",
        "X-Tenant-Id": foreign_tid,
        "X-Forwarded-Tenant": foreign_tid,
        "X-Restaurant-Tenant": foreign_tid,
    }


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(segment: str) -> bytes:
    padding = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(f"{segment}{padding}".encode("ascii"))


def build_tampered_tenant_jwt(
    valid_token: str,
    foreign_tenant_id: UUID | str,
) -> str:
    """Return a JWT whose `tenant_id` claim was swapped without re-signing."""
    parts = valid_token.split(".")
    if len(parts) != 3:
        raise ValueError("Expected a 3-segment JWT string.")
    header_b64, payload_b64, signature_b64 = parts
    payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    payload["tenant_id"] = str(foreign_tenant_id)
    tampered_payload_b64 = _b64url_encode(
        json.dumps(payload, separators=(",", ":")).encode("utf-8")
    )
    return f"{header_b64}.{tampered_payload_b64}.{signature_b64}"


def build_alg_none_jwt(
    user_id: UUID,
    tenant_id: UUID,
    role: str = "manager",
) -> str:
    """Craft an unsigned `alg=none` JWT token to test algorithm-confusion rejection."""
    now = int(datetime.now(UTC).timestamp())
    header = {"alg": "none", "typ": "JWT"}
    payload = {
        "sub": str(user_id),
        "tenant_id": str(tenant_id),
        "role": role,
        "type": "access",
        "jti": str(uuid4()),
        "iat": now,
        "exp": now + 900,
    }
    header_b64 = _b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    return f"{header_b64}.{payload_b64}."


def assert_no_foreign_tenant_markers(
    payload: Any,
    *,
    foreign_markers: Sequence[str],
    context: str = "",
) -> None:
    """Fail if any foreign tenant ID, entity ID, slug, or email leaks into `payload`."""
    serialized = (
        payload
        if isinstance(payload, str)
        else json.dumps(payload, default=str, separators=(",", ":"))
    ).lower()
    for marker in foreign_markers:
        normalized = str(marker).strip().lower()
        if not normalized:
            continue
        if normalized in serialized:
            prefix = f"[{context}] " if context else ""
            raise AssertionError(
                f"{prefix}Cross-tenant data leak detected for marker {marker!r} "
                f"in payload: {serialized[:400]}"
            )


def _assert_all_rows_belong_to_tenant(
    rows: Sequence[Any],
    expected_tenant_id: UUID,
    *,
    table_name: str,
) -> None:
    assert len(rows) >= 1, f"Expected at least 1 row in {table_name} for {expected_tenant_id}."
    for row in rows:
        assert str(row) == str(expected_tenant_id), (
            f"RLS leak in {table_name}: got tenant_id={row}, expected={expected_tenant_id}"
        )


@pytest.mark.asyncio
async def test_postgres_rls_penetration_all_nine_tables(
    seeded_isolated_db: IsolatedTestDB,
) -> None:
    """Verify fail-closed RLS (`SELECT`, `INSERT`, `UPDATE`, `DELETE`, pool reuse) on 9 tables."""
    async with seeded_isolated_db.app_session_factory() as app_probe:
        role_row = (
            await app_probe.execute(
                text(
                    "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
                )
            )
        ).one()
        assert role_row.rolsuper is False
        assert role_row.rolbypassrls is False

    # Verify ENABLE + FORCE ROW LEVEL SECURITY and active policy on every tenant-scoped table.
    async with seeded_isolated_db.admin_session_factory() as meta_session:
        rls_rows = (
            await meta_session.execute(
                text(
                    """
                    SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity, p.policyname
                    FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    LEFT JOIN pg_policies p
                      ON p.schemaname = n.nspname AND p.tablename = c.relname
                    WHERE n.nspname = 'public'
                      AND c.relname = ANY(:table_names)
                    """
                ),
                {"table_names": list(EXPECTED_RLS_TABLES)},
            )
        ).mappings().all()

        by_table = {row["relname"]: row for row in rls_rows}
        assert set(by_table.keys()) == set(EXPECTED_RLS_TABLES)
        for table_name in EXPECTED_RLS_TABLES:
            info = by_table[table_name]
            assert info["relrowsecurity"] is True, f"RLS disabled on {table_name}"
            assert info["relforcerowsecurity"] is True, f"FORCE RLS disabled on {table_name}"
            assert info["policyname"] == "tenant_isolation_policy", (
                f"Missing tenant_isolation_policy on {table_name}"
            )

    async with seeded_isolated_db.admin_session_factory() as admin_session:
        async with admin_session.begin():
            tenants = (await admin_session.execute(select(Tenant))).scalars().all()
            by_slug = {tenant.slug: tenant for tenant in tenants}
            tenant_a = by_slug["bistro-istanbul"]
            tenant_b = by_slug["aegean-kitchen"]

            fixtures_by_tenant: dict[UUID, dict[str, UUID]] = {}
            for tenant in (tenant_a, tenant_b):
                user_row = (
                    await admin_session.execute(
                        select(User).where(
                            User.tenant_id == tenant.id,
                            User.role == UserRole.CASHIER.value,
                        )
                    )
                ).scalars().first()
                table_row = (
                    await admin_session.execute(
                        select(RestaurantTable)
                        .where(RestaurantTable.tenant_id == tenant.id)
                        .order_by(RestaurantTable.table_number.asc())
                    )
                ).scalars().first()
                menu_row = (
                    await admin_session.execute(
                        select(MenuItem)
                        .where(MenuItem.tenant_id == tenant.id, MenuItem.stock_qty > 0)
                        .order_by(MenuItem.name.asc())
                    )
                ).scalars().first()
                assert user_row is not None
                assert table_row is not None
                assert menu_row is not None

                now = datetime.now(UTC)
                bill_id = uuid4()
                order_id = uuid4()
                order_item_id = uuid4()
                idem_id = uuid4()
                ledger_id = uuid4()
                audit_id = uuid4()

                admin_session.add(
                    Bill(
                        id=bill_id,
                        tenant_id=tenant.id,
                        table_id=table_row.id,
                        cashier_user_id=user_row.id,
                        payment_method=PaymentMethod.CARD.value,
                        subtotal=Decimal("100.00"),
                        tax_rate=Decimal("0.1000"),
                        tax_amount=Decimal("10.00"),
                        grand_total=Decimal("110.00"),
                        currency=tenant.currency,
                        closed_at=now,
                    )
                )
                await admin_session.flush()

                admin_session.add(
                    Order(
                        id=order_id,
                        tenant_id=tenant.id,
                        table_id=table_row.id,
                        created_by_user_id=user_row.id,
                        bill_id=bill_id,
                        source=OrderSource.WAITER.value,
                        status=OrderStatus.PAID.value,
                        subtotal=Decimal("100.00"),
                        created_at=now,
                        updated_at=now,
                    )
                )
                await admin_session.flush()

                admin_session.add(
                    OrderItem(
                        id=order_item_id,
                        tenant_id=tenant.id,
                        order_id=order_id,
                        menu_item_id=menu_row.id,
                        item_name=menu_row.name,
                        quantity=1,
                        unit_price=Decimal("100.00"),
                        line_total=Decimal("100.00"),
                        created_at=now,
                    )
                )
                admin_session.add(
                    IdempotencyKey(
                        id=idem_id,
                        tenant_id=tenant.id,
                        key=str(uuid4()),
                        endpoint="/api/v1/orders",
                        request_hash="a" * 64,
                        response_status=201,
                        response_body={"order_id": str(order_id)},
                        created_at=now,
                        expires_at=now + timedelta(hours=24),
                    )
                )
                admin_session.add(
                    StockLedger(
                        id=ledger_id,
                        tenant_id=tenant.id,
                        job_id=uuid4(),
                        order_id=order_id,
                        menu_item_id=menu_row.id,
                        delta_qty=-1,
                        remaining_stock=max(0, menu_row.stock_qty - 1),
                        reason="RLS penetration fixture",
                        created_by_user_id=user_row.id,
                        created_at=now,
                    )
                )
                admin_session.add(
                    AuditLog(
                        id=audit_id,
                        tenant_id=tenant.id,
                        user_id=user_row.id,
                        action=AuditAction.BILL_CLOSED.value,
                        entity_type="bill",
                        entity_id=bill_id,
                        metadata_={"source": "day13_rls_penetration"},
                        created_at=now,
                    )
                )
                await admin_session.flush()

                fixtures_by_tenant[tenant.id] = {
                    "users": user_row.id,
                    "tables": table_row.id,
                    "menu_items": menu_row.id,
                    "bills": bill_id,
                    "orders": order_id,
                    "order_items": order_item_id,
                    "idempotency_keys": idem_id,
                    "stock_ledger": ledger_id,
                    "audit_logs": audit_id,
                }

    ids_a = fixtures_by_tenant[tenant_a.id]
    ids_b = fixtures_by_tenant[tenant_b.id]

    # 1. Fail-closed: unbound and empty-string app.tenant_id must see 0 rows across all 9 tables.
    async with seeded_isolated_db.app_session_factory() as unbound_session:
        async with unbound_session.begin():
            for table_name in EXPECTED_RLS_TABLES:
                cnt = (
                    await unbound_session.execute(text(f"SELECT count(*) FROM {table_name}"))
                ).scalar_one()
                assert cnt == 0, f"Unbound session leaked rows in {table_name}: {cnt}"

            await unbound_session.execute(
                text("SELECT set_config('app.tenant_id', '', true)")
            )
            for table_name in EXPECTED_RLS_TABLES:
                cnt = (
                    await unbound_session.execute(text(f"SELECT count(*) FROM {table_name}"))
                ).scalar_one()
                assert cnt == 0, f"Empty app.tenant_id leaked rows in {table_name}: {cnt}"

    # 2. Cross-tenant SELECT penetration (direct, filtered, by victim ID, OR 1=1 tautology).
    async with seeded_isolated_db.tenant_session(tenant_a.id) as session_a:
        for table_name in EXPECTED_RLS_TABLES:
            all_tids = (
                await session_a.execute(text(f"SELECT tenant_id FROM {table_name}"))
            ).scalars().all()
            _assert_all_rows_belong_to_tenant(all_tids, tenant_a.id, table_name=table_name)

            filtered_b = (
                await session_a.execute(
                    text(f"SELECT id FROM {table_name} WHERE tenant_id = :victim_tid"),
                    {"victim_tid": tenant_b.id},
                )
            ).scalars().all()
            assert filtered_b == []

            by_victim_id = (
                await session_a.execute(
                    text(f"SELECT id FROM {table_name} WHERE id = :victim_id"),
                    {"victim_id": ids_b[table_name]},
                )
            ).scalars().all()
            assert by_victim_id == []

            tautology_tids = (
                await session_a.execute(
                    text(
                        f"SELECT tenant_id FROM {table_name} "
                        "WHERE tenant_id = :victim_tid OR 1=1"
                    ),
                    {"victim_tid": tenant_b.id},
                )
            ).scalars().all()
            _assert_all_rows_belong_to_tenant(tautology_tids, tenant_a.id, table_name=table_name)

    # 3. Cross-tenant INSERT penetration (WITH CHECK) across all 9 tables.
    insert_factories: list[tuple[str, Any]] = [
        (
            "users",
            lambda: User(
                id=uuid4(),
                tenant_id=tenant_b.id,
                full_name="Smuggled User",
                email=f"smuggle-{uuid4().hex[:6]}@bistro.local",
                password_hash="!INVALID",
                role=UserRole.WAITER.value,
            ),
        ),
        (
            "tables",
            lambda: RestaurantTable(
                id=uuid4(),
                tenant_id=tenant_b.id,
                table_number=999,
                name="Smuggled Table",
                capacity=4,
            ),
        ),
        (
            "menu_items",
            lambda: MenuItem(
                id=uuid4(),
                tenant_id=tenant_b.id,
                name="Smuggled Kebap",
                category="Main",
                price=Decimal("50.00"),
                stock_qty=5,
            ),
        ),
        (
            "bills",
            lambda: Bill(
                id=uuid4(),
                tenant_id=tenant_b.id,
                table_id=ids_b["tables"],
                cashier_user_id=ids_b["users"],
                payment_method=PaymentMethod.CASH.value,
                subtotal=Decimal("10.00"),
                tax_rate=Decimal("0.1000"),
                tax_amount=Decimal("1.00"),
                grand_total=Decimal("11.00"),
                currency="TRY",
            ),
        ),
        (
            "orders",
            lambda: Order(
                id=uuid4(),
                tenant_id=tenant_b.id,
                table_id=ids_b["tables"],
                created_by_user_id=ids_b["users"],
                source=OrderSource.WAITER.value,
                status=OrderStatus.PENDING.value,
                subtotal=Decimal("10.00"),
            ),
        ),
        (
            "order_items",
            lambda: OrderItem(
                id=uuid4(),
                tenant_id=tenant_b.id,
                order_id=ids_b["orders"],
                menu_item_id=ids_b["menu_items"],
                item_name="Smuggled Line",
                quantity=1,
                unit_price=Decimal("10.00"),
                line_total=Decimal("10.00"),
            ),
        ),
        (
            "idempotency_keys",
            lambda: IdempotencyKey(
                id=uuid4(),
                tenant_id=tenant_b.id,
                key=str(uuid4()),
                endpoint="/api/v1/orders",
                request_hash="b" * 64,
                response_status=201,
                response_body={},
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            ),
        ),
        (
            "stock_ledger",
            lambda: StockLedger(
                id=uuid4(),
                tenant_id=tenant_b.id,
                job_id=uuid4(),
                order_id=ids_b["orders"],
                menu_item_id=ids_b["menu_items"],
                delta_qty=-1,
                remaining_stock=1,
                reason="Smuggled ledger",
            ),
        ),
        (
            "audit_logs",
            lambda: AuditLog(
                id=uuid4(),
                tenant_id=tenant_b.id,
                user_id=ids_b["users"],
                action=AuditAction.ORDER_CREATED.value,
                entity_type="order",
                entity_id=ids_b["orders"],
                metadata_={},
            ),
        ),
    ]
    assert {name for name, _ in insert_factories} == set(EXPECTED_RLS_TABLES)

    for table_name, factory in insert_factories:
        with pytest.raises(DBAPIError, match="row-level security policy"):
            async with seeded_isolated_db.tenant_session(tenant_a.id) as attack_session:
                attack_session.add(factory())
                await attack_session.flush()
        assert table_name in EXPECTED_RLS_TABLES

    # 4. Cross-tenant UPDATE and DELETE penetration (0 rows affected + WITH CHECK block).
    update_statements: dict[str, str] = {
        "users": "UPDATE users SET full_name = 'Pwned' WHERE id = :victim_id",
        "tables": "UPDATE tables SET name = 'Pwned' WHERE id = :victim_id",
        "menu_items": "UPDATE menu_items SET price = 1.00 WHERE id = :victim_id",
        "bills": "UPDATE bills SET grand_total = 0.00 WHERE id = :victim_id",
        "orders": "UPDATE orders SET status = 'cancelled' WHERE id = :victim_id",
        "order_items": "UPDATE order_items SET quantity = 99 WHERE id = :victim_id",
        "idempotency_keys": (
            "UPDATE idempotency_keys SET response_status = 500 WHERE id = :victim_id"
        ),
        "stock_ledger": "UPDATE stock_ledger SET delta_qty = 99 WHERE id = :victim_id",
        "audit_logs": "UPDATE audit_logs SET action = 'TAMPERED' WHERE id = :victim_id",
    }
    async with seeded_isolated_db.tenant_session(tenant_a.id) as mut_session:
        for table_name in EXPECTED_RLS_TABLES:
            upd_res = await mut_session.execute(
                text(update_statements[table_name]),
                {"victim_id": ids_b[table_name]},
            )
            assert upd_res.rowcount == 0, f"Cross-tenant UPDATE modified {table_name}"

            del_res = await mut_session.execute(
                text(f"DELETE FROM {table_name} WHERE id = :victim_id"),
                {"victim_id": ids_b[table_name]},
            )
            assert del_res.rowcount == 0, f"Cross-tenant DELETE removed row from {table_name}"

    with pytest.raises(DBAPIError, match="row-level security policy"):
        async with seeded_isolated_db.tenant_session(tenant_a.id) as reassign_session:
            await reassign_session.execute(
                text("UPDATE menu_items SET tenant_id = :victim_tid WHERE id = :own_id"),
                {"victim_tid": tenant_b.id, "own_id": ids_a["menu_items"]},
            )

    # 5. Connection-pool reuse check: SET LOCAL must never bleed across pooled connections.
    single_pool_engine = create_db_engine(seeded_isolated_db.app_url)
    try:
        single_factory = create_session_factory(single_pool_engine)
        async with single_factory() as s1:
            async with s1.begin():
                await set_tenant_context(s1, tenant_a.id)
                pid_1 = (await s1.execute(text("SELECT pg_backend_pid()"))).scalar_one()
                tids_1 = (
                    await s1.execute(text("SELECT DISTINCT tenant_id FROM menu_items"))
                ).scalars().all()
                assert tids_1 == [tenant_a.id]

        async with single_factory() as s2:
            async with s2.begin():
                pid_2 = (await s2.execute(text("SELECT pg_backend_pid()"))).scalar_one()
                assert pid_2 == pid_1
                menu_cnt = (
                    await s2.execute(text("SELECT count(*) FROM menu_items"))
                ).scalar_one()
                order_cnt = (
                    await s2.execute(text("SELECT count(*) FROM orders"))
                ).scalar_one()
                assert menu_cnt == 0
                assert order_cnt == 0

        async with single_factory() as s3:
            async with s3.begin():
                await set_tenant_context(s3, tenant_b.id)
                pid_3 = (await s3.execute(text("SELECT pg_backend_pid()"))).scalar_one()
                assert pid_3 == pid_1
                tids_3 = (
                    await s3.execute(text("SELECT DISTINCT tenant_id FROM menu_items"))
                ).scalars().all()
                assert tids_3 == [tenant_b.id]
    finally:
        await single_pool_engine.dispose()


@pytest.mark.asyncio
async def test_rest_api_cross_tenant_penetration_all_services(
    seeded_isolated_db: IsolatedTestDB,
) -> None:
    """Bidirectional REST penetration across auth, menu-stock, order, and billing services."""
    redis = InMemoryRedis(healthy=True)

    auth_cfg_cls, create_auth_app = load_service_modules("auth-service", "AuthServiceSettings")
    menu_cfg_cls, create_menu_app = load_service_modules(
        "menu-stock-service", "MenuStockServiceSettings"
    )
    order_cfg_cls, create_order_app = load_service_modules(
        "order-service", "OrderServiceSettings"
    )
    billing_cfg_cls, create_billing_app = load_service_modules(
        "billing-reports-service", "BillingReportsServiceSettings"
    )

    auth_app = create_auth_app(
        auth_cfg_cls(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET),
        redis_client=redis,
        db_engine=seeded_isolated_db.app_engine,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )
    menu_app = create_menu_app(
        menu_cfg_cls(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET),
        redis_client=redis,
        db_engine=seeded_isolated_db.app_engine,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )
    order_app = create_order_app(
        order_cfg_cls(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET),
        redis_client=redis,
        db_engine=seeded_isolated_db.app_engine,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )
    billing_app = create_billing_app(
        billing_cfg_cls(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET),
        redis_client=redis,
        db_engine=seeded_isolated_db.app_engine,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )

    async with seeded_isolated_db.admin_session_factory() as admin_session:
        tenants = (await admin_session.execute(select(Tenant))).scalars().all()
        by_slug = {t.slug: t for t in tenants}
        bistro = by_slug["bistro-istanbul"]
        aegean = by_slug["aegean-kitchen"]

    async def _load_tenant_resources(
        tenant_id: UUID,
    ) -> tuple[dict[str, User], list[RestaurantTable], list[MenuItem]]:
        async with seeded_isolated_db.tenant_session(tenant_id) as session:
            users = (await session.execute(select(User))).scalars().all()
            tables = (
                await session.execute(
                    select(RestaurantTable).order_by(RestaurantTable.table_number.asc())
                )
            ).scalars().all()
            items = (
                await session.execute(
                    select(MenuItem)
                    .where(MenuItem.is_available.is_(True), MenuItem.stock_qty >= 10)
                    .order_by(MenuItem.name.asc())
                )
            ).scalars().all()
        return {u.role: u for u in users}, list(tables), list(items)

    bistro_users, bistro_tables, bistro_items = await _load_tenant_resources(bistro.id)
    aegean_users, aegean_tables, aegean_items = await _load_tenant_resources(aegean.id)

    test_settings = auth_cfg_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )

    def _headers_for(user: User, tenant: Tenant, role: UserRole) -> dict[str, str]:
        tok = create_access_token(
            user_id=user.id,
            tenant_id=tenant.id,
            role=role,
            settings=test_settings,
        )
        return {"Authorization": f"Bearer {tok}"}

    a_tokens = {
        role: create_access_token(
            user_id=bistro_users[role.value].id,
            tenant_id=bistro.id,
            role=role,
            settings=test_settings,
        )
        for role in UserRole
    }
    b_tokens = {
        role: create_access_token(
            user_id=aegean_users[role.value].id,
            tenant_id=aegean.id,
            role=role,
            settings=test_settings,
        )
        for role in UserRole
    }
    a_hdr = {role: {"Authorization": f"Bearer {tok}"} for role, tok in a_tokens.items()}
    b_hdr = {role: {"Authorization": f"Bearer {tok}"} for role, tok in b_tokens.items()}

    seed_password = os.getenv("SEED_DEFAULT_PASSWORD", "DemoPass123!")

    async with (
        AsyncClient(transport=ASGITransport(app=auth_app), base_url="http://auth") as auth_c,
        AsyncClient(transport=ASGITransport(app=menu_app), base_url="http://menu") as menu_c,
        AsyncClient(transport=ASGITransport(app=order_app), base_url="http://order") as order_c,
        AsyncClient(
            transport=ASGITransport(app=billing_app), base_url="http://billing"
        ) as bill_c,
    ):
        # 1. Seed realistic orders, closed bills, and open bills in BOTH tenants via live APIs.
        a_login_res = await auth_c.post(
            "/api/v1/auth/login",
            json={
                "tenant_slug": "bistro-istanbul",
                "email": bistro_users["waiter"].email,
                "password": seed_password,
            },
        )
        b_login_res = await auth_c.post(
            "/api/v1/auth/login",
            json={
                "tenant_slug": "aegean-kitchen",
                "email": aegean_users["waiter"].email,
                "password": seed_password,
            },
        )
        assert a_login_res.status_code == 200
        assert b_login_res.status_code == 200
        a_login_body = a_login_res.json()
        b_login_body = b_login_res.json()

        a_qr_1 = (
            await menu_c.get(
                f"/api/v1/tables/{bistro_tables[0].id}/qr-token",
                headers=a_hdr[UserRole.MANAGER],
            )
        ).json()["qr_token"]
        a_qr_2 = (
            await menu_c.get(
                f"/api/v1/tables/{bistro_tables[1].id}/qr-token",
                headers=a_hdr[UserRole.MANAGER],
            )
        ).json()["qr_token"]
        b_qr_1 = (
            await menu_c.get(
                f"/api/v1/tables/{aegean_tables[0].id}/qr-token",
                headers=b_hdr[UserRole.MANAGER],
            )
        ).json()["qr_token"]

        # Tenant A: Table 1 closed bill + Table 2 open ready order
        a_order_1_res = await order_c.post(
            "/api/v1/orders",
            headers={**a_hdr[UserRole.WAITER], "Idempotency-Key": str(uuid4())},
            json={
                "table_id": str(bistro_tables[0].id),
                "items": [{"menu_item_id": str(bistro_items[0].id), "quantity": 1}],
            },
        )
        assert a_order_1_res.status_code == 201
        a_order_1_id = a_order_1_res.json()["order_id"]

        assert (
            await order_c.patch(
                f"/api/v1/orders/{a_order_1_id}/ready",
                headers=a_hdr[UserRole.CHEF],
            )
        ).status_code == 200
        a_bill_res = await bill_c.post(
            "/api/v1/bills/close",
            headers=a_hdr[UserRole.CASHIER],
            json={"table_id": str(bistro_tables[0].id), "payment_method": "card"},
        )
        assert a_bill_res.status_code == 201
        a_bill_id = a_bill_res.json()["bill_id"]

        a_open_order_res = await order_c.post(
            f"/api/v1/qr/{a_qr_2}/orders",
            headers={"Idempotency-Key": str(uuid4())},
            json={"items": [{"menu_item_id": str(bistro_items[1].id), "quantity": 1}]},
        )
        assert a_open_order_res.status_code == 201
        a_open_order_id = a_open_order_res.json()["order_id"]

        # Tenant B: Table 1 closed bill + Table 2 open ready order (plus pending Table 3 order)
        b_order_1_res = await order_c.post(
            "/api/v1/orders",
            headers={**b_hdr[UserRole.WAITER], "Idempotency-Key": str(uuid4())},
            json={
                "table_id": str(aegean_tables[0].id),
                "items": [{"menu_item_id": str(aegean_items[0].id), "quantity": 2}],
            },
        )
        assert b_order_1_res.status_code == 201
        b_order_1_id = b_order_1_res.json()["order_id"]
        assert (
            await order_c.patch(
                f"/api/v1/orders/{b_order_1_id}/ready",
                headers=b_hdr[UserRole.CHEF],
            )
        ).status_code == 200
        b_bill_res = await bill_c.post(
            "/api/v1/bills/close",
            headers=b_hdr[UserRole.CASHIER],
            json={"table_id": str(aegean_tables[0].id), "payment_method": "cash"},
        )
        assert b_bill_res.status_code == 201
        b_bill_id = b_bill_res.json()["bill_id"]

        b_ready_order_res = await order_c.post(
            "/api/v1/orders",
            headers={**b_hdr[UserRole.WAITER], "Idempotency-Key": str(uuid4())},
            json={
                "table_id": str(aegean_tables[1].id),
                "items": [{"menu_item_id": str(aegean_items[0].id), "quantity": 1}],
            },
        )
        assert b_ready_order_res.status_code == 201
        b_ready_order_id = b_ready_order_res.json()["order_id"]
        assert (
            await order_c.patch(
                f"/api/v1/orders/{b_ready_order_id}/ready",
                headers=b_hdr[UserRole.CHEF],
            )
        ).status_code == 200

        b_pending_order_res = await order_c.post(
            f"/api/v1/qr/{b_qr_1}/orders",
            headers={"Idempotency-Key": str(uuid4())},
            json={"items": [{"menu_item_id": str(aegean_items[1].id), "quantity": 1}]},
        )
        assert b_pending_order_res.status_code == 201
        b_pending_order_id = b_pending_order_res.json()["order_id"]

        b_markers: list[str] = [
            str(aegean.id),
            aegean.slug,
            aegean.name,
            *[str(u.id) for u in aegean_users.values()],
            *[u.email for u in aegean_users.values()],
            *[str(t.id) for t in aegean_tables],
            *[str(m.id) for m in aegean_items],
            b_order_1_id,
            b_ready_order_id,
            b_pending_order_id,
            b_bill_id,
        ]
        a_markers: list[str] = [
            str(bistro.id),
            bistro.slug,
            bistro.name,
            *[str(u.id) for u in bistro_users.values()],
            *[u.email for u in bistro_users.values()],
            *[str(t.id) for t in bistro_tables],
            *[str(m.id) for m in bistro_items],
            a_order_1_id,
            a_open_order_id,
            a_bill_id,
        ]

        # 2. Auth-service cross-tenant penetration
        cross_login = await auth_c.post(
            "/api/v1/auth/login",
            json={
                "tenant_slug": "aegean-kitchen",
                "email": bistro_users["waiter"].email,
                "password": seed_password,
            },
        )
        assert cross_login.status_code == 401
        assert cross_login.json()["detail"] == "Invalid email, password, or restaurant code."

        me_res = await auth_c.get(
            f"/api/v1/auth/me?tenant_id={aegean.id}",
            headers=spoofed_tenant_headers(a_tokens[UserRole.MANAGER], aegean.id),
        )
        assert me_res.status_code == 200
        assert me_res.json()["tenant_id"] == str(bistro.id)
        assert_no_foreign_tenant_markers(
            me_res.json(),
            foreign_markers=b_markers,
            context="auth/me",
        )

        users_res = await auth_c.get(
            f"/api/v1/auth/users?tenant_id={aegean.id}",
            headers=spoofed_tenant_headers(a_tokens[UserRole.MANAGER], aegean.id),
        )
        assert users_res.status_code == 200
        assert_no_foreign_tenant_markers(
            users_res.json(),
            foreign_markers=b_markers,
            context="auth/users",
        )

        # Cross-tenant refresh revocation via logout must NOT revoke Tenant B's refresh token.
        cross_logout = await auth_c.post(
            "/api/v1/auth/logout",
            headers={"Authorization": f"Bearer {a_login_body['access_token']}"},
            json={"refresh_token": b_login_body["refresh_token"]},
        )
        assert cross_logout.status_code == 204
        b_refresh_after = await auth_c.post(
            "/api/v1/auth/refresh",
            json={"refresh_token": b_login_body["refresh_token"]},
        )
        assert b_refresh_after.status_code == 200

        # Cross-tenant staff anonymization must return 404 and leave victim active.
        del_victim = await auth_c.delete(
            f"/api/v1/auth/users/{aegean_users['waiter'].id}",
            headers=spoofed_tenant_headers(a_tokens[UserRole.MANAGER], aegean.id),
        )
        assert del_victim.status_code == 404
        assert (
            await auth_c.get("/api/v1/auth/me", headers=b_hdr[UserRole.WAITER])
        ).status_code == 200

        # 3. Menu-stock-service & Audit logs cross-tenant penetration
        for call_idx in range(2):  # Exercise cache miss then Redis cache hit
            menu_a = await menu_c.get(
                f"/api/v1/menu?tenant_id={aegean.id}",
                headers=spoofed_tenant_headers(a_tokens[UserRole.WAITER], aegean.id),
            )
            assert menu_a.status_code == 200
            assert_no_foreign_tenant_markers(
                menu_a.json(),
                foreign_markers=b_markers,
                context=f"menu A #{call_idx}",
            )

            menu_b = await menu_c.get(
                f"/api/v1/menu?tenant_id={bistro.id}",
                headers=spoofed_tenant_headers(b_tokens[UserRole.WAITER], bistro.id),
            )
            assert menu_b.status_code == 200
            assert_no_foreign_tenant_markers(
                menu_b.json(),
                foreign_markers=a_markers,
                context=f"menu B #{call_idx}",
            )
        assert menu_cache_key(bistro.id) in redis.store
        assert menu_cache_key(aegean.id) in redis.store

        b_item_before = aegean_items[0]
        assert (
            await menu_c.patch(
                f"/api/v1/menu/{b_item_before.id}",
                headers=spoofed_tenant_headers(a_tokens[UserRole.MANAGER], aegean.id),
                json={"price": "1.00"},
            )
        ).status_code == 404
        pub_count_before = len(redis.published)
        assert (
            await menu_c.patch(
                f"/api/v1/menu/{b_item_before.id}/stock",
                headers=spoofed_tenant_headers(a_tokens[UserRole.MANAGER], aegean.id),
                json={"stock_qty": 0, "reason": "Cross-tenant sabotage"},
            )
        ).status_code == 404
        assert len(redis.published) == pub_count_before

        tables_a = await menu_c.get(
            f"/api/v1/tables?tenant_id={aegean.id}",
            headers=spoofed_tenant_headers(a_tokens[UserRole.WAITER], aegean.id),
        )
        assert tables_a.status_code == 200
        assert_no_foreign_tenant_markers(
            tables_a.json(),
            foreign_markers=b_markers,
            context="tables A",
        )

        b_table_target = aegean_tables[1]
        assert (
            await menu_c.patch(
                f"/api/v1/tables/{b_table_target.id}",
                headers=spoofed_tenant_headers(a_tokens[UserRole.MANAGER], aegean.id),
                json={"status": "empty"},
            )
        ).status_code == 404
        assert (
            await menu_c.get(
                f"/api/v1/tables/{b_table_target.id}/qr-token",
                headers=spoofed_tenant_headers(a_tokens[UserRole.MANAGER], aegean.id),
            )
        ).status_code == 404
        assert (
            await menu_c.post(
                f"/api/v1/tables/{b_table_target.id}/qr-token/rotate",
                headers=spoofed_tenant_headers(a_tokens[UserRole.MANAGER], aegean.id),
            )
        ).status_code == 404

        audit_json = await menu_c.get(
            f"/api/v1/audit-logs?tenant_id={aegean.id}&limit=100",
            headers=spoofed_tenant_headers(a_tokens[UserRole.MANAGER], aegean.id),
        )
        assert audit_json.status_code == 200
        assert_no_foreign_tenant_markers(
            audit_json.json(),
            foreign_markers=b_markers,
            context="audit-logs JSON A",
        )

        audit_csv = await menu_c.get(
            f"/api/v1/audit-logs?format=csv&tenant_id={bistro.id}&limit=100",
            headers=spoofed_tenant_headers(b_tokens[UserRole.MANAGER], bistro.id),
        )
        assert audit_csv.status_code == 200
        non_probe_a_markers = [m for m in a_markers if m != bistro_users["waiter"].email]
        assert_no_foreign_tenant_markers(
            audit_csv.text,
            foreign_markers=non_probe_a_markers,
            context="audit-logs CSV B",
        )
        csv_rows = list(csv.DictReader(io.StringIO(audit_csv.text)))
        assert len(csv_rows) >= 1
        for csv_row in csv_rows:
            assert csv_row["tenant_id"] == str(aegean.id)
            if csv_row["action"] != AuditAction.LOGIN_FAILED.value:
                assert_no_foreign_tenant_markers(
                    csv_row,
                    foreign_markers=a_markers,
                    context="audit-logs CSV B non-login row",
                )
            elif bistro_users["waiter"].email in csv_row.get("metadata", ""):
                assert csv_row["entity_id"] == str(aegean.id)
                assert csv_row["user_id"] == ""

        # 4. Order-service (Waiter, Idempotency, KDS, QR) cross-tenant penetration
        assert (
            await order_c.post(
                "/api/v1/orders",
                headers={
                    **spoofed_tenant_headers(a_tokens[UserRole.WAITER], aegean.id),
                    "Idempotency-Key": str(uuid4()),
                },
                json={
                    "table_id": str(aegean_tables[2].id),
                    "items": [{"menu_item_id": str(bistro_items[0].id), "quantity": 1}],
                },
            )
        ).status_code == 404

        assert (
            await order_c.post(
                "/api/v1/orders",
                headers={
                    **spoofed_tenant_headers(a_tokens[UserRole.WAITER], aegean.id),
                    "Idempotency-Key": str(uuid4()),
                },
                json={
                    "table_id": str(bistro_tables[2].id),
                    "items": [{"menu_item_id": str(aegean_items[0].id), "quantity": 1}],
                },
            )
        ).status_code == 404

        # Same Idempotency-Key across two tenants must stay isolated (no cross-tenant replay).
        shared_idem_key = str(uuid4())
        idem_a_res = await order_c.post(
            "/api/v1/orders",
            headers={**a_hdr[UserRole.WAITER], "Idempotency-Key": shared_idem_key},
            json={
                "table_id": str(bistro_tables[2].id),
                "items": [{"menu_item_id": str(bistro_items[0].id), "quantity": 1}],
            },
        )
        idem_b_res = await order_c.post(
            "/api/v1/orders",
            headers={**b_hdr[UserRole.WAITER], "Idempotency-Key": shared_idem_key},
            json={
                "table_id": str(aegean_tables[2].id),
                "items": [{"menu_item_id": str(aegean_items[0].id), "quantity": 1}],
            },
        )
        assert idem_a_res.status_code == 201
        assert idem_b_res.status_code == 201
        assert idem_a_res.json()["tenant_id"] == str(bistro.id)
        assert idem_b_res.json()["tenant_id"] == str(aegean.id)
        assert idem_a_res.json()["order_id"] != idem_b_res.json()["order_id"]

        kds_a = await order_c.get(
            f"/api/v1/orders/kds?tenant_id={aegean.id}",
            headers=spoofed_tenant_headers(a_tokens[UserRole.CHEF], aegean.id),
        )
        assert kds_a.status_code == 200
        assert_no_foreign_tenant_markers(
            kds_a.json(),
            foreign_markers=b_markers,
            context="orders/kds A",
        )

        for action_path, actor_role in (
            ("preparing", UserRole.CHEF),
            ("ready", UserRole.CHEF),
            ("delivered", UserRole.WAITER),
        ):
            assert (
                await order_c.patch(
                    f"/api/v1/orders/{b_pending_order_id}/{action_path}",
                    headers=spoofed_tenant_headers(a_tokens[actor_role], aegean.id),
                )
            ).status_code == 404

        assert (
            await order_c.patch(
                f"/api/v1/orders/{b_pending_order_id}/cancel",
                headers=spoofed_tenant_headers(a_tokens[UserRole.MANAGER], aegean.id),
                json={"reason": "Cross-tenant cancel"},
            )
        ).status_code == 404

        # QR endpoints: menu isolation, cross-tenant item injection, order status poll, forged QR
        qr_menu_a = await order_c.get(f"/api/v1/qr/{a_qr_1}/menu")
        assert qr_menu_a.status_code == 200
        assert_no_foreign_tenant_markers(
            qr_menu_a.json(),
            foreign_markers=b_markers,
            context="qr/menu A",
        )

        assert (
            await order_c.post(
                f"/api/v1/qr/{a_qr_1}/orders",
                headers={"Idempotency-Key": str(uuid4())},
                json={"items": [{"menu_item_id": str(aegean_items[0].id), "quantity": 1}]},
            )
        ).status_code == 404

        assert (
            await order_c.get(f"/api/v1/qr/{a_qr_1}/orders/{b_pending_order_id}")
        ).status_code == 404
        assert (
            await order_c.get(f"/api/v1/qr/{a_qr_1}/orders/{a_open_order_id}")
        ).status_code == 404

        mismatched_qr = create_qr_token(
            tenant_id=bistro.id,
            table_id=aegean_tables[0].id,
            table_number=aegean_tables[0].table_number,
            qr_version=aegean_tables[0].qr_version,
            settings=test_settings,
        )
        assert (await order_c.get(f"/api/v1/qr/{mismatched_qr}/menu")).status_code == 401

        # 5. Billing-reports-service cross-tenant penetration
        active_a = await bill_c.get(
            f"/api/v1/bills/active?tenant_id={aegean.id}",
            headers=spoofed_tenant_headers(a_tokens[UserRole.CASHIER], aegean.id),
        )
        assert active_a.status_code == 200
        assert_no_foreign_tenant_markers(
            active_a.json(),
            foreign_markers=b_markers,
            context="bills/active A",
        )

        history_a = await bill_c.get(
            f"/api/v1/bills/history?tenant_id={aegean.id}",
            headers=spoofed_tenant_headers(a_tokens[UserRole.CASHIER], aegean.id),
        )
        assert history_a.status_code == 200
        assert_no_foreign_tenant_markers(
            history_a.json(),
            foreign_markers=b_markers,
            context="bills/history A",
        )

        assert (
            await bill_c.get(
                f"/api/v1/bills/table/{aegean_tables[1].id}",
                headers=spoofed_tenant_headers(a_tokens[UserRole.CASHIER], aegean.id),
            )
        ).status_code == 404
        assert (
            await bill_c.post(
                "/api/v1/bills/close",
                headers=spoofed_tenant_headers(a_tokens[UserRole.CASHIER], aegean.id),
                json={"table_id": str(aegean_tables[1].id), "payment_method": "card"},
            )
        ).status_code == 404
        assert (
            await bill_c.get(
                f"/api/v1/bills/{b_bill_id}",
                headers=spoofed_tenant_headers(a_tokens[UserRole.CASHIER], aegean.id),
            )
        ).status_code == 404

        today_str = datetime.now(UTC).date().isoformat()
        rev_a = await bill_c.get(
            f"/api/v1/reports/revenue?from={today_str}&to={today_str}&tenant_id={aegean.id}",
            headers=spoofed_tenant_headers(a_tokens[UserRole.MANAGER], aegean.id),
        )
        assert rev_a.status_code == 200
        rev_a_body = rev_a.json()
        assert_no_foreign_tenant_markers(
            rev_a_body,
            foreign_markers=b_markers,
            context="reports/revenue A",
        )
        assert rev_a_body["summary"]["closed_bill_count"] == 1
        assert rev_a_body["summary"]["total_revenue"] == a_bill_res.json()["grand_total"]

        # Verify victim resources remained completely untouched after all cross-tenant attacks.
        async with seeded_isolated_db.tenant_session(aegean.id) as verify_b:
            victim_bill_row = (
                await verify_b.execute(select(Bill).where(Bill.id == UUID(b_bill_id)))
            ).scalar_one()
            assert victim_bill_row.grand_total == Decimal(b_bill_res.json()["grand_total"])
            victim_ready_order = (
                await verify_b.execute(select(Order).where(Order.id == UUID(b_ready_order_id)))
            ).scalar_one()
            assert victim_ready_order.status == OrderStatus.READY.value
            victim_pending_order = (
                await verify_b.execute(select(Order).where(Order.id == UUID(b_pending_order_id)))
            ).scalar_one()
            assert victim_pending_order.status == OrderStatus.PENDING.value
            victim_table = (
                await verify_b.execute(
                    select(RestaurantTable).where(RestaurantTable.id == b_table_target.id)
                )
            ).scalar_one()
            assert victim_table.qr_version == b_table_target.qr_version

        # 6. JWT tampering & algorithm-confusion attacks rejected (401) across all 4 services.
        tampered_a = build_tampered_tenant_jwt(a_tokens[UserRole.MANAGER], aegean.id)
        alg_none_a = build_alg_none_jwt(bistro_users["manager"].id, aegean.id, role="manager")
        wrong_secret_tok = jwt.encode(
            {
                "sub": str(bistro_users["manager"].id),
                "tenant_id": str(aegean.id),
                "role": "manager",
                "type": "access",
                "jti": str(uuid4()),
                "iat": int(datetime.now(UTC).timestamp()),
                "exp": int((datetime.now(UTC) + timedelta(minutes=15)).timestamp()),
            },
            "attacker-wrong-secret-key-32-bytes",
            algorithm="HS256",
        )
        expired_tok = create_access_token(
            user_id=bistro_users["manager"].id,
            tenant_id=bistro.id,
            role=UserRole.MANAGER,
            settings=test_settings,
            expires_delta=timedelta(minutes=-5),
        )
        refresh_as_access = b_refresh_after.json()["refresh_token"]

        bad_tokens = (
            tampered_a,
            alg_none_a,
            wrong_secret_tok,
            expired_tok,
            refresh_as_access,
        )
        protected_probes = (
            (auth_c, "/api/v1/auth/me"),
            (menu_c, "/api/v1/menu"),
            (order_c, "/api/v1/orders/kds"),
            (bill_c, "/api/v1/bills/active"),
        )
        for bad_tok in bad_tokens:
            bad_headers = {"Authorization": f"Bearer {bad_tok}"}
            for svc_client, path in protected_probes:
                res = await svc_client.get(path, headers=bad_headers)
                assert res.status_code == 401, (
                    f"Expected 401 on {path} for bad token, got {res.status_code}"
                )


def _build_strict_tls13_ssl_context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    return ctx


def _to_wss_base_url(live_tls_base_url: str) -> str:
    parsed = urlparse(live_tls_base_url)
    if parsed.scheme != "https" or not parsed.netloc:
        pytest.skip(f"LIVE_TLS_BASE_URL must be HTTPS, got {live_tls_base_url!r}")
    return f"wss://{parsed.netloc}"


async def _login_live_staff(
    client: httpx.AsyncClient,
    base_url: str,
    *,
    tenant_slug: str,
    email: str,
) -> dict[str, Any]:
    password = os.getenv("SEED_DEFAULT_PASSWORD", "DemoPass123!")
    resp = await client.post(
        f"{base_url}/api/v1/auth/login",
        json={"tenant_slug": tenant_slug, "email": email, "password": password},
    )
    assert resp.status_code == 200, f"Login failed for {email}: {resp.status_code} {resp.text}"
    return dict(resp.json())


async def _open_live_ws(
    wss_base: str,
    *,
    token: str,
    channels: str,
    ssl_ctx: ssl.SSLContext,
    expected_tenant_id: str,
    spoof_tenant_id: str,
) -> Any:
    ws = await websockets.connect(
        f"{wss_base}/ws?token={token}&channels={channels}&tenant_id={spoof_tenant_id}",
        ssl=ssl_ctx,
        open_timeout=10,
        ping_interval=None,
    )
    hello = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
    assert hello["type"] == "connected"
    assert hello["tenant_id"] == expected_tenant_id
    return ws


async def _collect_matching_ws_events(
    ws: Any,
    *,
    predicate: Any,
    wait_seconds: float = 1.0,
) -> list[dict[str, Any]]:
    matched: list[dict[str, Any]] = []
    all_seen: list[dict[str, Any]] = []
    deadline = time.perf_counter() + wait_seconds
    while time.perf_counter() < deadline:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            break
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
        except TimeoutError:
            break
        msg = json.loads(raw)
        if msg.get("type") == "pong":
            continue
        all_seen.append(msg)
        if predicate(msg):
            matched.append(msg)
            break
    return matched if matched else [m for m in all_seen if predicate(m)]


async def _assert_live_ws_silent(ws: Any, *, silence_window: float = 0.4) -> None:
    unexpected: list[dict[str, Any]] = []
    deadline = time.perf_counter() + silence_window
    while True:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            break
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
        except TimeoutError:
            break
        msg = json.loads(raw)
        if msg.get("type") != "pong":
            unexpected.append(msg)
    assert unexpected == [], f"Unexpected cross-tenant WS event leaked: {unexpected}"

    await ws.send(json.dumps({"type": "ping"}))
    pong = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
    assert pong["type"] == "pong"


@pytest.mark.asyncio
async def test_live_tls_rest_and_websocket_tenant_isolation_penetration(
    live_tls_base_url: str,
) -> None:
    """Live Nginx TLS 1.3 REST + WSS cross-tenant penetration against running Compose stack."""
    redis_url = os.getenv("REDIS_URL", "").strip()
    if not redis_url:
        pytest.skip("Set REDIS_URL to run live cross-tenant REST & WebSocket penetration tests.")
    redis_client = create_redis_client(redis_url)
    if not await ping_redis(redis_client):
        await close_redis(redis_client)
        pytest.skip(f"Redis not reachable at {redis_url}.")

    wss_base = _to_wss_base_url(live_tls_base_url)
    ssl_ctx = _build_strict_tls13_ssl_context()

    try:
        async with httpx.AsyncClient(verify=False, timeout=15.0) as client:
            try:
                auth_health = await client.get(f"{live_tls_base_url}/api/v1/auth/readyz")
                ws_health = await client.get(f"{live_tls_base_url}/ws/readyz")
            except httpx.HTTPError as exc:
                pytest.skip(f"Live Nginx TLS stack unreachable at {live_tls_base_url}: {exc}")
            if auth_health.status_code != 200 or ws_health.status_code != 200:
                pytest.skip("Live auth-service or realtime-gateway is not ready.")

            a_logins = {
                role: await _login_live_staff(
                    client,
                    live_tls_base_url,
                    tenant_slug="bistro-istanbul",
                    email=f"{role}@bistro.local",
                )
                for role in ("manager", "waiter", "chef", "cashier")
            }
            b_logins = {
                role: await _login_live_staff(
                    client,
                    live_tls_base_url,
                    tenant_slug="aegean-kitchen",
                    email=f"{role}@aegean.local",
                )
                for role in ("manager", "waiter", "chef", "cashier")
            }
            tenant_a_id = str(a_logins["manager"]["user"]["tenant_id"])
            tenant_b_id = str(b_logins["manager"]["user"]["tenant_id"])
            assert tenant_a_id != tenant_b_id

            a_tok = {r: str(data["access_token"]) for r, data in a_logins.items()}
            b_tok = {r: str(data["access_token"]) for r, data in b_logins.items()}

            a_menu_res = await client.get(
                f"{live_tls_base_url}/api/v1/menu",
                headers={"Authorization": f"Bearer {a_tok['manager']}"},
            )
            b_menu_res = await client.get(
                f"{live_tls_base_url}/api/v1/menu",
                headers={"Authorization": f"Bearer {b_tok['manager']}"},
            )
            a_tables_res = await client.get(
                f"{live_tls_base_url}/api/v1/tables",
                headers={"Authorization": f"Bearer {a_tok['manager']}"},
            )
            b_tables_res = await client.get(
                f"{live_tls_base_url}/api/v1/tables",
                headers={"Authorization": f"Bearer {b_tok['manager']}"},
            )
            assert a_menu_res.status_code == 200
            assert b_menu_res.status_code == 200
            assert a_tables_res.status_code == 200
            assert b_tables_res.status_code == 200

            a_item = next(
                item
                for item in a_menu_res.json()["items"]
                if item["is_available"] and int(item["stock_qty"]) >= 3
            )
            b_item = next(
                item
                for item in b_menu_res.json()["items"]
                if item["is_available"] and int(item["stock_qty"]) >= 1
            )
            a_table = a_tables_res.json()["items"][0]
            b_table = b_tables_res.json()["items"][0]
            original_a_stock = int(a_item["stock_qty"])

            b_users_res = await client.get(
                f"{live_tls_base_url}/api/v1/auth/users",
                headers={"Authorization": f"Bearer {b_tok['manager']}"},
            )
            assert b_users_res.status_code == 200

            b_markers: list[str] = [
                tenant_b_id,
                "aegean-kitchen",
                *[str(u["id"]) for u in b_users_res.json()["items"]],
                *[str(u["email"]) for u in b_users_res.json()["items"]],
                *[str(t["id"]) for t in b_tables_res.json()["items"]],
                *[str(m["id"]) for m in b_menu_res.json()["items"]],
            ]

            today_str = datetime.now(UTC).date().isoformat()
            spoofed_reads = (
                ("manager", f"/api/v1/auth/users?tenant_id={tenant_b_id}"),
                ("waiter", f"/api/v1/menu?tenant_id={tenant_b_id}"),
                ("waiter", f"/api/v1/tables?tenant_id={tenant_b_id}"),
                ("chef", f"/api/v1/orders/kds?tenant_id={tenant_b_id}"),
                ("cashier", f"/api/v1/bills/active?tenant_id={tenant_b_id}"),
                ("cashier", f"/api/v1/bills/history?tenant_id={tenant_b_id}"),
                (
                    "manager",
                    f"/api/v1/reports/revenue?from={today_str}&to={today_str}&tenant_id={tenant_b_id}",
                ),
                ("manager", f"/api/v1/audit-logs?tenant_id={tenant_b_id}&limit=50"),
            )
            for role, path in spoofed_reads:
                res = await client.get(
                    f"{live_tls_base_url}{path}",
                    headers=spoofed_tenant_headers(a_tok[role], tenant_b_id),
                )
                assert res.status_code == 200, f"{path} returned {res.status_code}: {res.text}"
                assert_no_foreign_tenant_markers(
                    res.json(),
                    foreign_markers=b_markers,
                    context=f"live {path}",
                )

            # Live cross-tenant resource mutations/lookups must fail with 404.
            assert (
                await client.patch(
                    f"{live_tls_base_url}/api/v1/menu/{b_item['id']}",
                    headers=spoofed_tenant_headers(a_tok["manager"], tenant_b_id),
                    json={"price": "1.00"},
                )
            ).status_code == 404
            assert (
                await client.patch(
                    f"{live_tls_base_url}/api/v1/tables/{b_table['id']}",
                    headers=spoofed_tenant_headers(a_tok["manager"], tenant_b_id),
                    json={"status": "occupied"},
                )
            ).status_code == 404
            assert (
                await client.get(
                    f"{live_tls_base_url}/api/v1/tables/{b_table['id']}/qr-token",
                    headers=spoofed_tenant_headers(a_tok["manager"], tenant_b_id),
                )
            ).status_code == 404
            assert (
                await client.get(
                    f"{live_tls_base_url}/api/v1/bills/table/{b_table['id']}",
                    headers=spoofed_tenant_headers(a_tok["cashier"], tenant_b_id),
                )
            ).status_code == 404
            assert (
                await client.post(
                    f"{live_tls_base_url}/api/v1/orders",
                    headers={
                        **spoofed_tenant_headers(a_tok["waiter"], tenant_b_id),
                        "Idempotency-Key": str(uuid4()),
                    },
                    json={
                        "table_id": str(b_table["id"]),
                        "items": [{"menu_item_id": str(a_item["id"]), "quantity": 1}],
                    },
                )
            ).status_code == 404
            assert (
                await client.post(
                    f"{live_tls_base_url}/api/v1/orders",
                    headers={
                        **spoofed_tenant_headers(a_tok["waiter"], tenant_b_id),
                        "Idempotency-Key": str(uuid4()),
                    },
                    json={
                        "table_id": str(a_table["id"]),
                        "items": [{"menu_item_id": str(b_item["id"]), "quantity": 1}],
                    },
                )
            ).status_code == 404

            a_qr_tok = (
                await client.get(
                    f"{live_tls_base_url}/api/v1/tables/{a_table['id']}/qr-token",
                    headers={"Authorization": f"Bearer {a_tok['manager']}"},
                )
            ).json()["qr_token"]
            assert (
                await client.get(
                    f"{live_tls_base_url}/api/v1/qr/{a_qr_tok}/orders/{uuid4()}",
                )
            ).status_code == 404

            # Tampered & alg=none JWTs rejected with 401 over live Nginx TLS.
            tampered_live = build_tampered_tenant_jwt(a_tok["manager"], tenant_b_id)
            alg_none_live = build_alg_none_jwt(
                UUID(str(a_logins["manager"]["user"]["id"])),
                UUID(tenant_b_id),
            )
            for bad_tok in (tampered_live, alg_none_live):
                for path in ("/api/v1/menu", "/api/v1/bills/active"):
                    bad_res = await client.get(
                        f"{live_tls_base_url}{path}",
                        headers={"Authorization": f"Bearer {bad_tok}"},
                    )
                    assert bad_res.status_code == 401

            # Dedicated login pair for cross-tenant logout check (keeps primary tokens intact).
            throwaway_a = await _login_live_staff(
                client,
                live_tls_base_url,
                tenant_slug="bistro-istanbul",
                email="waiter@bistro.local",
            )
            throwaway_b = await _login_live_staff(
                client,
                live_tls_base_url,
                tenant_slug="aegean-kitchen",
                email="waiter@aegean.local",
            )
            assert (
                await client.post(
                    f"{live_tls_base_url}/api/v1/auth/logout",
                    headers={"Authorization": f"Bearer {throwaway_a['access_token']}"},
                    json={"refresh_token": throwaway_b["refresh_token"]},
                )
            ).status_code == 204
            assert (
                await client.post(
                    f"{live_tls_base_url}/api/v1/auth/refresh",
                    json={"refresh_token": throwaway_b["refresh_token"]},
                )
            ).status_code == 200

            # Live TLS 1.3 WebSocket penetration across all 4 roles for both tenants.
            ws_a_mgr = await _open_live_ws(
                wss_base,
                token=a_tok["manager"],
                channels="kds,tables",
                ssl_ctx=ssl_ctx,
                expected_tenant_id=tenant_a_id,
                spoof_tenant_id=tenant_b_id,
            )
            ws_a_chef = await _open_live_ws(
                wss_base,
                token=a_tok["chef"],
                channels="kds",
                ssl_ctx=ssl_ctx,
                expected_tenant_id=tenant_a_id,
                spoof_tenant_id=tenant_b_id,
            )
            ws_a_waiter = await _open_live_ws(
                wss_base,
                token=a_tok["waiter"],
                channels="kds,tables",
                ssl_ctx=ssl_ctx,
                expected_tenant_id=tenant_a_id,
                spoof_tenant_id=tenant_b_id,
            )
            ws_a_cashier = await _open_live_ws(
                wss_base,
                token=a_tok["cashier"],
                channels="kds,tables",
                ssl_ctx=ssl_ctx,
                expected_tenant_id=tenant_a_id,
                spoof_tenant_id=tenant_b_id,
            )

            ws_b_mgr = await _open_live_ws(
                wss_base,
                token=b_tok["manager"],
                channels="kds,tables",
                ssl_ctx=ssl_ctx,
                expected_tenant_id=tenant_b_id,
                spoof_tenant_id=tenant_a_id,
            )
            ws_b_chef = await _open_live_ws(
                wss_base,
                token=b_tok["chef"],
                channels="kds",
                ssl_ctx=ssl_ctx,
                expected_tenant_id=tenant_b_id,
                spoof_tenant_id=tenant_a_id,
            )
            ws_b_waiter = await _open_live_ws(
                wss_base,
                token=b_tok["waiter"],
                channels="kds,tables",
                ssl_ctx=ssl_ctx,
                expected_tenant_id=tenant_b_id,
                spoof_tenant_id=tenant_a_id,
            )
            ws_b_cashier = await _open_live_ws(
                wss_base,
                token=b_tok["cashier"],
                channels="kds,tables",
                ssl_ctx=ssl_ctx,
                expected_tenant_id=tenant_b_id,
                spoof_tenant_id=tenant_a_id,
            )

            all_sockets = (
                ws_a_mgr,
                ws_a_chef,
                ws_a_waiter,
                ws_a_cashier,
                ws_b_mgr,
                ws_b_chef,
                ws_b_waiter,
                ws_b_cashier,
            )
            created_order_id: str | None = None
            try:
                # 1. Live stock mutation in Tenant A (< 1s NFR-1 delivery, 0 events on Tenant B).
                t0 = time.perf_counter()
                stock_patch = await client.patch(
                    f"{live_tls_base_url}/api/v1/menu/{a_item['id']}/stock",
                    headers={"Authorization": f"Bearer {a_tok['manager']}"},
                    json={"stock_qty": max(original_a_stock, 3), "reason": "Day 13 WS test"},
                )
                assert stock_patch.status_code == 200

                a_stock_events = await _collect_matching_ws_events(
                    ws_a_waiter,
                    predicate=lambda ev: (
                        ev.get("event") == "stock_updated"
                        and ev.get("menu_item_id") == str(a_item["id"])
                    ),
                    wait_seconds=1.0,
                )
                assert time.perf_counter() - t0 < 1.0
                assert len(a_stock_events) == 1
                assert a_stock_events[0]["tenant_id"] == tenant_a_id

                await asyncio.gather(
                    _assert_live_ws_silent(ws_b_mgr),
                    _assert_live_ws_silent(ws_b_chef),
                    _assert_live_ws_silent(ws_b_waiter),
                    _assert_live_ws_silent(ws_b_cashier),
                )

                # 2. Live order create + immediate cancel in Tenant A (0 events on Tenant B).
                t1 = time.perf_counter()
                order_post = await client.post(
                    f"{live_tls_base_url}/api/v1/orders",
                    headers={
                        "Authorization": f"Bearer {a_tok['waiter']}",
                        "Idempotency-Key": str(uuid4()),
                    },
                    json={
                        "table_id": str(a_table["id"]),
                        "items": [{"menu_item_id": str(a_item["id"]), "quantity": 1}],
                    },
                )
                assert order_post.status_code == 201
                created_order_id = str(order_post.json()["order_id"])

                a_chef_new = await _collect_matching_ws_events(
                    ws_a_chef,
                    predicate=lambda ev: (
                        ev.get("event") == "new_order"
                        and ev.get("order_id") == created_order_id
                    ),
                    wait_seconds=1.0,
                )
                assert time.perf_counter() - t1 < 1.0
                assert len(a_chef_new) == 1
                assert a_chef_new[0]["tenant_id"] == tenant_a_id

                cancel_patch = await client.patch(
                    f"{live_tls_base_url}/api/v1/orders/{created_order_id}/cancel",
                    headers={"Authorization": f"Bearer {a_tok['waiter']}"},
                    json={"reason": "Day 13 live penetration cleanup"},
                )
                assert cancel_patch.status_code == 200
                created_order_id = None

                await asyncio.gather(
                    _assert_live_ws_silent(ws_b_mgr),
                    _assert_live_ws_silent(ws_b_chef),
                    _assert_live_ws_silent(ws_b_waiter),
                    _assert_live_ws_silent(ws_b_cashier),
                )

                # Drain legitimate Tenant A events emitted by steps 1-2 before step 3 check.
                drained_deadline = time.perf_counter() + 0.3
                while time.perf_counter() < drained_deadline:
                    try:
                        raw_drained = await asyncio.wait_for(ws_a_mgr.recv(), timeout=0.1)
                    except TimeoutError:
                        break
                    ev_drained = json.loads(raw_drained)
                    if ev_drained.get("type") != "pong":
                        assert ev_drained.get("tenant_id") == tenant_a_id

                # 3. Spoofed Pub/Sub injection: foreign tenant_id on Tenant A's Redis channel
                #    must be dropped by TenantRoomHub and reach ZERO sockets in either tenant.
                await publish_event(
                    redis_client,
                    kds_channel(tenant_a_id),
                    {
                        "event": "new_order",
                        "tenant_id": tenant_b_id,
                        "order_id": str(uuid4()),
                        "table_id": str(b_table["id"]),
                        "table_number": b_table["table_number"],
                        "table_name": b_table["name"],
                        "source": "waiter",
                        "status": "pending",
                        "items": [],
                        "created_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    },
                )
                await publish_event(
                    redis_client,
                    tables_channel(tenant_a_id),
                    {
                        "event": "table_status_changed",
                        "tenant_id": tenant_b_id,
                        "table_id": str(b_table["id"]),
                        "table_number": b_table["table_number"],
                        "status": "occupied",
                        "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    },
                )
                await asyncio.gather(
                    _assert_live_ws_silent(ws_a_mgr, silence_window=0.35),
                    _assert_live_ws_silent(ws_b_mgr, silence_window=0.35),
                )
            finally:
                if created_order_id is not None:
                    await client.patch(
                        f"{live_tls_base_url}/api/v1/orders/{created_order_id}/cancel",
                        headers={"Authorization": f"Bearer {a_tok['manager']}"},
                        json={"reason": "Day 13 penetration finally cleanup"},
                    )
                await client.patch(
                    f"{live_tls_base_url}/api/v1/menu/{a_item['id']}/stock",
                    headers={"Authorization": f"Bearer {a_tok['manager']}"},
                    json={"stock_qty": original_a_stock, "reason": "Restore Day 13 stock"},
                )
                await asyncio.gather(
                    *(sock.close() for sock in all_sockets),
                    return_exceptions=True,
                )
    finally:
        await close_redis(redis_client)
