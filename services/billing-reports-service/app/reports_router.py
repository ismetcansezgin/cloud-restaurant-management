"""Manager-only revenue & top-selling items report routes (FR-9)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.auth import CurrentUser, require_manager
from shared.db import get_tenant_db_session
from shared.models import Bill, Order, OrderItem, OrderStatus, PaymentMethod

from .config import BillingReportsServiceSettings
from .domain import (
    ClosedBillRecord,
    InvalidDateRangeError,
    SoldItemRecord,
    calculate_revenue_report,
)
from .router import _get_tenant_billing_config, parse_iso_date_param
from .schemas import RevenueReportResponse, to_revenue_report_response

MAX_REPORT_SPAN_DAYS = 366

reports_router = APIRouter(prefix="/api/v1/reports", tags=["reports"])


@reports_router.get(
    "/revenue",
    response_model=RevenueReportResponse,
    response_model_by_alias=True,
    status_code=status.HTTP_200_OK,
)
async def get_revenue_report(
    request: Request,
    response: Response,
    current_user: Annotated[CurrentUser, Depends(require_manager)],
    session: Annotated[AsyncSession, Depends(get_tenant_db_session)],
    from_raw: Annotated[str | None, Query(alias="from")] = None,
    to_raw: Annotated[str | None, Query(alias="to")] = None,
    top_limit: Annotated[int, Query(ge=1, le=50)] = 10,
) -> RevenueReportResponse:
    """Return Manager-only revenue KPIs, zero-filled daily series, and top items (FR-9)."""
    settings: BillingReportsServiceSettings = (
        getattr(request.app.state, "settings", None) or BillingReportsServiceSettings()
    )

    today_utc = datetime.now(UTC).date()
    parsed_from = parse_iso_date_param(from_raw, field_name="from")
    parsed_to = parse_iso_date_param(to_raw, field_name="to")

    date_from = parsed_from if parsed_from is not None else (parsed_to or today_utc)
    date_to = parsed_to if parsed_to is not None else date_from

    if date_from > date_to:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="'from' date must not be after 'to' date.",
        )
    if (date_to - date_from).days > MAX_REPORT_SPAN_DAYS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Date range cannot exceed {MAX_REPORT_SPAN_DAYS} days.",
        )

    _, currency = await _get_tenant_billing_config(
        session,
        current_user.tenant_id,
        settings,
    )

    start_utc = datetime(date_from.year, date_from.month, date_from.day, tzinfo=UTC)
    end_exclusive_utc = datetime(date_to.year, date_to.month, date_to.day, tzinfo=UTC) + timedelta(
        days=1
    )

    bills = (
        await session.execute(
            select(Bill)
            .where(
                Bill.tenant_id == current_user.tenant_id,
                Bill.closed_at >= start_utc,
                Bill.closed_at < end_exclusive_utc,
            )
            .order_by(Bill.closed_at.asc(), Bill.id.asc())
        )
    ).scalars().all()

    bill_records = [
        ClosedBillRecord(
            bill_id=bill.id,
            payment_method=PaymentMethod(bill.payment_method),
            subtotal=bill.subtotal,
            tax_amount=bill.tax_amount,
            grand_total=bill.grand_total,
            closed_at=bill.closed_at,
        )
        for bill in bills
    ]

    sold_records: list[SoldItemRecord] = []
    if bills:
        bill_ids = [bill.id for bill in bills]
        item_rows = (
            await session.execute(
                select(OrderItem)
                .join(Order, OrderItem.order_id == Order.id)
                .where(
                    Order.tenant_id == current_user.tenant_id,
                    Order.bill_id.in_(bill_ids),
                    Order.status == OrderStatus.PAID.value,
                    OrderItem.tenant_id == current_user.tenant_id,
                )
                .order_by(OrderItem.created_at.asc(), OrderItem.id.asc())
            )
        ).scalars().all()
        sold_records = [
            SoldItemRecord(
                menu_item_id=item.menu_item_id,
                name=item.item_name,
                quantity=item.quantity,
                line_total=item.line_total,
            )
            for item in item_rows
        ]

    try:
        calc = calculate_revenue_report(
            bill_records,
            sold_records,
            date_from=date_from,
            date_to=date_to,
            currency=currency,
            top_limit=top_limit,
        )
    except InvalidDateRangeError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    response.headers["Cache-Control"] = "no-store"
    return to_revenue_report_response(calc)
