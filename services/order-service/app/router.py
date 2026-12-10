"""Waiter/Manager order creation routes with PostgreSQL idempotency replay (Day 07)."""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.auth import CurrentUser, require_waiter_or_manager
from shared.db import get_tenant_db_session
from shared.models import (
    MenuItem,
    Order,
    OrderItem,
    OrderSource,
    OrderStatus,
    RestaurantTable,
    Tenant,
)

from .config import OrderServiceSettings
from .idempotency import (
    IDEMPOTENCY_HEADER,
    MISSING_KEY_DETAIL,
    PAYLOAD_CONFLICT_DETAIL,
    IdempotencyAction,
    acquire_idempotency_lock,
    canonical_order_request_hash,
    evaluate_existing_record,
    get_idempotency_record,
    parse_idempotency_key,
    save_idempotency_record,
)
from .schemas import OrderCreate, OrderItemOut, OrderOut, format_money

router = APIRouter(prefix="/api/v1/orders", tags=["orders"])

MONEY_QUANT = Decimal("0.01")


def _resolve_idempotency_key(request: Request) -> str:
    state_key = getattr(request.state, "idempotency_key", None)
    if isinstance(state_key, str) and state_key:
        return state_key
    try:
        return str(parse_idempotency_key(request.headers.get(IDEMPOTENCY_HEADER)))
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=MISSING_KEY_DETAIL,
        ) from exc


@router.post("", response_model=OrderOut, status_code=status.HTTP_201_CREATED)
async def create_order(
    body: OrderCreate,
    request: Request,
    current_user: Annotated[CurrentUser, Depends(require_waiter_or_manager)],
    session: Annotated[AsyncSession, Depends(get_tenant_db_session)],
) -> OrderOut | JSONResponse:
    """Validate Waiter/Manager order payload and persist with NFR-8 idempotency replay."""
    settings: OrderServiceSettings = (
        getattr(request.app.state, "settings", None) or OrderServiceSettings()
    )
    idempotency_key = _resolve_idempotency_key(request)
    request_hash = canonical_order_request_hash(
        endpoint="/api/v1/orders",
        table_id=body.table_id,
        items=body.items,
    )

    await acquire_idempotency_lock(session, current_user.tenant_id, idempotency_key)
    existing_record = await get_idempotency_record(
        session,
        current_user.tenant_id,
        idempotency_key,
    )
    decision = evaluate_existing_record(existing_record, request_hash)
    if decision.action == IdempotencyAction.REPLAY and decision.record is not None:
        return JSONResponse(
            status_code=decision.record.response_status,
            content=decision.record.response_body,
        )
    if decision.action == IdempotencyAction.CONFLICT:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=PAYLOAD_CONFLICT_DETAIL,
        )

    table = (
        await session.execute(
            select(RestaurantTable).where(
                RestaurantTable.id == body.table_id,
                RestaurantTable.tenant_id == current_user.tenant_id,
            )
        )
    ).scalar_one_or_none()
    if table is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Table not found.",
        )

    requested_ids = list(dict.fromkeys(item.menu_item_id for item in body.items))
    menu_rows = (
        await session.execute(
            select(MenuItem).where(
                MenuItem.tenant_id == current_user.tenant_id,
                MenuItem.id.in_(requested_ids),
            )
        )
    ).scalars().all()
    menu_by_id = {row.id: row for row in menu_rows}

    total_qty_by_item: dict = defaultdict(int)
    for item_in in body.items:
        if item_in.menu_item_id not in menu_by_id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Menu item not found.",
            )
        total_qty_by_item[item_in.menu_item_id] += item_in.quantity

    for item_id, total_qty in total_qty_by_item.items():
        menu_item = menu_by_id[item_id]
        if not menu_item.is_available or menu_item.stock_qty < total_qty:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={
                    "detail": "This item is currently sold out",
                    "menu_item_id": str(menu_item.id),
                },
            )

    currency = (
        await session.execute(
            select(Tenant.currency).where(Tenant.id == current_user.tenant_id)
        )
    ).scalar_one_or_none() or settings.default_currency

    now = datetime.now(UTC)
    order_id = uuid4()
    subtotal = Decimal("0.00")
    order_items_out: list[OrderItemOut] = []
    order_item_models: list[OrderItem] = []

    for item_in in body.items:
        menu_item = menu_by_id[item_in.menu_item_id]
        unit_price = Decimal(menu_item.price).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        line_total = (unit_price * item_in.quantity).quantize(
            MONEY_QUANT,
            rounding=ROUND_HALF_UP,
        )
        subtotal = (subtotal + line_total).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

        order_item_models.append(
            OrderItem(
                id=uuid4(),
                tenant_id=current_user.tenant_id,
                order_id=order_id,
                menu_item_id=menu_item.id,
                item_name=menu_item.name,
                quantity=item_in.quantity,
                unit_price=unit_price,
                line_total=line_total,
                notes=item_in.notes,
                created_at=now,
            )
        )
        order_items_out.append(
            OrderItemOut(
                menu_item_id=menu_item.id,
                name=menu_item.name,
                quantity=item_in.quantity,
                unit_price=format_money(unit_price),
                line_total=format_money(line_total),
                notes=item_in.notes,
            )
        )

    order = Order(
        id=order_id,
        tenant_id=current_user.tenant_id,
        table_id=table.id,
        created_by_user_id=current_user.id,
        source=OrderSource.WAITER.value,
        status=OrderStatus.PENDING.value,
        subtotal=subtotal,
        created_at=now,
        updated_at=now,
    )
    session.add(order)
    await session.flush()

    session.add_all(order_item_models)
    await session.flush()

    order_out = OrderOut(
        order_id=order_id,
        tenant_id=current_user.tenant_id,
        table_id=table.id,
        table_number=table.table_number,
        table_name=table.name,
        source=OrderSource.WAITER,
        status=OrderStatus.PENDING,
        items=order_items_out,
        subtotal=format_money(subtotal),
        currency=str(currency),
        message="Order sent to kitchen",
        created_at=now,
    )

    await save_idempotency_record(
        session,
        tenant_id=current_user.tenant_id,
        key=idempotency_key,
        endpoint="/api/v1/orders",
        request_hash=request_hash,
        response_status=status.HTTP_201_CREATED,
        response_body=order_out.model_dump(mode="json"),
        ttl_hours=settings.idempotency_ttl_hours,
        now=now,
    )

    return order_out
