"""KDS queue, status transition, and order cancellation routes (Day 10, §5.6)."""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from shared.audit import AuditAction, write_audit_log
from shared.auth import (
    CurrentUser,
    require_chef_or_manager,
    require_roles,
    require_waiter_or_manager,
)
from shared.db import get_tenant_db_session
from shared.models import (
    Order,
    OrderItem,
    OrderSource,
    OrderStatus,
    RestaurantTable,
    StockLedger,
    TableStatus,
    UserRole,
)
from shared.redis_client import (
    invalidate_menu_cache,
    kds_channel,
    publish_event,
    tables_channel,
)

from .schemas import (
    KdsOrderItemOut,
    KdsOrderOut,
    KdsQueueResponse,
    OrderCancelRequest,
    OrderStatusTransitionOut,
)

router = APIRouter(prefix="/api/v1/orders", tags=["kds"])

require_delivery_role = require_roles(UserRole.WAITER, UserRole.CHEF, UserRole.MANAGER)

_RESTORE_STOCK_SQL = text(
    """
    UPDATE menu_items
    SET stock_qty = stock_qty + :qty,
        updated_at = :now
    WHERE id = :item_id
      AND tenant_id = :tenant_id
    RETURNING id, stock_qty, is_available
    """
)


def _format_utc_z(dt: datetime) -> str:
    aware = dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return aware.astimezone(UTC).isoformat().replace("+00:00", "Z")


