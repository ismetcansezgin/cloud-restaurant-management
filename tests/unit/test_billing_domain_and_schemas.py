"""Unit tests for Day 07 billing-reports-service domain math and Pydantic DTOs."""

from __future__ import annotations

import importlib
import sys
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from uuid import uuid4

import pytest

from shared.models import OrderSource, OrderStatus, PaymentMethod, TableStatus

ROOT_DIR = Path(__file__).resolve().parents[2]
BILLING_DIR = ROOT_DIR / "services" / "billing-reports-service"


def _load_billing_domain_and_schemas() -> tuple[ModuleType, ModuleType]:
    for name in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
        sys.modules.pop(name, None)
    sys.path.insert(0, str(BILLING_DIR))
    try:
        domain_mod = importlib.import_module("app.domain")
        schemas_mod = importlib.import_module("app.schemas")
        return domain_mod, schemas_mod
    finally:
        if sys.path and sys.path[0] == str(BILLING_DIR):
            sys.path.pop(0)


def test_monetary_quantization_rounding_and_validation() -> None:
    domain, _ = _load_billing_domain_and_schemas()

    assert domain.format_money(Decimal("450")) == "450.00"
    assert domain.format_money(Decimal("-0.000")) == "0.00"
    # ROUND_HALF_UP boundary checks
    assert domain.format_money(Decimal("10.005")) == "10.01"
    assert domain.format_money(Decimal("10.004")) == "10.00"

    assert domain.format_tax_rate(Decimal("0.1000")) == "0.10"
    assert domain.format_tax_rate(Decimal("0")) == "0.00"
    assert domain.format_tax_rate(Decimal("0.0825")) == "0.0825"
    assert domain.format_tax_rate(Decimal("0.1800")) == "0.18"

    totals = domain.calculate_tax_totals(Decimal("33.35"), Decimal("0.10"), "try")
    assert totals.subtotal == Decimal("33.35")
    assert totals.tax_rate == Decimal("0.1000")
    assert totals.tax_amount == Decimal("3.34")
    assert totals.grand_total == Decimal("36.69")
    assert totals.currency == "TRY"
    assert totals.grand_total == totals.subtotal + totals.tax_amount

    # Rejects floats, bools, NaN, out-of-range tax rates, negative subtotals, invalid currency
    with pytest.raises(domain.BillingDomainError):
        domain.quantize_money(12.34)
    with pytest.raises(domain.BillingDomainError):
        domain.quantize_money(True)
    with pytest.raises(domain.BillingDomainError):
        domain.quantize_money(Decimal("NaN"))
    with pytest.raises(domain.BillingDomainError):
        domain.calculate_tax_totals(Decimal("-1.00"), Decimal("0.10"))
    with pytest.raises(domain.BillingDomainError):
        domain.calculate_tax_totals(Decimal("100.00"), Decimal("1.05"))
    with pytest.raises(domain.BillingDomainError):
        domain.calculate_tax_totals(Decimal("100.00"), Decimal("-0.01"))
    with pytest.raises(domain.BillingDomainError):
        domain.calculate_tax_totals(Decimal("100.00"), Decimal("0.10"), "TL")


