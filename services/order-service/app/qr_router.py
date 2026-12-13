"""Customer QR self-ordering routes (Day 11, FR-4, US-3, docs/api-contract.md §5.5)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from shared.db import _resolve_session_factory, set_tenant_context
from shared.models import MenuItem, Order, OrderSource, OrderStatus, RestaurantTable, Tenant
from shared.redis_client import get_cached_menu, set_cached_menu
from shared.security import QRTokenPayload, TokenError, decode_qr_token

from .config import OrderServiceSettings
from .router import create_tenant_order
from .schemas import (
    OrderItemOut,
    OrderOut,
    QrMenuItemOut,
    QrMenuResponse,
    QrOrderCreate,
    QrOrderStatusOut,
    format_money,
)

router = APIRouter(prefix="/api/v1/qr", tags=["qr"])

INVALID_QR_TOKEN_DETAIL = (
    "This table QR code is invalid or has expired. Please ask your waiter for assistance."
)
QR_RATE_LIMIT_DETAIL = (
    "Too many order requests from this device. Please wait a moment before ordering again."
)


@dataclass(frozen=True, slots=True)
class _QrTableContext:
    payload: QRTokenPayload
    tenant: Tenant
    table: RestaurantTable
    settings: OrderServiceSettings


def _get_order_settings(request: Request) -> OrderServiceSettings:
    return getattr(request.app.state, "settings", None) or OrderServiceSettings()


def _resolve_client_ip(request: Request) -> str:
    forwarded_for = request.headers.get("X-Forwarded-For", "").strip()
    if forwarded_for:
        first_hop = forwarded_for.split(",", maxsplit=1)[0].strip()
        if first_hop:
            return first_hop
    real_ip = request.headers.get("X-Real-IP", "").strip()
    if real_ip:
        return real_ip
    if request.client is not None and request.client.host:
        return request.client.host
    return "unknown"


def _qr_order_rate_limit_key(client_ip: str, tenant_id: UUID, table_id: UUID) -> str:
    return f"qr_order_rl:{client_ip}:{tenant_id}:{table_id}"


async def _enforce_qr_order_rate_limit(
    request: Request,
    *,
    settings: OrderServiceSettings,
    tenant_id: UUID,
    table_id: UUID,
) -> JSONResponse | None:
    redis_client = getattr(request.app.state, "redis", None)
    if redis_client is None or not hasattr(redis_client, "incr"):
        return None

    client_ip = _resolve_client_ip(request)
    rate_key = _qr_order_rate_limit_key(client_ip, tenant_id, table_id)
    window_seconds = settings.qr_order_rate_limit_window_seconds
    attempts = int(await redis_client.incr(rate_key))
    if attempts == 1 and hasattr(redis_client, "expire"):
        await redis_client.expire(rate_key, window_seconds)

    if attempts > settings.qr_order_rate_limit_max_requests:
        retry_after = window_seconds
        if hasattr(redis_client, "ttl"):
            remaining_ttl = int(await redis_client.ttl(rate_key))
            if remaining_ttl > 0:
                retry_after = remaining_ttl
            elif remaining_ttl == -1 and hasattr(redis_client, "expire"):
                await redis_client.expire(rate_key, window_seconds)
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content={"detail": QR_RATE_LIMIT_DETAIL},
            headers={"Retry-After": str(retry_after)},
        )
    return None


def verify_qr_token_signature(token: str, request: Request) -> QRTokenPayload:
    """Decode and verify a signed table QR token before acquiring a DB connection."""
    settings = _get_order_settings(request)
    try:
        qr_payload = decode_qr_token(token, settings=settings)
    except TokenError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=INVALID_QR_TOKEN_DETAIL,
        ) from exc
    if qr_payload.typ != "table_qr":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=INVALID_QR_TOKEN_DETAIL,
        )
    return qr_payload


async def get_qr_tenant_db_session(
    request: Request,
    qr_payload: Annotated[QRTokenPayload, Depends(verify_qr_token_signature)],
) -> AsyncIterator[AsyncSession]:
    """Open an AsyncSession bound to the verified QR token's `tenant_id` via RLS."""
    factory = _resolve_session_factory(request)
    async with factory() as session:
        async with session.begin():
            await set_tenant_context(session, qr_payload.tenant_id)
            yield session


async def resolve_qr_context(
    request: Request,
    qr_payload: Annotated[QRTokenPayload, Depends(verify_qr_token_signature)],
    session: Annotated[AsyncSession, Depends(get_qr_tenant_db_session)],
) -> _QrTableContext:
    """Confirm active tenant, table existence, and `tables.qr_version == token.qr_version`."""
    settings = _get_order_settings(request)
    tenant = (
        await session.execute(
            select(Tenant).where(
                Tenant.id == qr_payload.tenant_id,
                Tenant.is_active.is_(True),
            )
        )
    ).scalar_one_or_none()
    if tenant is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=INVALID_QR_TOKEN_DETAIL,
        )

    table = (
        await session.execute(
            select(RestaurantTable).where(
                RestaurantTable.id == qr_payload.table_id,
                RestaurantTable.tenant_id == qr_payload.tenant_id,
            )
        )
    ).scalar_one_or_none()
    if table is None or table.qr_version != qr_payload.qr_version:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=INVALID_QR_TOKEN_DETAIL,
        )

    return _QrTableContext(
        payload=qr_payload,
        tenant=tenant,
        table=table,
        settings=settings,
    )


