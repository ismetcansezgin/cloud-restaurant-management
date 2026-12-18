"""Menu CRUD routes with Redis caching and tenant RLS isolation (FR-7)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.audit import AuditAction, write_audit_log
from shared.auth import CurrentUser, get_current_user, require_manager
from shared.db import get_tenant_db_session
from shared.models import MenuItem, StockLedger, Tenant
from shared.redis_client import (
    get_cached_menu,
    invalidate_menu_cache,
    publish_event,
    set_cached_menu,
    tables_channel,
)

from .config import MenuStockServiceSettings
from .schemas import (
    MenuItemCreateRequest,
    MenuItemOut,
    MenuItemStockOut,
    MenuItemStockUpdateRequest,
    MenuItemUpdateRequest,
    MenuListResponse,
    format_price,
)

router = APIRouter(prefix="/api/v1/menu", tags=["menu"])


def _serialize_menu_item(item: MenuItem, currency: str) -> dict[str, Any]:
    updated_at = item.updated_at or datetime.now(UTC)
    return {
        "id": str(item.id),
        "name": item.name,
        "category": item.category,
        "description": item.description,
        "price": format_price(item.price),
        "currency": currency,
        "stock_qty": item.stock_qty,
        "is_available": item.is_available,
        "is_sold_out": item.stock_qty <= 0 or not item.is_available,
        "updated_at": updated_at.isoformat(),
    }


async def _get_tenant_currency(
    session: AsyncSession,
    tenant_id: UUID,
    default_currency: str,
) -> str:
    currency = (
        await session.execute(select(Tenant.currency).where(Tenant.id == tenant_id))
    ).scalar_one_or_none()
    return str(currency) if currency else default_currency


@router.get("", response_model=MenuListResponse, status_code=status.HTTP_200_OK)
async def list_menu_items(
    request: Request,
    response: Response,
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_tenant_db_session)],
    category: Annotated[str | None, Query()] = None,
    available_only: Annotated[bool, Query()] = False,
) -> MenuListResponse:
    """List tenant menu items using Redis cache (`tenant:{id}:menu`) with optional filters."""
    response.headers["Cache-Control"] = "no-store"
    settings: MenuStockServiceSettings = (
        getattr(request.app.state, "settings", None) or MenuStockServiceSettings()
    )
    redis_client = getattr(request.app.state, "redis", None)

    cached_items: list[dict[str, Any]] | None = None
    if redis_client is not None:
        cached_items = await get_cached_menu(redis_client, current_user.tenant_id)

    if cached_items is None:
        currency = await _get_tenant_currency(
            session,
            current_user.tenant_id,
            settings.default_currency,
        )
        rows = (
            await session.execute(
                select(MenuItem)
                .where(MenuItem.tenant_id == current_user.tenant_id)
                .order_by(MenuItem.category.asc(), MenuItem.name.asc())
            )
        ).scalars().all()
        cached_items = [_serialize_menu_item(item, currency) for item in rows]
        if redis_client is not None:
            await set_cached_menu(
                redis_client,
                current_user.tenant_id,
                cached_items,
                ttl_seconds=settings.menu_cache_ttl_seconds,
            )

    filtered = cached_items
    if category is not None and category.strip():
        target_category = category.strip().lower()
        filtered = [
            item
            for item in filtered
            if item["category"].strip().lower() == target_category
        ]
    if available_only:
        filtered = [item for item in filtered if not item["is_sold_out"]]

    return MenuListResponse(items=[MenuItemOut.model_validate(item) for item in filtered])


@router.post("", response_model=MenuItemOut, status_code=status.HTTP_201_CREATED)
async def create_menu_item(
    body: MenuItemCreateRequest,
    request: Request,
    current_user: Annotated[CurrentUser, Depends(require_manager)],
    session: Annotated[AsyncSession, Depends(get_tenant_db_session)],
) -> MenuItemOut:
    """Create a new menu item inside the manager's tenant and invalidate menu cache."""
    settings: MenuStockServiceSettings = (
        getattr(request.app.state, "settings", None) or MenuStockServiceSettings()
    )
    currency = await _get_tenant_currency(
        session,
        current_user.tenant_id,
        settings.default_currency,
    )

    now = datetime.now(UTC)
    item = MenuItem(
        tenant_id=current_user.tenant_id,
        name=body.name,
        category=body.category,
        description=body.description,
        price=body.price,
        stock_qty=body.stock_qty,
        is_available=body.is_available,
        created_at=now,
        updated_at=now,
    )
    session.add(item)
    await session.flush()
    result = MenuItemOut.model_validate(_serialize_menu_item(item, currency))
    if hasattr(session, "commit"):
        await session.commit()

    redis_client = getattr(request.app.state, "redis", None)
    if redis_client is not None:
        await invalidate_menu_cache(redis_client, current_user.tenant_id)

    return result