def test_aggregate_bill_items_combines_duplicates_and_preserves_price_changes() -> None:
    domain, _ = _load_billing_domain_and_schemas()
    kebap_id = uuid4()
    ayran_id = uuid4()

    items = [
        domain.OrderItemInput(
            menu_item_id=kebap_id,
            name="Adana Kebap",
            quantity=2,
            unit_price=Decimal("180.00"),
            line_total=Decimal("360.00"),
        ),
        domain.OrderItemInput(
            menu_item_id=ayran_id,
            name="Ayran",
            quantity=1,
            unit_price=Decimal("30.00"),
        ),
        # Second order for same Ayran at same unit price -> merged
        domain.OrderItemInput(
            menu_item_id=ayran_id,
            name="Ayran",
            quantity=2,
            unit_price=Decimal("30.00"),
            line_total=Decimal("60.00"),
        ),
        # Menu price updated mid-service -> preserved as distinct receipt line
        domain.OrderItemInput(
            menu_item_id=kebap_id,
            name="Adana Kebap",
            quantity=1,
            unit_price=Decimal("200.00"),
            line_total=Decimal("200.00"),
        ),
    ]

    aggregated = domain.aggregate_bill_items(items)
    assert len(aggregated) == 3

    assert aggregated[0].name == "Adana Kebap"
    assert aggregated[0].unit_price == Decimal("180.00")
    assert aggregated[0].quantity == 2
    assert aggregated[0].line_total == Decimal("360.00")

    assert aggregated[1].name == "Adana Kebap"
    assert aggregated[1].unit_price == Decimal("200.00")
    assert aggregated[1].quantity == 1
    assert aggregated[1].line_total == Decimal("200.00")

    assert aggregated[2].name == "Ayran"
    assert aggregated[2].quantity == 3
    assert aggregated[2].line_total == Decimal("90.00")

    # Rejects invalid quantities or mismatched line_total
    with pytest.raises(domain.BillingDomainError):
        domain.aggregate_bill_items(
            [
                domain.OrderItemInput(
                    menu_item_id=ayran_id,
                    name="Ayran",
                    quantity=0,
                    unit_price=Decimal("30.00"),
                )
            ]
        )
    with pytest.raises(domain.BillingDomainError):
        domain.aggregate_bill_items(
            [
                domain.OrderItemInput(
                    menu_item_id=ayran_id,
                    name="Ayran",
                    quantity=2,
                    unit_price=Decimal("30.00"),
                    line_total=Decimal("55.00"),
                )
            ]
        )


