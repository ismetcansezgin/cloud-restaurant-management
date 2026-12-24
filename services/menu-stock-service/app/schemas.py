"""Pydantic v2 schemas for menu-stock-service Menu, Stock, Table Plan, and QR endpoints."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field, field_validator, model_validator

from shared.models import TableStatus


def format_price(value: Decimal) -> str:
    """Serialize monetary values as 2-decimal strings per docs/api-contract.md §1."""
    return f"{Decimal(value):.2f}"


class MenuItemOut(BaseModel):
    """Menu item response schema matching docs/api-contract.md §4.2."""

    id: UUID
    name: str
    category: str
    description: str | None
    price: str
    currency: str
    stock_qty: int
    is_available: bool
    is_sold_out: bool
    updated_at: datetime


class MenuListResponse(BaseModel):
    """Menu list response envelope."""

    items: list[MenuItemOut]


class MenuItemCreateRequest(BaseModel):
    """Manager-only menu item creation payload."""

    name: str = Field(..., min_length=1, max_length=150)
    category: str = Field(..., min_length=1, max_length=80)
    description: str | None = None
    price: Decimal = Field(..., gt=0, max_digits=12, decimal_places=2)
    stock_qty: int = Field(default=0, ge=0)
    is_available: bool = True

    @field_validator("name", "category")
    @classmethod
    def strip_non_empty(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("Field cannot be blank.")
        return normalized


class MenuItemUpdateRequest(BaseModel):
    """Manager-only partial menu item update payload."""

    name: str | None = Field(default=None, min_length=1, max_length=150)
    category: str | None = Field(default=None, min_length=1, max_length=80)
    description: str | None = None
    price: Decimal | None = Field(default=None, gt=0, max_digits=12, decimal_places=2)
    is_available: bool | None = None

    @field_validator("name", "category")
    @classmethod
    def strip_optional_non_empty(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError("Field cannot be blank.")
        return normalized

    @model_validator(mode="after")
    def reject_explicit_null_fields(self) -> MenuItemUpdateRequest:
        for field_name in ("name", "category", "price", "is_available"):
            if field_name in self.model_fields_set and getattr(self, field_name) is None:
                raise ValueError(f"Field '{field_name}' cannot be null.")
        return self


class MenuItemStockUpdateRequest(BaseModel):
    """Manager-only absolute stock adjustment payload (FR-6)."""

    stock_qty: int = Field(..., ge=0)
    reason: str | None = Field(default=None, max_length=250)

    @field_validator("reason")
    @classmethod
    def normalize_reason(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        return normalized or None


class MenuItemStockOut(BaseModel):
    """Response schema for PATCH /api/v1/menu/{item_id}/stock matching docs/api-contract.md §4.2."""

    id: UUID
    name: str
    stock_qty: int
    is_available: bool
    is_sold_out: bool
    updated_at: datetime


class TableOut(BaseModel):
    """Table plan item schema matching docs/api-contract.md §4.3."""

    id: UUID
    table_number: int
    name: str
    capacity: int
    status: TableStatus
    qr_version: int
    qr_path: str | None = None
    updated_at: datetime


class TableListResponse(BaseModel):
    """Table plan list response envelope."""

    items: list[TableOut]


class TableCreateRequest(BaseModel):
    """Manager-only table creation payload."""

    table_number: int = Field(..., gt=0)
    name: str = Field(..., min_length=1, max_length=100)
    capacity: int = Field(default=4, gt=0)

    @field_validator("name")
    @classmethod
    def strip_non_empty_name(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("Table name cannot be blank.")
        return normalized


class TableUpdateRequest(BaseModel):
    """Partial table update payload (Manager: all fields; Waiter: status only)."""

    name: str | None = Field(default=None, min_length=1, max_length=100)
    capacity: int | None = Field(default=None, gt=0)
    status: TableStatus | None = None

    @field_validator("name")
    @classmethod
    def strip_optional_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError("Table name cannot be blank.")
        return normalized

    @model_validator(mode="after")
    def reject_explicit_null_fields(self) -> TableUpdateRequest:
        for field_name in ("name", "capacity", "status"):
            if field_name in self.model_fields_set and getattr(self, field_name) is None:
                raise ValueError(f"Field '{field_name}' cannot be null.")
        return self


class TableQrTokenResponse(BaseModel):
    """Signed rotatable table QR token payload matching docs/api-contract.md §4.3."""

    table_id: UUID
    table_number: int
    table_name: str
    qr_version: int
    qr_token: str
    qr_path: str
    expires_at: datetime


class AuditLogExportFormat(StrEnum):
    """Supported output formats for GET /api/v1/audit-logs (docs/api-contract.md §4.4)."""

    JSON = "json"
    CSV = "csv"


class AuditLogEntryOut(BaseModel):
    """Single audit log entry matching docs/api-contract.md §4.4 and frontend/src/types/api.ts."""

    id: UUID
    tenant_id: UUID
    user_id: UUID | None
    action: str
    entity_type: str
    entity_id: UUID
    metadata: dict[str, Any]
    created_at: datetime


class AuditLogListResponse(BaseModel):
    """Paginated audit log list response envelope."""

    total: int
    items: list[AuditLogEntryOut]