async def _lock_tenant_order(
    session: AsyncSession,
    *,
    order_id: UUID,
    tenant_id: UUID,
) -> Order:
    order = (
        await session.execute(
            select(Order)
            .where(Order.id == order_id, Order.tenant_id == tenant_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if order is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found.",
        )
    return order


async def _lock_tenant_table(
    session: AsyncSession,
    *,
    table_id: UUID,
    tenant_id: UUID,
) -> RestaurantTable:
    table = (
        await session.execute(
            select(RestaurantTable)
            .where(RestaurantTable.id == table_id, RestaurantTable.tenant_id == tenant_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if table is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Table not found.",
        )
    return table


async def _lock_table_then_order(
    session: AsyncSession,
    *,
    order_id: UUID,
    tenant_id: UUID,
) -> tuple[Order, RestaurantTable]:
    """Lock `tables` before `orders` (canonical global lock order) to prevent AB-BA deadlocks."""
    initial_order = (
        await session.execute(
            select(Order).where(Order.id == order_id, Order.tenant_id == tenant_id)
        )
    ).scalar_one_or_none()
    if initial_order is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found.",
        )

    table = await _lock_tenant_table(
        session,
        table_id=initial_order.table_id,
        tenant_id=tenant_id,
    )
    order = await _lock_tenant_order(
        session,
        order_id=order_id,
        tenant_id=tenant_id,
    )
    return order, table


@router.get("/kds", response_model=KdsQueueResponse)
async def list_kds_queue(
    response: Response,
    current_user: Annotated[CurrentUser, Depends(require_chef_or_manager)],
    session: Annotated[AsyncSession, Depends(get_tenant_db_session)],
) -> KdsQueueResponse:
    """Return active (`pending` / `preparing`) tenant orders sorted FIFO (`created_at ASC`)."""
    rows = (
        await session.execute(
            select(Order, RestaurantTable)
            .join(RestaurantTable, Order.table_id == RestaurantTable.id)
            .options(selectinload(Order.items))
            .where(
                Order.tenant_id == current_user.tenant_id,
                Order.status.in_((OrderStatus.PENDING.value, OrderStatus.PREPARING.value)),
            )
            .order_by(Order.created_at.asc(), Order.id.asc())
        )
    ).all()

    orders_out: list[KdsOrderOut] = []
    for order, table in rows:
        sorted_items = sorted(order.items, key=lambda item: (item.created_at, item.id))
        orders_out.append(
            KdsOrderOut(
                order_id=order.id,
                table_id=table.id,
                table_number=table.table_number,
                table_name=table.name,
                source=OrderSource(order.source),
                status=OrderStatus(order.status),
                items=[
                    KdsOrderItemOut(
                        menu_item_id=item.menu_item_id,
                        name=item.item_name,
                        quantity=item.quantity,
                        notes=item.notes,
                    )
                    for item in sorted_items
                ],
                created_at=order.created_at,
            )
        )

    response.headers["Cache-Control"] = "no-store"
    return KdsQueueResponse(orders=orders_out)


@router.patch("/{order_id}/preparing", response_model=OrderStatusTransitionOut)
async def mark_order_preparing(
    order_id: UUID,
    request: Request,
    current_user: Annotated[CurrentUser, Depends(require_chef_or_manager)],
    session: Annotated[AsyncSession, Depends(get_tenant_db_session)],
) -> OrderStatusTransitionOut:
    """Transition an order from `pending` to `preparing` (Chef/Manager)."""
    order, table = await _lock_table_then_order(
        session,
        order_id=order_id,
        tenant_id=current_user.tenant_id,
    )
    if order.status != OrderStatus.PENDING.value:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Order cannot move to preparing from '{order.status}'.",
        )

    now = datetime.now(UTC)
    order.status = OrderStatus.PREPARING.value
    order.updated_at = now
    await session.flush()
    if hasattr(session, "commit"):
        await session.commit()

    redis_client = getattr(request.app.state, "redis", None)
    if redis_client is not None:
        await publish_event(
            redis_client,
            kds_channel(current_user.tenant_id),
            {
                "event": "order_preparing",
                "tenant_id": str(current_user.tenant_id),
                "order_id": str(order.id),
                "table_id": str(table.id),
                "table_number": table.table_number,
                "table_name": table.name,
                "status": OrderStatus.PREPARING.value,
                "timestamp": _format_utc_z(now),
            },
        )

    return OrderStatusTransitionOut(
        order_id=order.id,
        status=OrderStatus.PREPARING,
        table_status=TableStatus(table.status),
        updated_at=now,
    )


@router.patch("/{order_id}/ready", response_model=OrderStatusTransitionOut)
async def mark_order_ready(
    order_id: UUID,
    request: Request,
    current_user: Annotated[CurrentUser, Depends(require_chef_or_manager)],
    session: Annotated[AsyncSession, Depends(get_tenant_db_session)],
) -> OrderStatusTransitionOut:
    """Transition `pending`/`preparing` order to `ready`, update table status, and emit events."""
    order, table = await _lock_table_then_order(
        session,
        order_id=order_id,
        tenant_id=current_user.tenant_id,
    )
    if order.status not in (OrderStatus.PENDING.value, OrderStatus.PREPARING.value):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Order cannot move to ready from '{order.status}'.",
        )
    previous_status = order.status
    now = datetime.now(UTC)
    order.status = OrderStatus.READY.value
    order.updated_at = now
    await session.flush()

    remaining_active_order = (
        await session.execute(
            select(Order.id)
            .where(
                Order.tenant_id == current_user.tenant_id,
                Order.table_id == table.id,
                Order.id != order.id,
                Order.status.in_((OrderStatus.PENDING.value, OrderStatus.PREPARING.value)),
            )
            .limit(1)
        )
    ).scalar_one_or_none()

    table_status_changed = False
    if remaining_active_order is None and table.status != TableStatus.OCCUPIED.value:
        table.status = TableStatus.OCCUPIED.value
        table.updated_at = now
        table_status_changed = True

    await write_audit_log(
        session,
        tenant_id=current_user.tenant_id,
        action=AuditAction.ORDER_READY,
        entity_type="order",
        entity_id=order.id,
        user_id=current_user.id,
        metadata={
            "table_id": str(table.id),
            "table_number": table.table_number,
            "previous_status": previous_status,
            "table_status": table.status,
        },
    )
    await session.flush()
    if hasattr(session, "commit"):
        await session.commit()

    redis_client = getattr(request.app.state, "redis", None)
    if redis_client is not None:
        timestamp_z = _format_utc_z(now)
        await publish_event(
            redis_client,
            kds_channel(current_user.tenant_id),
            {
                "event": "order_ready",
                "tenant_id": str(current_user.tenant_id),
                "order_id": str(order.id),
                "table_id": str(table.id),
                "table_number": table.table_number,
                "table_name": table.name,
                "status": OrderStatus.READY.value,
                "timestamp": timestamp_z,
            },
        )
        if table_status_changed:
            await publish_event(
                redis_client,
                tables_channel(current_user.tenant_id),
                {
                    "event": "table_status_changed",
                    "tenant_id": str(current_user.tenant_id),
                    "table_id": str(table.id),
                    "table_number": table.table_number,
                    "status": table.status,
                    "timestamp": timestamp_z,
                },
            )

    return OrderStatusTransitionOut(
        order_id=order.id,
        status=OrderStatus.READY,
        table_status=TableStatus(table.status),
        updated_at=now,
    )


@router.patch("/{order_id}/delivered", response_model=OrderStatusTransitionOut)
async def mark_order_delivered(
    order_id: UUID,
    current_user: Annotated[CurrentUser, Depends(require_delivery_role)],
    session: Annotated[AsyncSession, Depends(get_tenant_db_session)],
) -> OrderStatusTransitionOut:
    """Transition an order from `ready` to `delivered` and record `ORDER_DELIVERED` audit."""
    order, table = await _lock_table_then_order(
        session,
        order_id=order_id,
        tenant_id=current_user.tenant_id,
    )
    if order.status != OrderStatus.READY.value:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Order cannot move to delivered from '{order.status}'.",
        )

    now = datetime.now(UTC)
    order.status = OrderStatus.DELIVERED.value
    order.updated_at = now
    await session.flush()

    await write_audit_log(
        session,
        tenant_id=current_user.tenant_id,
        action=AuditAction.ORDER_DELIVERED,
        entity_type="order",
        entity_id=order.id,
        user_id=current_user.id,
        metadata={
            "table_id": str(table.id),
            "table_number": table.table_number,
        },
    )
    await session.flush()
    if hasattr(session, "commit"):
        await session.commit()

    return OrderStatusTransitionOut(
        order_id=order.id,
        status=OrderStatus.DELIVERED,
        table_status=TableStatus(table.status),
        updated_at=now,
    )