def test_calculate_table_bill_excludes_cancelled_paid_and_enforces_scenario2_rules() -> None:
    domain, schemas = _load_billing_domain_and_schemas()
    table_id = uuid4()
    kebap_id = uuid4()
    ayran_id = uuid4()

    t1 = datetime(2026, 12, 14, 18, 5, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 14, 18, 12, 0, tzinfo=UTC)
    t3 = datetime(2026, 12, 14, 18, 15, 0, tzinfo=UTC)

    ready_order = domain.OrderSnapshot(
        order_id=uuid4(),
        source=OrderSource.QR,
        status=OrderStatus.READY,
        created_at=t1,
        items=(
            domain.OrderItemInput(kebap_id, "Adana Kebap", 2, Decimal("180.00")),
            domain.OrderItemInput(ayran_id, "Ayran", 2, Decimal("30.00")),
        ),
    )
    delivered_order = domain.OrderSnapshot(
        order_id=uuid4(),
        source=OrderSource.WAITER,
        status=OrderStatus.DELIVERED,
        created_at=t3,
        items=(domain.OrderItemInput(ayran_id, "Ayran", 1, Decimal("30.00")),),
    )
    cancelled_order = domain.OrderSnapshot(
        order_id=uuid4(),
        source=OrderSource.QR,
        status=OrderStatus.CANCELLED,
        created_at=t2,
        items=(domain.OrderItemInput(kebap_id, "Adana Kebap", 5, Decimal("180.00")),),
    )
    paid_order = domain.OrderSnapshot(
        order_id=uuid4(),
        source=OrderSource.WAITER,
        status=OrderStatus.PAID,
        created_at=t1,
        items=(domain.OrderItemInput(kebap_id, "Adana Kebap", 1, Decimal("180.00")),),
    )

    # All active unpaid orders are ready/delivered -> closable
    calc_ready = domain.calculate_table_bill(
        [delivered_order, cancelled_order, paid_order, ready_order],
        tax_rate=Decimal("0.10"),
        currency="TRY",
    )
    assert calc_ready.can_close is True
    assert calc_ready.open_order_count == 2
    assert calc_ready.unready_order_count == 0
    assert calc_ready.blocking_orders == ()
    assert calc_ready.totals.subtotal == Decimal("450.00")
    assert calc_ready.totals.tax_amount == Decimal("45.00")
    assert calc_ready.totals.grand_total == Decimal("495.00")
    assert calc_ready.last_order_at == t3
    domain.assert_bill_closable(calc_ready)

    preview_dto = schemas.to_table_bill_preview_response(
        table_id=table_id,
        table_number=5,
        table_name="Table 5",
        table_status=TableStatus.OCCUPIED,
        calculation=calc_ready,
    )
    assert preview_dto.can_close is True
    assert preview_dto.subtotal == "450.00"
    assert preview_dto.tax_rate == "0.10"
    assert preview_dto.tax_amount == "45.00"
    assert preview_dto.grand_total == "495.00"
    assert [item.name for item in preview_dto.items] == ["Adana Kebap", "Ayran"]
    assert preview_dto.items[1].quantity == 3

    summary_dto = schemas.to_active_table_bill_summary(
        table_id=table_id,
        table_number=5,
        table_name="Table 5",
        table_status=TableStatus.OCCUPIED,
        calculation=calc_ready,
    )
    assert summary_dto.open_order_count == 2
    assert summary_dto.grand_total == "495.00"
    assert summary_dto.last_order_at == "2026-12-14T18:15:00Z"

    # Scenario 2 Alt Flow A: preparing order blocks checkout
    preparing_order = domain.OrderSnapshot(
        order_id=uuid4(),
        source=OrderSource.QR,
        status=OrderStatus.PREPARING,
        created_at=t2,
        items=(domain.OrderItemInput(ayran_id, "Ayran", 1, Decimal("30.00")),),
    )
    calc_blocked = domain.calculate_table_bill(
        [ready_order, preparing_order],
        tax_rate=Decimal("0.10"),
        currency="TRY",
    )
    assert calc_blocked.can_close is False
    assert calc_blocked.unready_order_count == 1
    assert len(calc_blocked.blocking_orders) == 1
    assert calc_blocked.blocking_orders[0].order_id == preparing_order.order_id

    with pytest.raises(domain.UnreadyOrdersBlockingCloseError) as exc_info:
        domain.assert_bill_closable(calc_blocked)

    err_dto = schemas.to_unready_orders_error_response(exc_info.value.blocking_orders)
    assert err_dto.blocking_order_ids == [preparing_order.order_id]
    assert err_dto.blocking_orders[0].status == "preparing"
    assert err_dto.blocking_orders[0].created_at == "2026-12-14T18:12:00Z"

    # No open unpaid orders -> raises NoOpenOrdersError
    calc_empty = domain.calculate_table_bill([cancelled_order, paid_order])
    assert calc_empty.can_close is False
    assert calc_empty.open_order_count == 0
    assert calc_empty.totals.grand_total == Decimal("0.00")
    with pytest.raises(domain.NoOpenOrdersError):
        domain.assert_bill_closable(calc_empty)


