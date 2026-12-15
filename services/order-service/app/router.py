"""Waiter/Manager order creation routes with atomic stock reservation & events (Day 07-08)."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from shared.audit import AuditAction, write_audit_log
from shared.auth import CurrentUser, require_waiter_or_manager
from shared.db import get_tenant_db_session
from shared.models import (
    MenuItem,
    Order,
    OrderItem,
    OrderSource,
    OrderStatus,
    RestaurantTable,
    TableStatus,
    Tenant,
)
from shared.redis_client import (
    enqueue_stock_deduction,
    invalidate_menu_cache,
    kds_channel,
    publish_event,
    tables_channel,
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
from .schemas import OrderCreate, OrderItemIn, OrderItemOut, OrderOut, format_money

router = APIRouter(prefix="/api/v1/orders", tags=["orders"])

MONEY_QUANT = Decimal("0.01")

_RESERVE_STOCK_SQL = text(
    """
    UPDATE menu_items
    SET stock_qty = stock_qty - :qty,
        updated_at = :now
    WHERE id = :item_id
      AND tenant_id = :tenant_id
      AND is_available = TRUE
      AND stock_qty >= :qty
    RETURNING id, name, price, stock_qty
    """
)


class SoldOutError(Exception):
    """Raised when an ordered menu item lacks stock or availability to force rollback."""

    def __init__(self, menu_item_id: UUID) -> None:
        self.menu_item_id = menu_item_id
        super().__init__(f"Menu item {menu_item_id} is sold out")


@dataclass(frozen=True, slots=True)
class _ReservedMenuItem:
    id: UUID
    name: str
    price: Decimal
    remaining_stock: int


def _format_utc_z(dt: datetime) -> str:
    aware = dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return aware.astimezone(UTC).isoformat().replace("+00:00", "Z")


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


async def create_tenant_order(
    *,
    session: AsyncSession,
    request: Request,
    settings: OrderServiceSettings,
    tenant_id: UUID,
    table_id: UUID,
    items: Sequence[OrderItemIn],
    source: OrderSource,
    created_by_user_id: UUID | None,
    response_message: str,
    idempotency_endpoint: str,
    table: RestaurantTable | None = None,
    currency: str | None = None,
) -> OrderOut | JSONResponse:
    """Persist an order with NFR-8 idempotency, atomic stock reservation, audit, and events."""
    idempotency_key = _resolve_idempotency_key(request)
    request_hash = canonical_order_request_hash(
        endpoint=idempotency_endpoint,
        table_id=table_id,
        items=items,
    )

    await acquire_idempotency_lock(session, tenant_id, idempotency_key)
    existing_record = await get_idempotency_record(
        session,
        tenant_id,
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

    resolved_table = table
    if resolved_table is None:
        resolved_table = (
            await session.execute(
                select(RestaurantTable)
                .where(
                    RestaurantTable.id == table_id,
                    RestaurantTable.tenant_id == tenant_id,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if resolved_table is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Table not found.",
            )

    total_qty_by_item: dict[UUID, int] = defaultdict(int)
    for item_in in items:
        total_qty_by_item[item_in.menu_item_id] += item_in.quantity

    now = datetime.now(UTC)
    reserved_by_id: dict[UUID, _ReservedMenuItem] = {}
    stock_job_items: list[dict[str, Any]] = []

    # Reserve stock in deterministic ascending menu_item_id order to avoid deadlocks (§5.3).
    for item_id, total_qty in sorted(total_qty_by_item.items(), key=lambda pair: str(pair[0])):
        reserve_res = await session.execute(
            _RESERVE_STOCK_SQL,
            {
                "item_id": item_id,
                "tenant_id": tenant_id,
                "qty": total_qty,
                "now": now,
            },
        )
        reserved_row = reserve_res.mappings().first()
        if reserved_row is None:
            existing_item_id = (
                await session.execute(
                    select(MenuItem.id).where(
                        MenuItem.id == item_id,
                        MenuItem.tenant_id == tenant_id,
                    )
                )
            ).scalar_one_or_none()
            if existing_item_id is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Menu item not found.",
                )
            raise SoldOutError(item_id)

        remaining_stock = int(reserved_row["stock_qty"])
        reserved_item = _ReservedMenuItem(
            id=UUID(str(reserved_row["id"])),
            name=str(reserved_row["name"]),
            price=Decimal(reserved_row["price"]),
            remaining_stock=remaining_stock,
        )
        reserved_by_id[reserved_item.id] = reserved_item
        stock_job_items.append(
            {
                "menu_item_id": str(reserved_item.id),
                "quantity": total_qty,
                "remaining_stock": remaining_stock,
            }
        )

    resolved_currency = currency
    if resolved_currency is None:
        db_currency = (
            await session.execute(select(Tenant.currency).where(Tenant.id == tenant_id))
        ).scalar_one_or_none()
        resolved_currency = str(db_currency) if db_currency else settings.default_currency

    order_id = uuid4()
    subtotal = Decimal("0.00")
    order_items_out: list[OrderItemOut] = []
    order_item_models: list[OrderItem] = []
    kds_items: list[dict[str, Any]] = []

    for item_in in items:
        reserved_item = reserved_by_id[item_in.menu_item_id]
        unit_price = reserved_item.price.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        line_total = (unit_price * item_in.quantity).quantize(
            MONEY_QUANT,
            rounding=ROUND_HALF_UP,
        )
        subtotal = (subtotal + line_total).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

        order_item_models.append(
            OrderItem(
                id=uuid4(),
                tenant_id=tenant_id,
                order_id=order_id,
                menu_item_id=reserved_item.id,
                item_name=reserved_item.name,
                quantity=item_in.quantity,
                unit_price=unit_price,
                line_total=line_total,
                notes=item_in.notes,
                created_at=now,
            )
        )
        order_items_out.append(
            OrderItemOut(
                menu_item_id=reserved_item.id,
                name=reserved_item.name,
                quantity=item_in.quantity,
                unit_price=format_money(unit_price),
                line_total=format_money(line_total),
                notes=item_in.notes,
            )
        )
        kds_items.append(
            {
                "menu_item_id": str(reserved_item.id),
                "name": reserved_item.name,
                "quantity": item_in.quantity,
                "notes": item_in.notes,
            }
        )

    resolved_table.status = TableStatus.AWAITING_ORDER.value
    resolved_table.updated_at = now

    order = Order(
        id=order_id,
        tenant_id=tenant_id,
        table_id=resolved_table.id,
        created_by_user_id=created_by_user_id,
        source=source.value,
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
        tenant_id=tenant_id,
        table_id=resolved_table.id,
        table_number=resolved_table.table_number,
        table_name=resolved_table.name,
        source=source,
        status=OrderStatus.PENDING,
        items=order_items_out,
        subtotal=format_money(subtotal),
        currency=str(resolved_currency),
        message=response_message,
        created_at=now,
    )

    await save_idempotency_record(
        session,
        tenant_id=tenant_id,
        key=idempotency_key,
        endpoint=idempotency_endpoint,
        request_hash=request_hash,
        response_status=status.HTTP_201_CREATED,
        response_body=order_out.model_dump(mode="json"),
        ttl_hours=settings.idempotency_ttl_hours,
        now=now,
    )

    await write_audit_log(
        session,
        tenant_id=tenant_id,
        action=AuditAction.ORDER_CREATED,
        entity_type="order",
        entity_id=order_id,
        user_id=created_by_user_id,
        metadata={
            "table_id": str(resolved_table.id),
            "table_number": resolved_table.table_number,
            "source": source.value,
            "item_count": len(order_item_models),
            "subtotal": format_money(subtotal),
        },
    )
    await session.flush()
    # Commit before emitting Redis events/queue jobs or returning 201 so workers
    # and subsequent HTTP reads observe the persisted order and audit rows.
    if hasattr(session, "commit"):
        await session.commit()

    redis_client = getattr(request.app.state, "redis", None)
    if redis_client is not None:
        timestamp_z = _format_utc_z(now)
        await publish_event(
            redis_client,
            kds_channel(tenant_id),
            {
                "event": "new_order",
                "tenant_id": str(tenant_id),
                "order_id": str(order_id),
                "table_id": str(resolved_table.id),
                "table_number": resolved_table.table_number,
                "table_name": resolved_table.name,
                "source": source.value,
                "status": OrderStatus.PENDING.value,
                "items": kds_items,
                "created_at": timestamp_z,
            },
        )
        await publish_event(
            redis_client,
            tables_channel(tenant_id),
            {
                "event": "table_status_changed",
                "tenant_id": str(tenant_id),
                "table_id": str(resolved_table.id),
                "table_number": resolved_table.table_number,
                "status": TableStatus.AWAITING_ORDER.value,
                "timestamp": timestamp_z,
            },
        )
        await enqueue_stock_deduction(
            redis_client,
            {
                "job_id": str(uuid4()),
                "tenant_id": str(tenant_id),
                "order_id": str(order_id),
                "items": stock_job_items,
                "created_at": timestamp_z,
                "attempt": 1,
            },
        )
        await invalidate_menu_cache(redis_client, tenant_id)

    return order_out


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
    return await create_tenant_order(
        session=session,
        request=request,
        settings=settings,
        tenant_id=current_user.tenant_id,
        table_id=body.table_id,
        items=body.items,
        source=OrderSource.WAITER,
        created_by_user_id=current_user.id,
        response_message="Order sent to kitchen",
        idempotency_endpoint="/api/v1/orders",
    )
