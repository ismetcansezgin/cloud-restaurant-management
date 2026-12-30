"""Pydantic v2 schemas for order-service, QR ordering, and KDS lifecycle (Day 06)."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

from shared.models import OrderSource, OrderStatus, TableStatus, UserRole


def format_money(value: Decimal | int | str) -> str:
    """Serialize monetary values as 2-decimal strings per docs/api-contract.md §1."""
    return f"{Decimal(value):.2f}"


class OrderItemIn(BaseModel):
    """Single menu line item requested in a Waiter or QR order."""

    menu_item_id: UUID
    quantity: int = Field(..., ge=1, le=999)
    notes: str | None = Field(default=None, max_length=250)

    @field_validator("notes")
    @classmethod
    def normalize_notes(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if "\x00" in value:
            raise ValueError("Notes must not contain NUL characters.")
        normalized = value.strip()
        return normalized or None


class OrderCreate(BaseModel):
    """Waiter/Manager order creation payload matching docs/api-contract.md §5.4."""

    table_id: UUID
    items: list[OrderItemIn] = Field(..., min_length=1, max_length=50)


class QrOrderCreate(BaseModel):
    """Customer QR self-ordering payload matching docs/api-contract.md §5.5."""

    items: list[OrderItemIn] = Field(..., min_length=1, max_length=50)


class OrderItemOut(BaseModel):
    """Persisted order item snapshot serialized in OrderOut responses."""

    menu_item_id: UUID
    name: str
    quantity: int
    unit_price: str
    line_total: str
    notes: str | None = None


class OrderOut(BaseModel):
    """Order creation response schema matching docs/api-contract.md §5.4 & §5.5."""

    order_id: UUID
    tenant_id: UUID
    table_id: UUID
    table_number: int
    table_name: str
    source: OrderSource
    status: OrderStatus
    items: list[OrderItemOut]
    subtotal: str
    currency: str
    message: str
    created_at: datetime


class KdsOrderItemOut(BaseModel):
    """Compact item projection for KDS FIFO ticket cards (§5.6)."""

    menu_item_id: UUID
    name: str
    quantity: int
    notes: str | None = None


class KdsOrderOut(BaseModel):
    """Single KDS FIFO queue entry matching docs/api-contract.md §5.6."""

    order_id: UUID
    table_id: UUID
    table_number: int
    table_name: str
    source: OrderSource
    status: OrderStatus
    items: list[KdsOrderItemOut]
    created_at: datetime


class KdsQueueResponse(BaseModel):
    """Active KDS queue response envelope sorted chronologically FIFO."""

    orders: list[KdsOrderOut]


class OrderStatusTransitionOut(BaseModel):
    """Response returned by preparing/ready/delivered/cancel order transitions."""

    order_id: UUID
    status: OrderStatus
    table_status: TableStatus | None = None
    updated_at: datetime


class OrderCancelRequest(BaseModel):
    """Waiter/Manager order cancellation reason payload (§5.6)."""

    reason: str = Field(..., min_length=1, max_length=250)

    @field_validator("reason")
    @classmethod
    def strip_non_empty_reason(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("Cancellation reason must not contain NUL characters.")
        normalized = value.strip()
        if not normalized:
            raise ValueError("Cancellation reason is required.")
        return normalized


class QrMenuItemOut(BaseModel):
    """Customer-safe menu item projection excluding internal stock quantities (§5.5)."""

    id: UUID
    name: str
    category: str
    description: str | None = None
    price: str
    is_sold_out: bool


class QrMenuResponse(BaseModel):
    """Customer QR menu payload matching docs/api-contract.md §5.5."""

    tenant_name: str
    table_id: UUID
    table_number: int
    table_name: str
    currency: str
    items: list[QrMenuItemOut]


class QrOrderStatusOut(BaseModel):
    """Lightweight customer order status poll response matching §5.5."""

    order_id: UUID
    status: OrderStatus
    items: list[OrderItemOut]
    updated_at: datetime


class SoldOutErrorDetail(BaseModel):
    """Deterministic 400 error body when an ordered item lacks sufficient stock (§5.3)."""

    detail: str = "This item is currently sold out"
    menu_item_id: UUID


class SnapshotTableOut(BaseModel):
    """Table summary projected in GET /api/v1/orders/snapshot for reconnect state resync."""

    id: UUID
    table_number: int
    name: str
    capacity: int
    status: TableStatus
    qr_version: int
    active_order_count: int = 0
    ready_order_count: int = 0
    unready_order_count: int = 0
    updated_at: datetime


class SnapshotMenuItemOut(BaseModel):
    """Menu availability snapshot projected for Waiter/Manager reconnect state resync."""

    id: UUID
    name: str
    category: str
    description: str | None = None
    price: str
    stock_qty: int
    is_available: bool
    is_sold_out: bool
    updated_at: datetime


class RealtimeSnapshotResponse(BaseModel):
    """Role-scoped initial/reconnect resync snapshot envelope (Day 14)."""

    tenant_id: UUID
    role: UserRole
    channels: list[str]
    synced_at: datetime
    tables: list[SnapshotTableOut] = Field(default_factory=list)
    menu_items: list[SnapshotMenuItemOut] = Field(default_factory=list)
    kds_orders: list[KdsOrderOut] = Field(default_factory=list)
    ready_orders: list[KdsOrderOut] = Field(default_factory=list)