def test_closed_bill_reconstruction_and_zero_filled_revenue_report() -> None:
    domain, schemas = _load_billing_domain_and_schemas()
    kebap_id = uuid4()
    ayran_id = uuid4()
    tenant_id = uuid4()
    table_id = uuid4()
    cashier_id = uuid4()
    bill_id = uuid4()

    paid_order = domain.OrderSnapshot(
        order_id=uuid4(),
        source=OrderSource.WAITER,
        status=OrderStatus.PAID,
        created_at=datetime(2026, 12, 14, 18, 0, tzinfo=UTC),
        items=(
            domain.OrderItemInput(kebap_id, "Adana Kebap", 2, Decimal("180.00")),
            domain.OrderItemInput(ayran_id, "Ayran", 3, Decimal("30.00")),
        ),
    )
    items, totals, order_ids = domain.calculate_closed_bill_items(
        [paid_order],
        tax_rate=Decimal("0.10"),
        currency="TRY",
    )
    closed_dto = schemas.to_closed_bill_response(
        bill_id=bill_id,
        tenant_id=tenant_id,
        table_id=table_id,
        table_number=5,
        table_name="Table 5",
        cashier_user_id=cashier_id,
        payment_method=PaymentMethod.CARD,
        items=items,
        totals=totals,
        closed_order_ids=order_ids,
        closed_at=datetime(2026, 12, 14, 18, 30, tzinfo=UTC),
    )
    assert closed_dto.grand_total == "495.00"
    assert closed_dto.closed_order_ids == [paid_order.order_id]
    assert closed_dto.closed_at == "2026-12-14T18:30:00Z"

    # Revenue report across Dec 12..Dec 14 with Dec 13 having zero bills (must be zero-filled)
    bills = [
        domain.ClosedBillRecord(
            bill_id=uuid4(),
            payment_method=PaymentMethod.CASH,
            subtotal=Decimal("200.00"),
            tax_amount=Decimal("20.00"),
            grand_total=Decimal("220.00"),
            closed_at=datetime(2026, 12, 12, 14, 0, tzinfo=UTC),
        ),
        domain.ClosedBillRecord(
            bill_id=bill_id,
            payment_method=PaymentMethod.CARD,
            subtotal=Decimal("450.00"),
            tax_amount=Decimal("45.00"),
            grand_total=Decimal("495.00"),
            closed_at=datetime(2026, 12, 14, 18, 30, tzinfo=UTC),
        ),
        # Outside window -> ignored
        domain.ClosedBillRecord(
            bill_id=uuid4(),
            payment_method=PaymentMethod.CARD,
            subtotal=Decimal("100.00"),
            tax_amount=Decimal("10.00"),
            grand_total=Decimal("110.00"),
            closed_at=datetime(2026, 12, 15, 0, 1, tzinfo=UTC),
        ),
    ]
    sold_items = [
        domain.SoldItemRecord(kebap_id, "Adana Kebap", 2, Decimal("360.00")),
        domain.SoldItemRecord(ayran_id, "Ayran", 3, Decimal("90.00")),
        domain.SoldItemRecord(kebap_id, "Adana Kebap", 1, Decimal("180.00")),
    ]

    report_calc = domain.calculate_revenue_report(
        bills,
        sold_items,
        date_from=date(2026, 12, 12),
        date_to=date(2026, 12, 14),
        currency="TRY",
    )
    report_dto = schemas.to_revenue_report_response(report_calc)
    dumped = report_dto.model_dump(by_alias=True)

    assert dumped["from"] == "2026-12-12"
    assert dumped["to"] == "2026-12-14"
    assert dumped["currency"] == "TRY"
    assert dumped["summary"] == {
        "total_revenue": "715.00",
        "total_subtotal": "650.00",
        "total_tax": "65.00",
        "closed_bill_count": 2,
        "average_bill_value": "357.50",
        "payment_breakdown": {"cash": "220.00", "card": "495.00"},
    }
    assert dumped["daily_series"] == [
        {"date": "2026-12-12", "revenue": "220.00", "bill_count": 1},
        {"date": "2026-12-13", "revenue": "0.00", "bill_count": 0},
        {"date": "2026-12-14", "revenue": "495.00", "bill_count": 1},
    ]
    # Tied on quantity (3 vs 3), Adana Kebap wins on higher total_revenue
    assert dumped["top_items"][0]["name"] == "Adana Kebap"
    assert dumped["top_items"][0]["quantity_sold"] == 3
    assert dumped["top_items"][0]["total_revenue"] == "540.00"
    assert dumped["top_items"][1]["name"] == "Ayran"

    # Empty period yields zero-filled series and average_bill_value == "0.00"
    empty_report = domain.calculate_revenue_report(
        [],
        [],
        date_from=date(2026, 12, 1),
        date_to=date(2026, 12, 2),
    )
    assert empty_report.closed_bill_count == 0
    assert empty_report.average_bill_value == Decimal("0.00")
    assert len(empty_report.daily_series) == 2

    # Invalid date range raises InvalidDateRangeError
    with pytest.raises(domain.InvalidDateRangeError):
        domain.calculate_revenue_report(
            [],
            [],
            date_from=date(2026, 12, 15),
            date_to=date(2026, 12, 10),
        )