@router.patch("/{item_id}", response_model=MenuItemOut, status_code=status.HTTP_200_OK)
async def update_menu_item(
    item_id: UUID,
    body: MenuItemUpdateRequest,
    request: Request,
    current_user: Annotated[CurrentUser, Depends(require_manager)],
    session: Annotated[AsyncSession, Depends(get_tenant_db_session)],
) -> MenuItemOut:
    """Update menu item details/price/availability and invalidate tenant menu cache."""
    settings: MenuStockServiceSettings = (
        getattr(request.app.state, "settings", None) or MenuStockServiceSettings()
    )
    item = (
        await session.execute(
            select(MenuItem).where(
                MenuItem.id == item_id,
                MenuItem.tenant_id == current_user.tenant_id,
            )
        )
    ).scalar_one_or_none()

    if item is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Menu item not found.",
        )

    previous_is_available = item.is_available
    updates = body.model_dump(exclude_unset=True)
    for field, value in updates.items():
        setattr(item, field, value)
    now = datetime.now(UTC)
    item.updated_at = now
    await session.flush()

    currency = await _get_tenant_currency(
        session,
        current_user.tenant_id,
        settings.default_currency,
    )
    result = MenuItemOut.model_validate(_serialize_menu_item(item, currency))
    availability_changed = item.is_available != previous_is_available
    stock_event = {
        "event": "stock_updated",
        "tenant_id": str(current_user.tenant_id),
        "menu_item_id": str(item.id),
        "stock_qty": item.stock_qty,
        "is_sold_out": item.stock_qty <= 0 or not item.is_available,
        "timestamp": now,
    }
    if hasattr(session, "commit"):
        await session.commit()

    redis_client = getattr(request.app.state, "redis", None)
    if redis_client is not None:
        await invalidate_menu_cache(redis_client, current_user.tenant_id)
        if availability_changed and callable(getattr(redis_client, "publish", None)):
            await publish_event(
                redis_client,
                tables_channel(current_user.tenant_id),
                stock_event,
            )

    return result


@router.patch(
    "/{item_id}/stock",
    response_model=MenuItemStockOut,
    status_code=status.HTTP_200_OK,
)
async def update_menu_item_stock(
    item_id: UUID,
    body: MenuItemStockUpdateRequest,
    request: Request,
    current_user: Annotated[CurrentUser, Depends(require_manager)],
    session: Annotated[AsyncSession, Depends(get_tenant_db_session)],
) -> MenuItemStockOut:
    """Update menu item stock, log ledger & audit rows, clear cache, and publish event (FR-6)."""
    item = (
        await session.execute(
            select(MenuItem).where(
                MenuItem.id == item_id,
                MenuItem.tenant_id == current_user.tenant_id,
            )
        )
    ).scalar_one_or_none()

    if item is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Menu item not found.",
        )

    previous_stock = item.stock_qty
    delta_qty = body.stock_qty - previous_stock
    now = datetime.now(UTC)

    item.stock_qty = body.stock_qty
    item.updated_at = now

    session.add(
        StockLedger(
            tenant_id=current_user.tenant_id,
            job_id=None,
            order_id=None,
            menu_item_id=item.id,
            delta_qty=delta_qty,
            remaining_stock=body.stock_qty,
            reason=body.reason,
            created_by_user_id=current_user.id,
            created_at=now,
        )
    )
    await session.flush()

    await write_audit_log(
        session,
        tenant_id=current_user.tenant_id,
        action=AuditAction.STOCK_UPDATED,
        entity_type="menu_item",
        entity_id=item.id,
        user_id=current_user.id,
        metadata={
            "previous_stock": previous_stock,
            "stock_qty": body.stock_qty,
            "delta_qty": delta_qty,
            "reason": body.reason,
        },
    )

    is_sold_out = item.stock_qty <= 0 or not item.is_available
    result = MenuItemStockOut(
        id=item.id,
        name=item.name,
        stock_qty=item.stock_qty,
        is_available=item.is_available,
        is_sold_out=is_sold_out,
        updated_at=now,
    )
    stock_event = {
        "event": "stock_updated",
        "tenant_id": str(current_user.tenant_id),
        "menu_item_id": str(item.id),
        "stock_qty": item.stock_qty,
        "is_sold_out": is_sold_out,
        "timestamp": now,
    }
    await session.flush()
    if hasattr(session, "commit"):
        await session.commit()

    redis_client = getattr(request.app.state, "redis", None)
    if redis_client is not None:
        await invalidate_menu_cache(redis_client, current_user.tenant_id)
        await publish_event(
            redis_client,
            tables_channel(current_user.tenant_id),
            stock_event,
        )

    return result