@router.patch("/{order_id}/cancel", response_model=OrderStatusTransitionOut)
async def cancel_order(
    order_id: UUID,
    body: OrderCancelRequest,
    request: Request,
    current_user: Annotated[CurrentUser, Depends(require_waiter_or_manager)],
    session: Annotated[AsyncSession, Depends(get_tenant_db_session)],
) -> OrderStatusTransitionOut:
    """Cancel a `pending`/`preparing` order, restore stock, recalculate table status, and audit."""
    order, table = await _lock_table_then_order(
        session,
        order_id=order_id,
        tenant_id=current_user.tenant_id,
    )
    if order.status not in (OrderStatus.PENDING.value, OrderStatus.PREPARING.value):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Order cannot be cancelled from '{order.status}'.",
        )
    order_items = (
        await session.execute(
            select(OrderItem).where(
                OrderItem.order_id == order.id,
                OrderItem.tenant_id == current_user.tenant_id,
            )
        )
    ).scalars().all()

    qty_by_item: dict[UUID, int] = defaultdict(int)
    for item in order_items:
        qty_by_item[item.menu_item_id] += item.quantity

    now = datetime.now(UTC)
    restored_items: list[dict[str, Any]] = []
    # Restore stock in deterministic ascending menu_item_id order to match reservation lock order.
    for item_id, restore_qty in sorted(qty_by_item.items(), key=lambda pair: str(pair[0])):
        restore_res = await session.execute(
            _RESTORE_STOCK_SQL,
            {
                "item_id": item_id,
                "tenant_id": current_user.tenant_id,
                "qty": restore_qty,
                "now": now,
            },
        )
        restored_row = restore_res.mappings().first()
        if restored_row is not None:
            new_stock = int(restored_row["stock_qty"])
            is_available = bool(restored_row["is_available"])
            restored_items.append(
                {
                    "menu_item_id": str(item_id),
                    "stock_qty": new_stock,
                    "is_sold_out": new_stock <= 0 or not is_available,
                }
            )
            session.add(
                StockLedger(
                    id=uuid4(),
                    tenant_id=current_user.tenant_id,
                    job_id=None,
                    order_id=order.id,
                    menu_item_id=item_id,
                    delta_qty=restore_qty,
                    remaining_stock=new_stock,
                    reason=f"Order cancelled: {body.reason}",
                    created_by_user_id=current_user.id,
                    created_at=now,
                )
            )

    previous_status = order.status
    order.status = OrderStatus.CANCELLED.value
    order.cancel_reason = body.reason
    order.updated_at = now
    await session.flush()

    remaining_statuses = set(
        (
            await session.execute(
                select(Order.status).where(
                    Order.tenant_id == current_user.tenant_id,
                    Order.table_id == table.id,
                    Order.id != order.id,
                    Order.status.in_(
                        (
                            OrderStatus.PENDING.value,
                            OrderStatus.PREPARING.value,
                            OrderStatus.READY.value,
                            OrderStatus.DELIVERED.value,
                        )
                    ),
                )
            )
        ).scalars().all()
    )

    if remaining_statuses & {OrderStatus.PENDING.value, OrderStatus.PREPARING.value}:
        next_table_status = TableStatus.AWAITING_ORDER.value
    elif remaining_statuses & {OrderStatus.READY.value, OrderStatus.DELIVERED.value}:
        next_table_status = TableStatus.OCCUPIED.value
    else:
        next_table_status = TableStatus.EMPTY.value

    table.status = next_table_status
    table.updated_at = now

    await write_audit_log(
        session,
        tenant_id=current_user.tenant_id,
        action=AuditAction.ORDER_CANCELLED,
        entity_type="order",
        entity_id=order.id,
        user_id=current_user.id,
        metadata={
            "order_id": str(order.id),
            "table_id": str(table.id),
            "table_number": table.table_number,
            "reason": body.reason,
            "previous_status": previous_status,
            "table_status": next_table_status,
        },
    )
    await session.flush()
    if hasattr(session, "commit"):
        await session.commit()

    redis_client = getattr(request.app.state, "redis", None)
    if redis_client is not None:
        timestamp_z = _format_utc_z(now)
        await invalidate_menu_cache(redis_client, current_user.tenant_id)
        await publish_event(
            redis_client,
            kds_channel(current_user.tenant_id),
            {
                "event": "order_cancelled",
                "tenant_id": str(current_user.tenant_id),
                "order_id": str(order.id),
                "table_id": str(table.id),
                "table_number": table.table_number,
                "reason": body.reason,
                "timestamp": timestamp_z,
            },
        )
        for restored in restored_items:
            await publish_event(
                redis_client,
                tables_channel(current_user.tenant_id),
                {
                    "event": "stock_updated",
                    "tenant_id": str(current_user.tenant_id),
                    "menu_item_id": restored["menu_item_id"],
                    "stock_qty": restored["stock_qty"],
                    "is_sold_out": restored["is_sold_out"],
                    "timestamp": timestamp_z,
                },
            )
        await publish_event(
            redis_client,
            tables_channel(current_user.tenant_id),
            {
                "event": "table_status_changed",
                "tenant_id": str(current_user.tenant_id),
                "table_id": str(table.id),
                "table_number": table.table_number,
                "status": next_table_status,
                "timestamp": timestamp_z,
            },
        )

    return OrderStatusTransitionOut(
        order_id=order.id,
        status=OrderStatus.CANCELLED,
        table_status=TableStatus(next_table_status),
        updated_at=now,
    )
