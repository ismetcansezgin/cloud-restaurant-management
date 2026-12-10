"""Pydantic v2 request/response schemas and domain mappers for billing-reports-service.

Strictly aligned with `docs/api-contract.md` §6 and `frontend/src/types/api.ts`.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from shared.models import OrderSource, OrderStatus, PaymentMethod, TableStatus

from .domain import (
    BillCalculation,
    BillItemCalculation,
    BlockingOrderRecord,
    RevenueReportCalculation,
    TaxTotals,
    format_money,
    format_tax_rate,
    format_utc_iso,
)


class BlockingOrderOut(BaseModel):
    """Unready order preventing cashier bill closure (Scenario 2 Alt Flow A)."""

    order_id: UUID
    status: Literal["pending", "preparing"]
    created_at: str


class BillOrderSummaryOut(BaseModel):
    """Summary of an unpaid order included in a table's bill preview."""

    order_id: UUID
    source: OrderSource
    status: OrderStatus
    created_at: str


class BillLineItemOut(BaseModel):
    """Aggregated printable check line item (`bill_items` view)."""

    menu_item_id: UUID
    name: str
    quantity: int = Field(ge=1)
    unit_price: str
    line_total: str


class ActiveTableBillSummaryOut(BaseModel):
    """Summary row for an open table bill returned by `GET /api/v1/bills/active`."""

    table_id: UUID
    table_number: int = Field(ge=1)
    table_name: str
    table_status: TableStatus
    open_order_count: int = Field(ge=0)
    unready_order_count: int = Field(ge=0)
    can_close: bool
    subtotal: str
    tax_rate: str
    tax_amount: str
    grand_total: str
    currency: str
    last_order_at: str


class ActiveBillsResponse(BaseModel):
    """Response body for `GET /api/v1/bills/active`."""

    tables: list[ActiveTableBillSummaryOut]


class TableBillPreviewResponse(BaseModel):
    """Response body for `GET /api/v1/bills/table/{table_id}`."""

    table_id: UUID
    table_number: int = Field(ge=1)
    table_name: str
    table_status: TableStatus
    can_close: bool
    blocking_orders: list[BlockingOrderOut]
    orders: list[BillOrderSummaryOut]
    items: list[BillLineItemOut]
    subtotal: str
    tax_rate: str
    tax_amount: str
    grand_total: str
    currency: str


class CloseBillRequest(BaseModel):
    """Request payload for `POST /api/v1/bills/close`."""

    table_id: UUID
    payment_method: PaymentMethod


class ClosedBillResponse(BaseModel):
    """Printable receipt payload for `POST /api/v1/bills/close` & `GET /api/v1/bills/{bill_id}`."""

    bill_id: UUID
    tenant_id: UUID
    table_id: UUID
    table_number: int = Field(ge=1)
    table_name: str
    cashier_user_id: UUID
    payment_method: PaymentMethod
    items: list[BillLineItemOut]
    subtotal: str
    tax_rate: str
    tax_amount: str
    grand_total: str
    currency: str
    closed_order_ids: list[UUID]
    closed_at: str


class BillHistoryItemOut(BaseModel):
    """Compact closed check row returned by `GET /api/v1/bills/history`."""

    bill_id: UUID
    table_number: int = Field(ge=1)
    table_name: str
    payment_method: PaymentMethod
    subtotal: str
    tax_amount: str
    grand_total: str
    currency: str
    cashier_user_id: UUID
    closed_at: str


class BillHistoryResponse(BaseModel):
    """Paginated response body for `GET /api/v1/bills/history`."""

    total: int = Field(ge=0)
    items: list[BillHistoryItemOut]


class PaymentBreakdownOut(BaseModel):
    """Cash vs card revenue split in `GET /api/v1/reports/revenue`."""

    cash: str
    card: str


