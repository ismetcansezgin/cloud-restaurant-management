"""Authentication routes (/login, /me, /logout) for auth-service."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.audit import AuditAction, log_unknown_tenant_login_failed, write_audit_log
from shared.auth import CurrentUser, get_current_user
from shared.db import get_db_session, get_tenant_db_session, set_tenant_context
from shared.models import Tenant, User, UserRole
from shared.redis_client import revoke_jti
from shared.security import (
    TokenError,
    create_access_token,
    create_refresh_token,
    decode_jwt_token,
    verify_password,
)

from .config import AuthServiceSettings
from .schemas import AuthUserOut, LoginRequest, LoginResponse, LogoutRequest

INVALID_CREDENTIALS_DETAIL = "Invalid email, password, or restaurant code."

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


@router.post(
    "/login",
    response_model=LoginResponse,
    status_code=status.HTTP_200_OK,
)
async def login(
    body: LoginRequest,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> LoginResponse | JSONResponse:
    """Authenticate a staff user via tenant_slug + email + Argon2id password."""
    settings: AuthServiceSettings = (
        getattr(request.app.state, "settings", None) or AuthServiceSettings()
    )

    tenant = (
        await session.execute(
            select(Tenant).where(Tenant.slug == body.tenant_slug, Tenant.is_active.is_(True))
        )
    ).scalar_one_or_none()

    if tenant is None:
        log_unknown_tenant_login_failed(
            tenant_slug=body.tenant_slug,
            email=body.email,
            client_ip=request.client.host if request.client else None,
        )
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={"detail": INVALID_CREDENTIALS_DETAIL},
        )

    # Bind tenant RLS context in the active transaction before querying users.
    await set_tenant_context(session, tenant.id)

    user = (
        await session.execute(
            select(User).where(User.tenant_id == tenant.id, User.email == body.email)
        )
    ).scalar_one_or_none()

    if user is None or not user.is_active or not verify_password(body.password, user.password_hash):
        await write_audit_log(
            session,
            tenant_id=tenant.id,
            action=AuditAction.LOGIN_FAILED,
            entity_type="user" if user is not None else "tenant",
            entity_id=user.id if user is not None else tenant.id,
            user_id=user.id if user is not None else None,
            metadata={
                "email": body.email,
                "reason": (
                    "inactive_user"
                    if (user is not None and not user.is_active)
                    else "invalid_credentials"
                ),
            },
        )
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={"detail": INVALID_CREDENTIALS_DETAIL},
        )

    access_token = create_access_token(
        user_id=user.id,
        tenant_id=tenant.id,
        role=user.role,
        settings=settings,
    )
    refresh_token = create_refresh_token(
        user_id=user.id,
        tenant_id=tenant.id,
        role=user.role,
        settings=settings,
    )

    await write_audit_log(
        session,
        tenant_id=tenant.id,
        action=AuditAction.LOGIN_SUCCEEDED,
        entity_type="user",
        entity_id=user.id,
        user_id=user.id,
        metadata={"role": user.role},
    )

    return LoginResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="bearer",
        expires_in=settings.jwt_access_token_expire_minutes * 60,
        user=AuthUserOut(
            id=user.id,
            tenant_id=tenant.id,
            tenant_slug=tenant.slug,
            tenant_name=tenant.name,
            full_name=user.full_name,
            email=user.email,
            role=UserRole(user.role),
            is_active=user.is_active,
        ),
    )


@router.get("/me", response_model=AuthUserOut, status_code=status.HTTP_200_OK)
async def get_me(
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_tenant_db_session)],
) -> AuthUserOut:
    """Return the authenticated staff user's profile and active tenant metadata."""
    user = (
        await session.execute(
            select(User).where(User.id == current_user.id, User.is_active.is_(True))
        )
    ).scalar_one_or_none()
    tenant = (
        await session.execute(
            select(Tenant).where(
                Tenant.id == current_user.tenant_id,
                Tenant.is_active.is_(True),
            )
        )
    ).scalar_one_or_none()

    if user is None or tenant is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User session is no longer active.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return AuthUserOut(
        id=user.id,
        tenant_id=tenant.id,
        tenant_slug=tenant.slug,
        tenant_name=tenant.name,
        full_name=user.full_name,
        email=user.email,
        role=UserRole(user.role),
        is_active=user.is_active,
    )


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    request: Request,
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
    body: Annotated[LogoutRequest | None, Body()] = None,
) -> Response:
    """Revoke the caller's access token JTI (and optional refresh token JTI) in Redis."""
    redis_client = getattr(request.app.state, "redis", None)
    if redis_client is not None:
        settings: AuthServiceSettings = (
            getattr(request.app.state, "settings", None) or AuthServiceSettings()
        )
        now = int(datetime.now(UTC).timestamp())
        await revoke_jti(redis_client, current_user.jti, max(1, current_user.exp - now))

        if body is not None and body.refresh_token:
            try:
                refresh_payload = decode_jwt_token(
                    body.refresh_token,
                    expected_type="refresh",
                    settings=settings,
                )
            except TokenError:
                refresh_payload = None

            if (
                refresh_payload is not None
                and refresh_payload.sub == current_user.id
                and refresh_payload.tenant_id == current_user.tenant_id
            ):
                await revoke_jti(
                    redis_client,
                    refresh_payload.jti,
                    max(1, refresh_payload.exp - now),
                )

    return Response(status_code=status.HTTP_204_NO_CONTENT)
