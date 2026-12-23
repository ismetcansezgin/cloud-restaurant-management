"""Billing, digital check closing (Scenario 2), receipt, and history routes (FR-2)."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.audit import AuditAction, write_audit_log
from shared.auth import CurrentUser, require_cashier, require_roles
from shared.db import get_tenant_db_session
from shared.models import (
    Bill,
    Order,
    OrderItem,
    OrderStatus,
    PaymentMethod,
    RestaurantTable,
    TableStatus,
    Tenant,
    UserRole,
)
from shared.redis_client import publish_event, tables_channel

from .config import BillingReportsServiceSettings
from .domain import (
    ACTIVE_UNPAID_ORDER_STATUSES,
    NoOpenOrdersError,
    OrderItemInput,
    OrderSnapshot,
    TaxTotals,
    UnreadyOrdersBlockingCloseError,
    aggregate_bill_items,
    assert_bill_closable,
    calculate_table_bill,
    coerce_order_source,
    coerce_order_status,
    format_money,
    format_utc_iso,
)
from .schemas import (
    ActiveBillsResponse,
    BillHistoryItemOut,
    BillHistoryResponse,
    CloseBillRequest,
    ClosedBillResponse,
    TableBillPreviewResponse,
    to_active_table_bill_summary,
    to_closed_bill_response,
    to_table_bill_preview_response,
    to_unready_orders_error_response,
)

logger = logging.getLogger("billing-reports-service")

router = APIRouter(prefix="/api/v1/bills", tags=["bills"])

require_active_bills_role = require_roles(
    UserRole.CASHIER,
    UserRole.MANAGER,
    detail="Only cashier or manager roles can access billing records.",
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


def parse_iso_date_param(raw_value: str | None, *, field_name: str) -> date | None:
    """Parse an ISO `YYYY-MM-DD` query date or raise HTTP 400."""
    if raw_value is None or not raw_value.strip():
        return None
    try:
        return date.fromisoformat(raw_value.strip())
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid '{field_name}' date format. Expected YYYY-MM-DD.",
        ) from exc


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
    response: Response,
    current_user: Annotated[CurrentUser, Depends(require_active_bills_role)],
    session: Annotated[AsyncSession, Depends(get_tenant_db_session)],
) -> ActiveBillsResponse:
    """List all tenant tables that currently have open unpaid orders (FR-2, /cashier)."""
    response.headers["Cache-Control"] = "no-store"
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
    "/history",
    response_model=BillHistoryResponse,
    status_code=status.HTTP_200_OK,
)
async def list_bill_history(
    response: Response,
    current_user: Annotated[CurrentUser, Depends(require_active_bills_role)],
    session: Annotated[AsyncSession, Depends(get_tenant_db_session)],
    from_raw: Annotated[str | None, Query(alias="from")] = None,
    to_raw: Annotated[str | None, Query(alias="to")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> BillHistoryResponse:
    """List closed bills for the authenticated tenant with optional UTC date filters (FR-2)."""
    response.headers["Cache-Control"] = "no-store"
    date_from = parse_iso_date_param(from_raw, field_name="from")
    date_to = parse_iso_date_param(to_raw, field_name="to")
    if date_from is not None and date_to is not None and date_from > date_to:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="'from' date must not be after 'to' date.",
        )

    filters = [Bill.tenant_id == current_user.tenant_id]
    if date_from is not None:
        start_utc = datetime(date_from.year, date_from.month, date_from.day, tzinfo=UTC)
        filters.append(Bill.closed_at >= start_utc)
    if date_to is not None:
        end_exclusive = datetime(date_to.year, date_to.month, date_to.day, tzinfo=UTC) + timedelta(
            days=1
        )
        filters.append(Bill.closed_at < end_exclusive)

    total = int(
        (await session.execute(select(func.count(Bill.id)).where(*filters))).scalar_one() or 0
    )

    rows = (
        await session.execute(
            select(Bill, RestaurantTable.table_number, RestaurantTable.name)
            .join(RestaurantTable, RestaurantTable.id == Bill.table_id)
            .where(*filters)
            .order_by(Bill.closed_at.desc(), Bill.id.desc())
            .limit(limit)
            .offset(offset)
        )
    ).all()

    items = [
        BillHistoryItemOut(
            bill_id=bill.id,
            table_number=int(table_number),
            table_name=str(table_name),
            payment_method=PaymentMethod(bill.payment_method),
            subtotal=format_money(bill.subtotal),
            tax_amount=format_money(bill.tax_amount),
            grand_total=format_money(bill.grand_total),
            currency=str(bill.currency),
            cashier_user_id=bill.cashier_user_id,
            closed_at=format_utc_iso(bill.closed_at),
        )
        for bill, table_number, table_name in rows
    ]
    return BillHistoryResponse(total=total, items=items)


@router.get(
    "/table/{table_id}",
    response_model=TableBillPreviewResponse,
    status_code=status.HTTP_200_OK,
)
async def preview_table_bill(
    table_id: UUID,
    request: Request,
    response: Response,
    current_user: Annotated[CurrentUser, Depends(require_bill_preview_role)],
    session: Annotated[AsyncSession, Depends(get_tenant_db_session)],
) -> TableBillPreviewResponse:
    """Preview the live unpaid itemized digital check for a tenant table (FR-2)."""
    response.headers["Cache-Control"] = "no-store"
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


@router.post(
    "/close",
    response_model=ClosedBillResponse,
    status_code=status.HTTP_201_CREATED,
)
async def close_table_bill(
    payload: CloseBillRequest,
    request: Request,
    response: Response,
    current_user: Annotated[CurrentUser, Depends(require_cashier)],
    session: Annotated[AsyncSession, Depends(get_tenant_db_session)],
) -> ClosedBillResponse | JSONResponse:
    """Atomically close a table's bill (Scenario 2 Main + Alt Flows A & B, FR-2, NFR-8, NFR-11)."""
    response.headers["Cache-Control"] = "no-store"
    settings: BillingReportsServiceSettings = (
        getattr(request.app.state, "settings", None) or BillingReportsServiceSettings()
    )

    # Acquire row lock on the target table first to serialize concurrent close requests.
    table = (
        await session.execute(
            select(RestaurantTable)
            .where(
                RestaurantTable.id == payload.table_id,
                RestaurantTable.tenant_id == current_user.tenant_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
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

    # Lock all unpaid active orders on this table inside the same atomic transaction.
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
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().all()

    items_by_order = await _load_order_items_by_order_id(
        session,
        current_user.tenant_id,
        [order.id for order in orders],
    )
    snapshots = _build_order_snapshots(orders, items_by_order)
    calculation = calculate_table_bill(snapshots, tax_rate=tax_rate, currency=currency)

    try:
        assert_bill_closable(calculation)
    except NoOpenOrdersError as exc:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            headers={"Cache-Control": "no-store"},
            content={"detail": str(exc)},
        )
    except UnreadyOrdersBlockingCloseError as exc:
        err_payload = to_unready_orders_error_response(exc.blocking_orders, detail=str(exc))
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            headers={"Cache-Control": "no-store"},
            content=err_payload.model_dump(mode="json"),
        )

    closed_at = datetime.now(UTC).replace(microsecond=0)
    bill_id = uuid4()
    bill = Bill(
        id=bill_id,
        tenant_id=current_user.tenant_id,
        table_id=table.id,
        cashier_user_id=current_user.id,
        payment_method=payload.payment_method.value,
        subtotal=calculation.totals.subtotal,
        tax_rate=calculation.totals.tax_rate,
        tax_amount=calculation.totals.tax_amount,
        grand_total=calculation.totals.grand_total,
        currency=calculation.totals.currency,
        closed_at=closed_at,
    )
    session.add(bill)
    await session.flush()

    for order in orders:
        order.status = OrderStatus.PAID.value
        order.bill_id = bill.id
        order.updated_at = closed_at

    table.status = TableStatus.EMPTY.value
    table.updated_at = closed_at

    await write_audit_log(
        session,
        tenant_id=current_user.tenant_id,
        user_id=current_user.id,
        action=AuditAction.BILL_CLOSED,
        entity_type="bill",
        entity_id=bill.id,
        metadata={
            "table_id": str(table.id),
            "table_number": table.table_number,
            "payment_method": payload.payment_method.value,
            "subtotal": format_money(calculation.totals.subtotal),
            "tax_amount": format_money(calculation.totals.tax_amount),
            "grand_total": format_money(calculation.totals.grand_total),
            "currency": calculation.totals.currency,
            "closed_order_ids": [str(oid) for oid in calculation.closable_order_ids],
        },
    )
    await session.flush()
    # Commit before emitting Redis events so subscribers & subsequent reads see persisted state.
    if hasattr(session, "commit"):
        await session.commit()

    redis_client = getattr(request.app.state, "redis", None)
    if redis_client is not None:
        try:
            await publish_event(
                redis_client,
                tables_channel(current_user.tenant_id),
                {
                    "event": "table_status_changed",
                    "tenant_id": str(current_user.tenant_id),
                    "table_id": str(table.id),
                    "table_number": table.table_number,
                    "status": TableStatus.EMPTY.value,
                    "timestamp": format_utc_iso(closed_at),
                },
            )
        except Exception:
            logger.exception(
                "bill_closed_event_publish_failed",
                extra={"fields": {"bill_id": str(bill.id), "table_id": str(table.id)}},
            )

    return to_closed_bill_response(
        bill_id=bill.id,
        tenant_id=current_user.tenant_id,
        table_id=table.id,
        table_number=table.table_number,
        table_name=table.name,
        cashier_user_id=current_user.id,
        payment_method=payload.payment_method,
        items=calculation.items,
        totals=calculation.totals,
        closed_order_ids=calculation.closable_order_ids,
        closed_at=closed_at,
    )


@router.get(
    "/{bill_id}",
    response_model=ClosedBillResponse,
    status_code=status.HTTP_200_OK,
)
async def get_closed_bill_detail(
    bill_id: UUID,
    response: Response,
    current_user: Annotated[CurrentUser, Depends(require_active_bills_role)],
    session: Annotated[AsyncSession, Depends(get_tenant_db_session)],
) -> ClosedBillResponse:
    """Retrieve a single closed printable check for the authenticated tenant (FR-2)."""
    response.headers["Cache-Control"] = "no-store"
    row = (
        await session.execute(
            select(Bill, RestaurantTable)
            .join(RestaurantTable, RestaurantTable.id == Bill.table_id)
            .where(
                Bill.id == bill_id,
                Bill.tenant_id == current_user.tenant_id,
            )
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Bill not found.",
        )

    bill, table = row
    linked_orders = (
        await session.execute(
            select(Order)
            .where(
                Order.tenant_id == current_user.tenant_id,
                Order.bill_id == bill.id,
            )
            .order_by(Order.created_at.asc(), Order.id.asc())
        )
    ).scalars().all()

    items_by_order = await _load_order_items_by_order_id(
        session,
        current_user.tenant_id,
        [order.id for order in linked_orders],
    )
    all_items = [
        item
        for order in linked_orders
        for item in items_by_order.get(order.id, ())
    ]
    aggregated_items = aggregate_bill_items(all_items)
    totals = TaxTotals(
        subtotal=bill.subtotal,
        tax_rate=bill.tax_rate,
        tax_amount=bill.tax_amount,
        grand_total=bill.grand_total,
        currency=str(bill.currency),
    )

    return to_closed_bill_response(
        bill_id=bill.id,
        tenant_id=bill.tenant_id,
        table_id=bill.table_id,
        table_number=table.table_number,
        table_name=table.name,
        cashier_user_id=bill.cashier_user_id,
        payment_method=PaymentMethod(bill.payment_method),
        items=aggregated_items,
        totals=totals,
        closed_order_ids=tuple(order.id for order in linked_orders),
        closed_at=bill.closed_at,
    )
