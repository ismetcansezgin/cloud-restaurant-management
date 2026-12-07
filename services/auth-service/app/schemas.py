"""Pydantic v2 request and response schemas for auth-service."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

from shared.models import UserRole


class LoginRequest(BaseModel):
    """Staff login request payload aligned with docs/api-contract.md §3.2."""

    tenant_slug: str = Field(..., min_length=1, max_length=100)
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=1, max_length=256)

    @field_validator("tenant_slug")
    @classmethod
    def normalize_tenant_slug(cls, value: str) -> str:
        normalized = value.strip().lower()
        if not normalized:
            raise ValueError("Restaurant code is required.")
        return normalized

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        # Avoid EmailStr so seeded .local demo domains (e.g., waiter@bistro.local) validate cleanly.
        normalized = value.strip().lower()
        local, sep, domain = normalized.partition("@")
        if not sep or not local or not domain or " " in normalized or "." not in domain:
            raise ValueError("Enter a valid email address.")
        return normalized


class AuthUserOut(BaseModel):
    """Authenticated user profile returned by /login and /me (KVKK PII-minimized)."""

    id: UUID
    tenant_id: UUID
    tenant_slug: str
    tenant_name: str
    full_name: str
    email: str
    role: UserRole
    is_active: bool = True


class LoginResponse(BaseModel):
    """JWT token pair and user profile returned on successful login."""

    access_token: str
    refresh_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int
    user: AuthUserOut


class LogoutRequest(BaseModel):
    """Optional logout payload containing a refresh token to revoke alongside the access token."""

    refresh_token: str | None = None