class RevenueSummaryOut(BaseModel):
    """Aggregate KPI summary for `GET /api/v1/reports/revenue`."""

    total_revenue: str
    total_subtotal: str
    total_tax: str
    closed_bill_count: int = Field(ge=0)
    average_bill_value: str
    payment_breakdown: PaymentBreakdownOut


class DailyRevenuePointOut(BaseModel):
    """Zero-filled daily revenue data point sorted ascending by UTC date."""

    date: str
    revenue: str
    bill_count: int = Field(ge=0)


class TopSellingItemOut(BaseModel):
    """Top-selling menu item entry for `GET /api/v1/reports/revenue`."""

    menu_item_id: UUID
    name: str
    quantity_sold: int = Field(ge=1)
    total_revenue: str


class RevenueReportResponse(BaseModel):
    """Response body for `GET /api/v1/reports/revenue` (`FR-9`)."""

    model_config = ConfigDict(populate_by_name=True)

    from_date: str = Field(alias="from", serialization_alias="from")
    to_date: str = Field(alias="to", serialization_alias="to")
    currency: str
    summary: RevenueSummaryOut
    daily_series: list[DailyRevenuePointOut]
    top_items: list[TopSellingItemOut]


class UnreadyOrdersErrorResponse(BaseModel):
    """Structured `409 Conflict` body for Scenario 2 Alt Flow A."""

    detail: str
    blocking_order_ids: list[UUID]
    blocking_orders: list[BlockingOrderOut]


def to_bill_line_item_out(item: BillItemCalculation) -> BillLineItemOut:
    """Serialize a domain `BillItemCalculation` to a contract-compliant DTO."""
    return BillLineItemOut(
        menu_item_id=item.menu_item_id,
        name=item.name,
        quantity=item.quantity,
        unit_price=format_money(item.unit_price),
        line_total=format_money(item.line_total),
    )


def to_blocking_order_out(record: BlockingOrderRecord) -> BlockingOrderOut:
    """Serialize a domain `BlockingOrderRecord` to a contract-compliant DTO."""
    status_value: Literal["pending", "preparing"] = (
        "pending" if record.status == OrderStatus.PENDING else "preparing"
    )
    return BlockingOrderOut(
        order_id=record.order_id,
        status=status_value,
        created_at=format_utc_iso(record.created_at),
    )


def to_unready_orders_error_response(
    blocking_orders: tuple[BlockingOrderRecord, ...],
    detail: str = "Cannot close bill while table has orders not yet Ready or Delivered.",
) -> UnreadyOrdersErrorResponse:
    """Build the exact `409 Conflict` payload specified in Scenario 2 Alt Flow A."""
    return UnreadyOrdersErrorResponse(
        detail=detail,
        blocking_order_ids=[record.order_id for record in blocking_orders],
        blocking_orders=[to_blocking_order_out(record) for record in blocking_orders],
    )


def to_table_bill_preview_response(
    *,
    table_id: UUID,
    table_number: int,
    table_name: str,
    table_status: TableStatus | str,
    calculation: BillCalculation,
) -> TableBillPreviewResponse:
    """Build `TableBillPreviewResponse` from a domain `BillCalculation`."""
    status_enum = (
        table_status if isinstance(table_status, TableStatus) else TableStatus(table_status)
    )
    return TableBillPreviewResponse(
        table_id=table_id,
        table_number=table_number,
        table_name=table_name,
        table_status=status_enum,
        can_close=calculation.can_close,
        blocking_orders=[to_blocking_order_out(b) for b in calculation.blocking_orders],
        orders=[
            BillOrderSummaryOut(
                order_id=order.order_id,
                source=order.source,
                status=order.status,
                created_at=format_utc_iso(order.created_at),
            )
            for order in calculation.orders
        ],
        items=[to_bill_line_item_out(item) for item in calculation.items],
        subtotal=format_money(calculation.totals.subtotal),
        tax_rate=format_tax_rate(calculation.totals.tax_rate),
        tax_amount=format_money(calculation.totals.tax_amount),
        grand_total=format_money(calculation.totals.grand_total),
        currency=calculation.totals.currency,
    )


