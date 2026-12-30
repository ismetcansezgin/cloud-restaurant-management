"""Table plan CRUD and signed rotatable QR token routes (FR-4, FR-5, FR-7)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from shared.audit import AuditAction, write_audit_log
from shared.auth import CurrentUser, require_manager, require_roles, require_waiter_or_manager
from shared.db import get_tenant_db_session
from shared.models import Order, OrderStatus, RestaurantTable, TableStatus, UserRole
from shared.redis_client import publish_event, tables_channel
from shared.security import create_qr_token, decode_qr_token

from .config import MenuStockServiceSettings
from .schemas import (
    TableCreateRequest,
    TableListResponse,
    TableOut,
    TableQrTokenResponse,
    TableUpdateRequest,
)

router = APIRouter(prefix="/api/v1/tables", tags=["tables"])

require_tables_reader = require_roles(
    UserRole.WAITER,
    UserRole.CASHIER,
    UserRole.MANAGER,
)
_QR_LINK_ROLES: frozenset[UserRole] = frozenset({UserRole.WAITER, UserRole.MANAGER})
ACTIVE_UNPAID_ORDER_STATUSES: tuple[str, ...] = (
    OrderStatus.PENDING.value,
    OrderStatus.PREPARING.value,
    OrderStatus.READY.value,
    OrderStatus.DELIVERED.value,
)


def _to_table_out(
    table: RestaurantTable,
    *,
    settings: MenuStockServiceSettings | None = None,
    include_qr_link: bool = False,
) -> TableOut:
    updated_at = table.updated_at or datetime.now(UTC)
    qr_path: str | None = None
    if include_qr_link:
        cfg = settings or MenuStockServiceSettings()
        qr_token = create_qr_token(
            tenant_id=table.tenant_id,
            table_id=table.id,
            table_number=table.table_number,
            qr_version=table.qr_version,
            settings=cfg,
        )
        qr_path = f"/qr/{qr_token}"
    return TableOut(
        id=table.id,
        table_number=table.table_number,
        name=table.name,
        capacity=table.capacity,
        status=TableStatus(table.status),
        qr_version=table.qr_version,
        qr_path=qr_path,
        updated_at=updated_at,
    )


def _build_qr_response(
    table: RestaurantTable,
    settings: MenuStockServiceSettings,
) -> TableQrTokenResponse:
    qr_token = create_qr_token(
        tenant_id=table.tenant_id,
        table_id=table.id,
        table_number=table.table_number,
        qr_version=table.qr_version,
        settings=settings,
    )
    decoded = decode_qr_token(qr_token, settings=settings)
    expires_at = datetime.fromtimestamp(decoded.exp, tz=UTC)
    return TableQrTokenResponse(
        table_id=table.id,
        table_number=table.table_number,
        table_name=table.name,
        qr_version=table.qr_version,
        qr_token=qr_token,
        qr_path=f"/qr/{qr_token}",
        expires_at=expires_at,
    )


@router.get("", response_model=TableListResponse, status_code=status.HTTP_200_OK)
async def list_tables(
    request: Request,
    response: Response,
    current_user: Annotated[CurrentUser, Depends(require_tables_reader)],
    session: Annotated[AsyncSession, Depends(get_tenant_db_session)],
) -> TableListResponse:
    """List dining tables for the caller's tenant sorted by table number."""
    settings: MenuStockServiceSettings = (
        getattr(request.app.state, "settings", None) or MenuStockServiceSettings()
    )
    rows = (
        await session.execute(
            select(RestaurantTable)
            .where(RestaurantTable.tenant_id == current_user.tenant_id)
            .order_by(RestaurantTable.table_number.asc(), RestaurantTable.id.asc())
        )
    ).scalars().all()
    response.headers["Cache-Control"] = "no-store"
    include_qr_link = current_user.role in _QR_LINK_ROLES
    return TableListResponse(
        items=[
            _to_table_out(table, settings=settings, include_qr_link=include_qr_link)
            for table in rows
        ]
    )


