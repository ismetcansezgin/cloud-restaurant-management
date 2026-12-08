"""Pydantic v2 schemas for menu-stock-service Menu CRUD endpoints."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator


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