def to_active_table_bill_summary(
    *,
    table_id: UUID,
    table_number: int,
    table_name: str,
    table_status: TableStatus | str,
    calculation: BillCalculation,
) -> ActiveTableBillSummaryOut:
    """Build `ActiveTableBillSummaryOut` from a non-empty domain `BillCalculation`."""
    if calculation.last_order_at is None:
        raise ValueError("Active table summary requires at least one open order.")
    status_enum = (
        table_status if isinstance(table_status, TableStatus) else TableStatus(table_status)
    )
    return ActiveTableBillSummaryOut(
        table_id=table_id,
        table_number=table_number,
        table_name=table_name,
        table_status=status_enum,
        open_order_count=calculation.open_order_count,
        unready_order_count=calculation.unready_order_count,
        can_close=calculation.can_close,
        subtotal=format_money(calculation.totals.subtotal),
        tax_rate=format_tax_rate(calculation.totals.tax_rate),
        tax_amount=format_money(calculation.totals.tax_amount),
        grand_total=format_money(calculation.totals.grand_total),
        currency=calculation.totals.currency,
        last_order_at=format_utc_iso(calculation.last_order_at),
    )


def to_closed_bill_response(
    *,
    bill_id: UUID,
    tenant_id: UUID,
    table_id: UUID,
    table_number: int,
    table_name: str,
    cashier_user_id: UUID,
    payment_method: PaymentMethod | str,
    items: tuple[BillItemCalculation, ...],
    totals: TaxTotals,
    closed_order_ids: tuple[UUID, ...],
    closed_at: datetime,
) -> ClosedBillResponse:
    """Build `ClosedBillResponse` for printable check output."""
    method_enum = (
        payment_method
        if isinstance(payment_method, PaymentMethod)
        else PaymentMethod(payment_method)
    )
    return ClosedBillResponse(
        bill_id=bill_id,
        tenant_id=tenant_id,
        table_id=table_id,
        table_number=table_number,
        table_name=table_name,
        cashier_user_id=cashier_user_id,
        payment_method=method_enum,
        items=[to_bill_line_item_out(item) for item in items],
        subtotal=format_money(totals.subtotal),
        tax_rate=format_tax_rate(totals.tax_rate),
        tax_amount=format_money(totals.tax_amount),
        grand_total=format_money(totals.grand_total),
        currency=totals.currency,
        closed_order_ids=list(closed_order_ids),
        closed_at=format_utc_iso(closed_at),
    )


def to_revenue_report_response(calc: RevenueReportCalculation) -> RevenueReportResponse:
    """Serialize a `RevenueReportCalculation` to the contract-compliant `FR-9` payload."""
    return RevenueReportResponse(
        from_date=calc.date_from.isoformat(),
        to_date=calc.date_to.isoformat(),
        currency=calc.currency,
        summary=RevenueSummaryOut(
            total_revenue=format_money(calc.total_revenue),
            total_subtotal=format_money(calc.total_subtotal),
            total_tax=format_money(calc.total_tax),
            closed_bill_count=calc.closed_bill_count,
            average_bill_value=format_money(calc.average_bill_value),
            payment_breakdown=PaymentBreakdownOut(
                cash=format_money(calc.cash_total),
                card=format_money(calc.card_total),
            ),
        ),
        daily_series=[
            DailyRevenuePointOut(
                date=point.day.isoformat(),
                revenue=format_money(point.revenue),
                bill_count=point.bill_count,
            )
            for point in calc.daily_series
        ],
        top_items=[
            TopSellingItemOut(
                menu_item_id=item.menu_item_id,
                name=item.name,
                quantity_sold=item.quantity_sold,
                total_revenue=format_money(item.total_revenue),
            )
            for item in calc.top_items
        ],
    )