@router.post("", response_model=TableOut, status_code=status.HTTP_201_CREATED)
async def create_table(
    body: TableCreateRequest,
    request: Request,
    current_user: Annotated[CurrentUser, Depends(require_manager)],
    session: Annotated[AsyncSession, Depends(get_tenant_db_session)],
) -> TableOut:
    """Create a new dining table inside the manager's tenant."""
    settings: MenuStockServiceSettings = (
        getattr(request.app.state, "settings", None) or MenuStockServiceSettings()
    )
    existing = (
        await session.execute(
            select(RestaurantTable).where(
                RestaurantTable.tenant_id == current_user.tenant_id,
                RestaurantTable.table_number == body.table_number,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A table with this table number already exists.",
        )

    now = datetime.now(UTC)
    table = RestaurantTable(
        tenant_id=current_user.tenant_id,
        table_number=body.table_number,
        name=body.name,
        capacity=body.capacity,
        status=TableStatus.EMPTY.value,
        qr_version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(table)
    try:
        await session.flush()
    except IntegrityError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A table with this table number already exists.",
        ) from exc

    return _to_table_out(table, settings=settings, include_qr_link=True)


@router.patch("/{table_id}", response_model=TableOut, status_code=status.HTTP_200_OK)
async def update_table(
    table_id: UUID,
    body: TableUpdateRequest,
    request: Request,
    current_user: Annotated[CurrentUser, Depends(require_waiter_or_manager)],
    session: Annotated[AsyncSession, Depends(get_tenant_db_session)],
) -> TableOut:
    """Update table details or status (waiters may only update status) and publish changes."""
    settings: MenuStockServiceSettings = (
        getattr(request.app.state, "settings", None) or MenuStockServiceSettings()
    )
    updates = body.model_dump(exclude_unset=True)
    if current_user.role == UserRole.WAITER and (set(updates.keys()) - {"status"}):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Waiters can only update table status.",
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

    previous_status = table.status
    requested_status = updates.get("status")
    if (
        isinstance(requested_status, TableStatus)
        and requested_status == TableStatus.EMPTY
        and previous_status != TableStatus.EMPTY.value
    ):
        open_order_id = (
            await session.execute(
                select(Order.id)
                .where(
                    Order.tenant_id == current_user.tenant_id,
                    Order.table_id == table.id,
                    Order.bill_id.is_(None),
                    Order.status.in_(ACTIVE_UNPAID_ORDER_STATUSES),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if open_order_id is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "Cannot mark table empty while it has active unpaid orders. "
                    "Cancel or close open orders first."
                ),
            )

    now = datetime.now(UTC)
    for field, value in updates.items():
        if field == "status" and isinstance(value, TableStatus):
            setattr(table, field, value.value)
        else:
            setattr(table, field, value)
    table.updated_at = now
    await session.flush()
    result = _to_table_out(table, settings=settings, include_qr_link=True)
    status_changed = table.status != previous_status
    event_payload = {
        "event": "table_status_changed",
        "tenant_id": str(current_user.tenant_id),
        "table_id": str(table.id),
        "table_number": table.table_number,
        "status": table.status,
        "timestamp": now,
    }
    if hasattr(session, "commit"):
        await session.commit()

    redis_client = getattr(request.app.state, "redis", None)
    if status_changed and redis_client is not None:
        await publish_event(
            redis_client,
            tables_channel(current_user.tenant_id),
            event_payload,
        )

    return result


@router.get(
    "/{table_id}/qr-token",
    response_model=TableQrTokenResponse,
    status_code=status.HTTP_200_OK,
)
async def get_table_qr_token(
    table_id: UUID,
    request: Request,
    response: Response,
    current_user: Annotated[CurrentUser, Depends(require_waiter_or_manager)],
    session: Annotated[AsyncSession, Depends(get_tenant_db_session)],
) -> TableQrTokenResponse:
    """Issue a signed table QR token scoped to tenant, table, and current qr_version."""
    settings: MenuStockServiceSettings = (
        getattr(request.app.state, "settings", None) or MenuStockServiceSettings()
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

    result = _build_qr_response(table, settings)
    if hasattr(session, "commit"):
        await session.commit()
    response.headers["Cache-Control"] = "no-store"
    return result


@router.post(
    "/{table_id}/qr-token/rotate",
    response_model=TableQrTokenResponse,
    status_code=status.HTTP_200_OK,
)
async def rotate_table_qr_token(
    table_id: UUID,
    request: Request,
    response: Response,
    current_user: Annotated[CurrentUser, Depends(require_manager)],
    session: Annotated[AsyncSession, Depends(get_tenant_db_session)],
) -> TableQrTokenResponse:
    """Atomically increment tables.qr_version, audit-log rotation, and return a new QR token."""
    settings: MenuStockServiceSettings = (
        getattr(request.app.state, "settings", None) or MenuStockServiceSettings()
    )
    now = datetime.now(UTC)
    table = (
        await session.execute(
            update(RestaurantTable)
            .where(
                RestaurantTable.id == table_id,
                RestaurantTable.tenant_id == current_user.tenant_id,
            )
            .values(
                qr_version=RestaurantTable.qr_version + 1,
                updated_at=now,
            )
            .returning(RestaurantTable)
        )
    ).scalar_one_or_none()

    if table is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Table not found.",
        )

    await write_audit_log(
        session,
        tenant_id=current_user.tenant_id,
        action=AuditAction.QR_TOKEN_ROTATED,
        entity_type="table",
        entity_id=table.id,
        user_id=current_user.id,
        metadata={
            "table_number": table.table_number,
            "previous_qr_version": table.qr_version - 1,
            "qr_version": table.qr_version,
        },
    )

    result = _build_qr_response(table, settings)
    if hasattr(session, "commit"):
        await session.commit()
    response.headers["Cache-Control"] = "no-store"
    return result