def _serialize_menu_cache_item(item: MenuItem, currency: str) -> dict[str, Any]:
    """Match `menu-stock-service` Redis cache shape (`tenant:{tenant_id}:menu`)."""
    updated_at = item.updated_at or datetime.now(UTC)
    return {
        "id": str(item.id),
        "name": item.name,
        "category": item.category,
        "description": item.description,
        "price": format_money(item.price),
        "currency": currency,
        "stock_qty": item.stock_qty,
        "is_available": item.is_available,
        "is_sold_out": item.stock_qty <= 0 or not item.is_available,
        "updated_at": updated_at.isoformat(),
    }


def _project_qr_menu_item(raw: dict[str, Any]) -> QrMenuItemOut:
    """Strip internal staff fields (`stock_qty`, `is_available`, `updated_at`) for QR menu."""
    is_sold_out = raw.get("is_sold_out")
    if is_sold_out is None:
        is_sold_out = int(raw.get("stock_qty", 0)) <= 0 or not bool(raw.get("is_available", True))
    return QrMenuItemOut(
        id=UUID(str(raw["id"])),
        name=str(raw["name"]),
        category=str(raw["category"]),
        description=raw.get("description"),
        price=format_money(raw["price"]),
        is_sold_out=bool(is_sold_out),
    )


@router.get("/{token}/menu", response_model=QrMenuResponse, status_code=status.HTTP_200_OK)
async def get_qr_menu(
    request: Request,
    context: Annotated[_QrTableContext, Depends(resolve_qr_context)],
    session: Annotated[AsyncSession, Depends(get_qr_tenant_db_session)],
) -> QrMenuResponse:
    """Return customer-safe menu from Redis `tenant:{tid}:menu` cache (or DB on cache miss)."""
    currency = context.tenant.currency or context.settings.default_currency
    redis_client = getattr(request.app.state, "redis", None)

    cached_items: list[dict[str, Any]] | None = None
    if redis_client is not None:
        cached_items = await get_cached_menu(redis_client, context.tenant.id)

    if cached_items is None:
        rows = (
            await session.execute(
                select(MenuItem)
                .where(MenuItem.tenant_id == context.tenant.id)
                .order_by(MenuItem.category.asc(), MenuItem.name.asc())
            )
        ).scalars().all()
        cached_items = [_serialize_menu_cache_item(item, currency) for item in rows]
        if redis_client is not None:
            await set_cached_menu(
                redis_client,
                context.tenant.id,
                cached_items,
                ttl_seconds=context.settings.menu_cache_ttl_seconds,
            )

    return QrMenuResponse(
        tenant_name=context.tenant.name,
        table_id=context.table.id,
        table_number=context.table.table_number,
        table_name=context.table.name,
        currency=currency,
        items=[_project_qr_menu_item(item) for item in cached_items],
    )


@router.post("/{token}/orders", response_model=OrderOut, status_code=status.HTTP_201_CREATED)
async def place_qr_order(
    body: QrOrderCreate,
    request: Request,
    context: Annotated[_QrTableContext, Depends(resolve_qr_context)],
    session: Annotated[AsyncSession, Depends(get_qr_tenant_db_session)],
) -> OrderOut | JSONResponse:
    """Submit a customer QR order with rate limiting, idempotency, and atomic stock guard."""
    rate_limit_response = await _enforce_qr_order_rate_limit(
        request,
        settings=context.settings,
        tenant_id=context.tenant.id,
        table_id=context.table.id,
    )
    if rate_limit_response is not None:
        return rate_limit_response

    currency = context.tenant.currency or context.settings.default_currency
    return await create_tenant_order(
        session=session,
        request=request,
        settings=context.settings,
        tenant_id=context.tenant.id,
        table_id=context.table.id,
        items=body.items,
        source=OrderSource.QR,
        created_by_user_id=None,
        response_message="Your order has been sent to the kitchen",
        idempotency_endpoint="/api/v1/qr/orders",
        table=context.table,
        currency=currency,
    )


@router.get(
    "/{token}/orders/{order_id}",
    response_model=QrOrderStatusOut,
    status_code=status.HTTP_200_OK,
)
async def get_qr_order_status(
    order_id: UUID,
    context: Annotated[_QrTableContext, Depends(resolve_qr_context)],
    session: Annotated[AsyncSession, Depends(get_qr_tenant_db_session)],
) -> QrOrderStatusOut:
    """Customer order status poll fallback scoped strictly to `(tenant_id, table_id)`."""
    order = (
        await session.execute(
            select(Order)
            .options(selectinload(Order.items))
            .where(
                Order.id == order_id,
                Order.tenant_id == context.tenant.id,
                Order.table_id == context.table.id,
            )
        )
    ).scalar_one_or_none()
    if order is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found.",
        )

    sorted_items = sorted(order.items, key=lambda item: (item.created_at, item.id))
    return QrOrderStatusOut(
        order_id=order.id,
        status=OrderStatus(order.status),
        items=[
            OrderItemOut(
                menu_item_id=item.menu_item_id,
                name=item.item_name,
                quantity=item.quantity,
                unit_price=format_money(item.unit_price),
                line_total=format_money(item.line_total),
                notes=item.notes,
            )
            for item in sorted_items
        ],
        updated_at=order.updated_at,
    )
