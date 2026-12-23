"""Role-scoped initial & WebSocket-reconnect snapshot resync routes (Day 14)."""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from shared.auth import CurrentUser, get_current_user
from shared.db import get_tenant_db_session
from shared.models import (
    MenuItem,
    Order,
    OrderSource,
    OrderStatus,
    RestaurantTable,
    TableStatus,
    UserRole,
)

from .schemas import (
    KdsOrderItemOut,
    KdsOrderOut,
    RealtimeSnapshotResponse,
    SnapshotMenuItemOut,
    SnapshotTableOut,
    format_money,
)

router = APIRouter(prefix="/api/v1/orders", tags=["snapshot"])

SNAPSHOT_ROLE_CHANNELS: dict[UserRole, frozenset[str]] = {
    UserRole.WAITER: frozenset({"tables", "kds"}),
    UserRole.CHEF: frozenset({"kds"}),
    UserRole.CASHIER: frozenset({"tables", "kds"}),
    UserRole.MANAGER: frozenset({"tables", "kds"}),
}

_ACTIVE_TABLE_ORDER_STATUSES: tuple[str, ...] = (
    OrderStatus.PENDING.value,
    OrderStatus.PREPARING.value,
    OrderStatus.READY.value,
    OrderStatus.DELIVERED.value,
)
_UNREADY_ORDER_STATUSES: frozenset[str] = frozenset(
    {OrderStatus.PENDING.value, OrderStatus.PREPARING.value}
)


def _resolve_snapshot_channels(raw_channels: str | None, role: UserRole) -> list[str]:
    allowed = SNAPSHOT_ROLE_CHANNELS.get(role)
    if allowed is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient permissions for realtime snapshot.",
        )

    if raw_channels is None or not raw_channels.strip():
        return sorted(allowed)

    requested = [part.strip() for part in raw_channels.split(",") if part.strip()]
    if not requested or any(channel not in allowed for channel in requested):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Requested snapshot channel is forbidden for this role.",
        )
    return list(dict.fromkeys(requested))


def _serialize_order_card(order: Order, table: RestaurantTable) -> KdsOrderOut:
    sorted_items = sorted(order.items, key=lambda item: (item.created_at, item.id))
    return KdsOrderOut(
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


@router.get("/snapshot", response_model=RealtimeSnapshotResponse)
async def get_realtime_snapshot(
    response: Response,
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_tenant_db_session)],
    channels: Annotated[
        str | None,
        Query(description="Comma-separated WebSocket channels (`tables`, `kds`)."),
    ] = None,
) -> RealtimeSnapshotResponse:
    """Return a tenant-isolated, role-scoped state snapshot for UI init or WS reconnect resync."""
    resolved_channels = _resolve_snapshot_channels(channels, current_user.role)
    channel_set = set(resolved_channels)

    include_tables = "tables" in channel_set and current_user.role in {
        UserRole.WAITER,
        UserRole.CASHIER,
        UserRole.MANAGER,
    }
    include_menu = "tables" in channel_set and current_user.role in {
        UserRole.WAITER,
        UserRole.MANAGER,
    }
    include_kds_orders = "kds" in channel_set and current_user.role in {
        UserRole.CHEF,
        UserRole.MANAGER,
    }
    include_ready_orders = "kds" in channel_set and current_user.role in {
        UserRole.WAITER,
        UserRole.CASHIER,
        UserRole.MANAGER,
    }

    now = datetime.now(UTC)
    tables_out: list[SnapshotTableOut] = []
    menu_out: list[SnapshotMenuItemOut] = []
    kds_orders_out: list[KdsOrderOut] = []
    ready_orders_out: list[KdsOrderOut] = []

    if include_tables:
        table_rows = (
            await session.execute(
                select(RestaurantTable)
                .where(RestaurantTable.tenant_id == current_user.tenant_id)
                .order_by(RestaurantTable.table_number.asc(), RestaurantTable.id.asc())
            )
        ).scalars().all()

        order_status_rows = (
            await session.execute(
                select(Order.table_id, Order.status).where(
                    Order.tenant_id == current_user.tenant_id,
                    Order.bill_id.is_(None),
                    Order.status.in_(_ACTIVE_TABLE_ORDER_STATUSES),
                )
            )
        ).all()

        active_counts: dict[UUID, int] = defaultdict(int)
        ready_counts: dict[UUID, int] = defaultdict(int)
        unready_counts: dict[UUID, int] = defaultdict(int)
        for tbl_id, ord_status in order_status_rows:
            active_counts[tbl_id] += 1
            if ord_status == OrderStatus.READY.value:
                ready_counts[tbl_id] += 1
            elif ord_status in _UNREADY_ORDER_STATUSES:
                unready_counts[tbl_id] += 1

        for table in table_rows:
            tables_out.append(
                SnapshotTableOut(
                    id=table.id,
                    table_number=table.table_number,
                    name=table.name,
                    capacity=table.capacity,
                    status=TableStatus(table.status),
                    qr_version=table.qr_version,
                    active_order_count=active_counts[table.id],
                    ready_order_count=ready_counts[table.id],
                    unready_order_count=unready_counts[table.id],
                    updated_at=table.updated_at or now,
                )
            )

    if include_menu:
        menu_rows = (
            await session.execute(
                select(MenuItem)
                .where(MenuItem.tenant_id == current_user.tenant_id)
                .order_by(MenuItem.category.asc(), MenuItem.name.asc(), MenuItem.id.asc())
            )
        ).scalars().all()

        for item in menu_rows:
            menu_out.append(
                SnapshotMenuItemOut(
                    id=item.id,
                    name=item.name,
                    category=item.category,
                    description=item.description,
                    price=format_money(item.price),
                    stock_qty=item.stock_qty,
                    is_available=item.is_available,
                    is_sold_out=(not item.is_available) or (item.stock_qty <= 0),
                    updated_at=item.updated_at or now,
                )
            )

    if include_kds_orders or include_ready_orders:
        target_statuses: list[str] = []
        if include_kds_orders:
            target_statuses.extend([OrderStatus.PENDING.value, OrderStatus.PREPARING.value])
        if include_ready_orders:
            target_statuses.append(OrderStatus.READY.value)

        order_rows = (
            await session.execute(
                select(Order, RestaurantTable)
                .join(RestaurantTable, Order.table_id == RestaurantTable.id)
                .options(selectinload(Order.items))
                .where(
                    Order.tenant_id == current_user.tenant_id,
                    Order.bill_id.is_(None),
                    Order.status.in_(tuple(target_statuses)),
                )
                .order_by(Order.created_at.asc(), Order.id.asc())
            )
        ).all()

        for order, table in order_rows:
            card = _serialize_order_card(order, table)
            if include_kds_orders and order.status in _UNREADY_ORDER_STATUSES:
                kds_orders_out.append(card)
            elif include_ready_orders and order.status == OrderStatus.READY.value:
                ready_orders_out.append(card)

    response.headers["Cache-Control"] = "no-store"
    return RealtimeSnapshotResponse(
        tenant_id=current_user.tenant_id,
        role=current_user.role,
        channels=resolved_channels,
        synced_at=now,
        tables=tables_out,
        menu_items=menu_out,
        kds_orders=kds_orders_out,
        ready_orders=ready_orders_out,
    )
