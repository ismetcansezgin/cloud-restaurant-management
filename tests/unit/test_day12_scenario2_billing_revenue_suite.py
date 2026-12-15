"""Offline unit tests for Day 12 Scenario 2 (close bill) and FR-9 revenue consistency."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Annotated
from uuid import UUID, uuid4

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis
from tests.integration.test_concurrent_stock_and_rls import load_service_modules
from tests.integration.test_scenario2_billing_and_revenue_day12 import (
    assert_revenue_report_matches_closed_bills,
    has_bill_detail_and_history_routes,
    has_close_bill_route,
    has_revenue_report_route,
    load_billing_domain_and_schemas,
)

from shared.auth import CurrentUser, require_cashier, require_manager
from shared.config import BaseServiceSettings
from shared.models import OrderSource, OrderStatus, PaymentMethod, TableStatus, UserRole
from shared.security import create_access_token


def test_load_order_menu_and_billing_apps_coexist_and_detect_day12_routes(
    fake_redis: InMemoryRedis,
) -> None:
    menu_settings_cls, create_menu_app = load_service_modules(
        "menu-stock-service",
        "MenuStockServiceSettings",
    )
    order_settings_cls, create_order_app = load_service_modules(
        "order-service",
        "OrderServiceSettings",
    )
    billing_settings_cls, create_billing_app = load_service_modules(
        "billing-reports-service",
        "BillingReportsServiceSettings",
    )

    menu_app = create_menu_app(
        menu_settings_cls(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET),
        redis_client=fake_redis,
    )
    order_app = create_order_app(
        order_settings_cls(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET),
        redis_client=fake_redis,
    )
    billing_app = create_billing_app(
        billing_settings_cls(jwt_secret_key=TEST_JWT_SECRET),
        redis_client=fake_redis,
    )

    menu_paths = set(menu_app.openapi().get("paths", {}).keys())
    order_paths = set(order_app.openapi().get("paths", {}).keys())
    billing_paths = set(billing_app.openapi().get("paths", {}).keys())

    assert "/api/v1/audit-logs" in menu_paths
    assert "/api/v1/orders/kds" in order_paths
    assert "/api/v1/bills/active" in billing_paths
    assert "/api/v1/bills/table/{table_id}" in billing_paths
    assert "/api/v1/bills/healthz" in billing_paths

    assert isinstance(has_close_bill_route(billing_app), bool)
    assert isinstance(has_revenue_report_route(billing_app), bool)
    assert isinstance(has_bill_detail_and_history_routes(billing_app), bool)

    empty_mock = FastAPI()
    assert has_close_bill_route(empty_mock) is False
    assert has_revenue_report_route(empty_mock) is False
    assert has_bill_detail_and_history_routes(empty_mock) is False

    mounted_mock = FastAPI()

    @mounted_mock.post("/api/v1/bills/close")
    async def _mock_close() -> dict[str, str]:
        return {}

    @mounted_mock.get("/api/v1/reports/revenue")
    async def _mock_revenue() -> dict[str, str]:
        return {}

    @mounted_mock.get("/api/v1/bills/{bill_id}")
    async def _mock_detail() -> dict[str, str]:
        return {}

    @mounted_mock.get("/api/v1/bills/history")
    async def _mock_history() -> dict[str, str]:
        return {}

    assert has_close_bill_route(mounted_mock) is True
    assert has_revenue_report_route(mounted_mock) is True
    assert has_bill_detail_and_history_routes(mounted_mock) is True


def test_scenario2_main_flow_domain_and_receipt_parity() -> None:
    domain, schemas = load_billing_domain_and_schemas()

    tenant_id = uuid4()
    table_id = uuid4()
    cashier_id = uuid4()
    bill_id = uuid4()
    item_1_id = uuid4()
    item_2_id = uuid4()
    now = datetime(2026, 12, 14, 18, 0, tzinfo=UTC)

    o_waiter = domain.OrderSnapshot(
        order_id=uuid4(),
        source=OrderSource.WAITER,
        status=OrderStatus.READY,
        created_at=now,
        items=(
            domain.OrderItemInput(
                menu_item_id=item_1_id,
                name="Adana Kebap",
                quantity=1,
                unit_price=Decimal("33.35"),
            ),
            domain.OrderItemInput(
                menu_item_id=item_2_id,
                name="Ayran",
                quantity=2,
                unit_price=Decimal("19.99"),
            ),
        ),
    )
    o_qr = domain.OrderSnapshot(
        order_id=uuid4(),
        source=OrderSource.QR,
        status=OrderStatus.DELIVERED,
        created_at=now + timedelta(minutes=3),
        items=(
            domain.OrderItemInput(
                menu_item_id=item_1_id,
                name="Adana Kebap",
                quantity=1,
                unit_price=Decimal("33.35"),
            ),
        ),
    )
    o_cancelled = domain.OrderSnapshot(
        order_id=uuid4(),
        source=OrderSource.WAITER,
        status=OrderStatus.CANCELLED,
        created_at=now + timedelta(minutes=4),
        items=(
            domain.OrderItemInput(
                menu_item_id=item_2_id,
                name="Ayran",
                quantity=5,
                unit_price=Decimal("19.99"),
            ),
        ),
    )
    o_paid = domain.OrderSnapshot(
        order_id=uuid4(),
        source=OrderSource.WAITER,
        status=OrderStatus.PAID,
        created_at=now - timedelta(hours=2),
        items=(
            domain.OrderItemInput(
                menu_item_id=item_1_id,
                name="Adana Kebap",
                quantity=3,
                unit_price=Decimal("33.35"),
            ),
        ),
    )

    calc = domain.calculate_table_bill(
        [o_waiter, o_qr, o_cancelled, o_paid],
        tax_rate=Decimal("0.10"),
        currency="TRY",
    )
    assert calc.can_close is True
    assert calc.open_order_count == 2
    assert calc.unready_order_count == 0
    assert calc.closable_order_ids == (o_waiter.order_id, o_qr.order_id)
    assert calc.totals.subtotal == Decimal("106.68")
    assert calc.totals.tax_amount == Decimal("10.67")
    assert calc.totals.grand_total == Decimal("117.35")

    domain.assert_bill_closable(calc)

    preview = schemas.to_table_bill_preview_response(
        table_id=table_id,
        table_number=5,
        table_name="Table 5",
        table_status=TableStatus.OCCUPIED,
        calculation=calc,
    )
    receipt = schemas.to_closed_bill_response(
        bill_id=bill_id,
        tenant_id=tenant_id,
        table_id=table_id,
        table_number=5,
        table_name="Table 5",
        cashier_user_id=cashier_id,
        payment_method=PaymentMethod.CARD,
        items=calc.items,
        totals=calc.totals,
        closed_order_ids=calc.closable_order_ids,
        closed_at=now + timedelta(minutes=20),
    )

    assert preview.can_close is True
    assert preview.subtotal == receipt.subtotal == "106.68"
    assert preview.tax_amount == receipt.tax_amount == "10.67"
    assert preview.grand_total == receipt.grand_total == "117.35"
    assert preview.items == receipt.items
    assert receipt.closed_order_ids == [o_waiter.order_id, o_qr.order_id]


def test_scenario2_alt_flow_a_blocking_orders_and_empty_table_contract() -> None:
    domain, schemas = load_billing_domain_and_schemas()
    now = datetime(2026, 12, 14, 18, 12, tzinfo=UTC)

    pending_order = domain.OrderSnapshot(
        order_id=uuid4(),
        source=OrderSource.QR,
        status=OrderStatus.PENDING,
        created_at=now,
        items=(
            domain.OrderItemInput(
                menu_item_id=uuid4(),
                name="Mercimek Corbasi",
                quantity=1,
                unit_price=Decimal("70.00"),
            ),
        ),
    )
    preparing_order = domain.OrderSnapshot(
        order_id=uuid4(),
        source=OrderSource.WAITER,
        status=OrderStatus.PREPARING,
        created_at=now + timedelta(minutes=1),
        items=(
            domain.OrderItemInput(
                menu_item_id=uuid4(),
                name="Adana Kebap",
                quantity=1,
                unit_price=Decimal("180.00"),
            ),
        ),
    )
    ready_order = domain.OrderSnapshot(
        order_id=uuid4(),
        source=OrderSource.WAITER,
        status=OrderStatus.READY,
        created_at=now - timedelta(minutes=5),
        items=(
            domain.OrderItemInput(
                menu_item_id=uuid4(),
                name="Ayran",
                quantity=1,
                unit_price=Decimal("30.00"),
            ),
        ),
    )

    blocked_calc = domain.calculate_table_bill([ready_order, pending_order, preparing_order])
    assert blocked_calc.can_close is False
    assert blocked_calc.unready_order_count == 2

    with pytest.raises(domain.UnreadyOrdersBlockingCloseError) as exc_info:
        domain.assert_bill_closable(blocked_calc)

    assert str(exc_info.value) == (
        "Cannot close bill while table has orders not yet Ready or Delivered."
    )
    err_dto = schemas.to_unready_orders_error_response(exc_info.value.blocking_orders)
    assert err_dto.blocking_order_ids == [pending_order.order_id, preparing_order.order_id]
    assert [b.status for b in err_dto.blocking_orders] == ["pending", "preparing"]

    cancelled_only = domain.OrderSnapshot(
        order_id=uuid4(),
        source=OrderSource.WAITER,
        status=OrderStatus.CANCELLED,
        created_at=now,
    )
    empty_calc = domain.calculate_table_bill([cancelled_only])
    assert empty_calc.can_close is False
    with pytest.raises(domain.NoOpenOrdersError):
        domain.assert_bill_closable(empty_calc)


def test_scenario2_alt_flow_b_rbac_cashier_close_and_manager_revenue() -> None:
    settings = BaseServiceSettings(jwt_secret_key=TEST_JWT_SECRET)
    app = FastAPI()
    app.state.settings = settings

    @app.post("/close")
    async def _close(
        user: Annotated[CurrentUser, Depends(require_cashier)],
    ) -> dict[str, str]:
        return {"role": user.role.value}

    @app.get("/revenue")
    async def _revenue(
        user: Annotated[CurrentUser, Depends(require_manager)],
    ) -> dict[str, str]:
        return {"role": user.role.value}

    tenant_id = uuid4()
    tokens = {
        role: create_access_token(
            user_id=uuid4(),
            tenant_id=tenant_id,
            role=role,
            settings=settings,
        )
        for role in UserRole
    }

    with TestClient(app) as client:
        for role, token in tokens.items():
            headers = {"Authorization": f"Bearer {token}"}
            close_res = client.post("/close", headers=headers)
            if role == UserRole.CASHIER:
                assert close_res.status_code == 200
            else:
                assert close_res.status_code == 403
                assert "cashier" in close_res.json()["detail"].lower()

            rev_res = client.get("/revenue", headers=headers)
            if role == UserRole.MANAGER:
                assert rev_res.status_code == 200
            else:
                assert rev_res.status_code == 403


@pytest.mark.asyncio
async def test_concurrent_double_close_invariant_single_winner() -> None:
    domain, _ = load_billing_domain_and_schemas()
    row_lock = asyncio.Lock()
    table_orders = [
        domain.OrderSnapshot(
            order_id=uuid4(),
            source=OrderSource.WAITER,
            status=OrderStatus.READY,
            created_at=datetime(2026, 12, 14, 18, 0, tzinfo=UTC),
            items=(
                domain.OrderItemInput(
                    menu_item_id=uuid4(),
                    name="Adana Kebap",
                    quantity=2,
                    unit_price=Decimal("180.00"),
                ),
            ),
        )
    ]

    async def _attempt_close() -> str:
        async with row_lock:
            calc = domain.calculate_table_bill(table_orders)
            domain.assert_bill_closable(calc)
            # Mark orders paid inside lock so second caller observes zero open orders.
            table_orders[0] = domain.OrderSnapshot(
                order_id=table_orders[0].order_id,
                source=table_orders[0].source,
                status=OrderStatus.PAID,
                created_at=table_orders[0].created_at,
                items=table_orders[0].items,
            )
            return "closed"

    results = await asyncio.gather(_attempt_close(), _attempt_close(), return_exceptions=True)
    successes = [r for r in results if r == "closed"]
    failures = [r for r in results if isinstance(r, domain.NoOpenOrdersError)]
    assert len(successes) == 1
    assert len(failures) == 1


def test_revenue_consistency_verifier_exact_cents_zero_fill_and_drift_detection() -> None:
    domain, schemas = load_billing_domain_and_schemas()

    item_kebap = uuid4()
    item_ayran = uuid4()
    item_kunefe = uuid4()

    day_1 = date(2026, 12, 11)
    day_2 = date(2026, 12, 12)  # zero-filled gap day
    day_3 = date(2026, 12, 13)
    day_4 = date(2026, 12, 14)
    out_of_window = date(2026, 12, 15)

    def _build_closed_bill(
        *,
        day: date,
        method: PaymentMethod,
        tax_rate: Decimal,
        lines: list[tuple[UUID, str, int, Decimal]],
    ) -> tuple[object, list[object], dict[str, object]]:
        subtotal = sum((price * qty for _, _, qty, price in lines), start=Decimal("0.00"))
        totals = domain.calculate_tax_totals(subtotal, tax_rate=tax_rate, currency="TRY")
        bill_id = uuid4()
        closed_at = datetime(day.year, day.month, day.day, 19, 30, tzinfo=UTC)
        bill_rec = domain.ClosedBillRecord(
            bill_id=bill_id,
            payment_method=method,
            subtotal=totals.subtotal,
            tax_amount=totals.tax_amount,
            grand_total=totals.grand_total,
            closed_at=closed_at,
        )
        sold_recs = [
            domain.SoldItemRecord(
                menu_item_id=mid,
                name=name,
                quantity=qty,
                line_total=domain.quantize_money(price * qty),
            )
            for mid, name, qty, price in lines
        ]
        bill_dict: dict[str, object] = {
            "bill_id": str(bill_id),
            "payment_method": method.value,
            "subtotal": f"{totals.subtotal:.2f}",
            "tax_amount": f"{totals.tax_amount:.2f}",
            "grand_total": f"{totals.grand_total:.2f}",
            "closed_at": closed_at.isoformat().replace("+00:00", "Z"),
            "items": [
                {
                    "menu_item_id": str(mid),
                    "name": name,
                    "quantity": qty,
                    "line_total": f"{domain.quantize_money(price * qty):.2f}",
                }
                for mid, name, qty, price in lines
            ],
        }
        return bill_rec, sold_recs, bill_dict

    b1_rec, b1_items, b1_dict = _build_closed_bill(
        day=day_1,
        method=PaymentMethod.CARD,
        tax_rate=Decimal("0.10"),
        lines=[(item_kebap, "Adana Kebap", 1, Decimal("33.35"))],
    )
    b2_rec, b2_items, b2_dict = _build_closed_bill(
        day=day_3,
        method=PaymentMethod.CASH,
        tax_rate=Decimal("0.0825"),
        lines=[
            (item_kebap, "Adana Kebap", 2, Decimal("33.35")),
            (item_ayran, "Ayran", 3, Decimal("19.99")),
        ],
    )
    b3_rec, b3_items, b3_dict = _build_closed_bill(
        day=day_4,
        method=PaymentMethod.CARD,
        tax_rate=Decimal("0.10"),
        lines=[(item_kunefe, "Kunefe", 2, Decimal("95.55"))],
    )
    b_out_rec, _, b_out_dict = _build_closed_bill(
        day=out_of_window,
        method=PaymentMethod.CASH,
        tax_rate=Decimal("0.10"),
        lines=[(item_ayran, "Ayran", 5, Decimal("19.99"))],
    )

    calc = domain.calculate_revenue_report(
        [b1_rec, b2_rec, b3_rec, b_out_rec],
        [*b1_items, *b2_items, *b3_items],
        date_from=day_1,
        date_to=day_4,
        currency="TRY",
    )
    payload = schemas.to_revenue_report_response(calc).model_dump(by_alias=True)

    assert_revenue_report_matches_closed_bills(
        payload,
        [b1_dict, b2_dict, b3_dict, b_out_dict],
        expected_from=day_1,
        expected_to=day_4,
        expected_currency="TRY",
    )
    gap_point = next(p for p in payload["daily_series"] if p["date"] == day_2.isoformat())
    assert gap_point == {"date": "2026-12-12", "revenue": "0.00", "bill_count": 0}

    # Verify 0.01 cent drift detection on total_revenue, payment_breakdown.cash, and daily_series
    drifted_total_val = Decimal(payload["summary"]["total_revenue"]) + Decimal("0.01")
    drifted_total = {
        **payload,
        "summary": {
            **payload["summary"],
            "total_revenue": f"{drifted_total_val:.2f}",
        },
    }
    with pytest.raises(AssertionError):
        assert_revenue_report_matches_closed_bills(
            drifted_total,
            [b1_dict, b2_dict, b3_dict],
            expected_from=day_1,
            expected_to=day_4,
        )

    drifted_cash_val = Decimal(payload["summary"]["payment_breakdown"]["cash"]) + Decimal("0.01")
    drifted_cash = {
        **payload,
        "summary": {
            **payload["summary"],
            "payment_breakdown": {
                **payload["summary"]["payment_breakdown"],
                "cash": f"{drifted_cash_val:.2f}",
            },
        },
    }
    with pytest.raises(AssertionError):
        assert_revenue_report_matches_closed_bills(
            drifted_cash,
            [b1_dict, b2_dict, b3_dict],
            expected_from=day_1,
            expected_to=day_4,
        )

    drifted_series = {
        **payload,
        "daily_series": [
            {**point, "revenue": "0.01"} if point["date"] == day_2.isoformat() else point
            for point in payload["daily_series"]
        ],
    }
    with pytest.raises(AssertionError):
        assert_revenue_report_matches_closed_bills(
            drifted_series,
            [b1_dict, b2_dict, b3_dict],
            expected_from=day_1,
            expected_to=day_4,
        )
