"""Billing and digital check preview routes for billing-reports-service (FR-2)."""

from __future__ import annotations

from collections.abc import Sequence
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
from .schemas import (
    ActiveBillsResponse,
    TableBillPreviewResponse,
    to_active_table_bill_summary,
    to_table_bill_preview_response,
)

router = APIRouter(prefix="/api/v1/bills", tags=["bills"])

require_active_bills_role = require_roles(
    UserRole.CASHIER,
    UserRole.MANAGER,
    detail="Only cashier or manager roles can list active table bills.",
)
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


async def _load_order_items_by_order_id(
    session: AsyncSession,
    tenant_id: UUID,
    order_ids: Sequence[UUID],
) -> dict[UUID, list[OrderItemInput]]:
    """Batch-load order line items for the given tenant order IDs (avoids N+1 queries)."""
    items_by_order: dict[UUID, list[OrderItemInput]] = {}
    if not order_ids:
        return items_by_order

    order_items = (
        await session.execute(
            select(OrderItem)
            .where(
                OrderItem.tenant_id == tenant_id,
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
    return items_by_order


def _build_order_snapshots(
    orders: Sequence[Order],
    items_by_order: dict[UUID, list[OrderItemInput]],
) -> list[OrderSnapshot]:
    return [
        OrderSnapshot(
            order_id=order.id,
            source=coerce_order_source(order.source),
            status=coerce_order_status(order.status),
            created_at=order.created_at,
            items=tuple(items_by_order.get(order.id, ())),
        )
        for order in orders
    ]


@router.get(
    "/active",
    response_model=ActiveBillsResponse,
    status_code=status.HTTP_200_OK,
)
async def list_active_table_bills(
    request: Request,
    current_user: Annotated[CurrentUser, Depends(require_active_bills_role)],
    session: Annotated[AsyncSession, Depends(get_tenant_db_session)],
) -> ActiveBillsResponse:
    """List all tenant tables that currently have open unpaid orders (FR-2, /cashier)."""
    settings: BillingReportsServiceSettings = (
        getattr(request.app.state, "settings", None) or BillingReportsServiceSettings()
    )

    tax_rate, currency = await _get_tenant_billing_config(
        session,
        current_user.tenant_id,
        settings,
    )

    open_orders = (
        await session.execute(
            select(Order)
            .where(
                Order.tenant_id == current_user.tenant_id,
                Order.bill_id.is_(None),
                Order.status.in_(_ACTIVE_UNPAID_STATUS_VALUES),
            )
            .order_by(Order.created_at.asc(), Order.id.asc())
        )
    ).scalars().all()

    if not open_orders:
        return ActiveBillsResponse(tables=[])

    orders_by_table: dict[UUID, list[Order]] = {}
    for order in open_orders:
        orders_by_table.setdefault(order.table_id, []).append(order)

    table_ids = list(orders_by_table.keys())
    tables = (
        await session.execute(
            select(RestaurantTable)
            .where(
                RestaurantTable.tenant_id == current_user.tenant_id,
                RestaurantTable.id.in_(table_ids),
            )
            .order_by(RestaurantTable.table_number.asc(), RestaurantTable.id.asc())
        )
    ).scalars().all()

    items_by_order = await _load_order_items_by_order_id(
        session,
        current_user.tenant_id,
        [order.id for order in open_orders],
    )

    summaries = []
    for table in tables:
        table_orders = orders_by_table.get(table.id, ())
        if not table_orders:
            continue
        snapshots = _build_order_snapshots(table_orders, items_by_order)
        calculation = calculate_table_bill(snapshots, tax_rate=tax_rate, currency=currency)
        if calculation.open_order_count == 0:
            continue
        summaries.append(
            to_active_table_bill_summary(
                table_id=table.id,
                table_number=table.table_number,
                table_name=table.name,
                table_status=table.status,
                calculation=calculation,
            )
        )

    return ActiveBillsResponse(tables=summaries)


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

    items_by_order = await _load_order_items_by_order_id(
        session,
        current_user.tenant_id,
        [order.id for order in orders],
    )
    snapshots = _build_order_snapshots(orders, items_by_order)
    calculation = calculate_table_bill(snapshots, tax_rate=tax_rate, currency=currency)

    return to_table_bill_preview_response(
        table_id=table.id,
        table_number=table.table_number,
        table_name=table.name,
        table_status=table.status,
        calculation=calculation,
    )
