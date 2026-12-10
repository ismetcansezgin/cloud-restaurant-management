"""Billing and digital check preview routes for billing-reports-service (FR-2)."""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.auth import CurrentUser, require_roles
from shared.db import get_tenant_db_session
from shared.models import Order, OrderItem, RestaurantTable, Tenant, UserRole

from .config import BillingReportsServiceSettings
from .domain import (
    ACTIVE_UNPAID_ORDER_STATUSES,
    OrderItemInput,
    OrderSnapshot,
    calculate_table_bill,
    coerce_order_source,
    coerce_order_status,
)
from .schemas import TableBillPreviewResponse, to_table_bill_preview_response

router = APIRouter(prefix="/api/v1/bills", tags=["bills"])

require_bill_preview_role = require_roles(
    UserRole.CASHIER,
    UserRole.WAITER,
    UserRole.MANAGER,
    detail="Only cashier, waiter, or manager roles can view table bill previews.",
)

_ACTIVE_UNPAID_STATUS_VALUES: tuple[str, ...] = tuple(
    sorted(order_status.value for order_status in ACTIVE_UNPAID_ORDER_STATUSES)
)


async def _get_tenant_billing_config(
    session: AsyncSession,
    tenant_id: UUID,
    settings: BillingReportsServiceSettings,
) -> tuple[Decimal, str]:
    row = (
        await session.execute(
            select(Tenant.tax_rate, Tenant.currency).where(Tenant.id == tenant_id)
        )
    ).one_or_none()
    if row is not None:
        return row[0], str(row[1])
    return settings.default_tax_rate, settings.default_currency


@router.get(
    "/table/{table_id}",
    response_model=TableBillPreviewResponse,
    status_code=status.HTTP_200_OK,
)
async def preview_table_bill(
    table_id: UUID,
    request: Request,
    current_user: Annotated[CurrentUser, Depends(require_bill_preview_role)],
    session: Annotated[AsyncSession, Depends(get_tenant_db_session)],
) -> TableBillPreviewResponse:
    """Preview the live unpaid itemized digital check for a tenant table (FR-2)."""
    settings: BillingReportsServiceSettings = (
        getattr(request.app.state, "settings", None) or BillingReportsServiceSettings()
    )

    table = (
        await session.execute(
            select(RestaurantTable).where(
                RestaurantTable.id == table_id,
                RestaurantTable.tenant_id == current_user.tenant_id,
            )
        )
    ).scalar_one_or_none()
    if table is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Table not found.",
        )

    tax_rate, currency = await _get_tenant_billing_config(
        session,
        current_user.tenant_id,
        settings,
    )

    orders = (
        await session.execute(
            select(Order)
            .where(
                Order.tenant_id == current_user.tenant_id,
                Order.table_id == table.id,
                Order.bill_id.is_(None),
                Order.status.in_(_ACTIVE_UNPAID_STATUS_VALUES),
            )
            .order_by(Order.created_at.asc(), Order.id.asc())
        )
    ).scalars().all()

    items_by_order: dict[UUID, list[OrderItemInput]] = {}
    if orders:
        order_ids = [order.id for order in orders]
        order_items = (
            await session.execute(
                select(OrderItem)
                .where(
                    OrderItem.tenant_id == current_user.tenant_id,
                    OrderItem.order_id.in_(order_ids),
                )
                .order_by(OrderItem.created_at.asc(), OrderItem.id.asc())
            )
        ).scalars().all()
        for item in order_items:
            items_by_order.setdefault(item.order_id, []).append(
                OrderItemInput(
                    menu_item_id=item.menu_item_id,
                    name=item.item_name,
                    quantity=item.quantity,
                    unit_price=item.unit_price,
                    line_total=item.line_total,
                )
            )

    snapshots = [
        OrderSnapshot(
            order_id=order.id,
            source=coerce_order_source(order.source),
            status=coerce_order_status(order.status),
            created_at=order.created_at,
            items=tuple(items_by_order.get(order.id, ())),
        )
        for order in orders
    ]
    calculation = calculate_table_bill(snapshots, tax_rate=tax_rate, currency=currency)

    return to_table_bill_preview_response(
        table_id=table.id,
        table_number=table.table_number,
        table_name=table.name,
        table_status=table.status,
        calculation=calculation,
    )
