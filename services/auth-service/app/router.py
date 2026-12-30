"""Authentication and staff RBAC routes for auth-service."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from shared.audit import AuditAction, log_unknown_tenant_login_failed, write_audit_log
from shared.auth import CurrentUser, get_current_user, require_manager
from shared.db import get_db_session, get_tenant_db_session, set_tenant_context
from shared.models import Tenant, User, UserRole
from shared.qr_protection import extract_client_ip
from shared.redis_client import (
    claim_jti_revocation,
    get_user_revoked_after,
    is_jti_revoked,
    publish_session_revocation,
    revoke_jti,
    revoke_user_sessions,
)
from shared.security import (
    TokenError,
    TokenExpiredError,
    create_access_token,
    create_refresh_token,
    decode_jwt_token,
    hash_password,
    verify_password,
)

from .config import AuthServiceSettings
from .schemas import (
    AuthUserOut,
    LoginRequest,
    LoginResponse,
    LogoutRequest,
    RefreshRequest,
    RefreshResponse,
    StaffAnonymizeResponse,
    StaffUserCreateRequest,
    StaffUserListResponse,
    StaffUserOut,
)

INVALID_CREDENTIALS_DETAIL = "Invalid email, password, or restaurant code."
RATE_LIMIT_DETAIL = "Too many failed login attempts. Please try again shortly."
EXPIRED_REFRESH_TOKEN_DETAIL = "Refresh token has expired."
INVALID_REFRESH_TOKEN_DETAIL = "Invalid refresh token."
REVOKED_REFRESH_TOKEN_DETAIL = "Refresh token has been revoked."
INACTIVE_SESSION_DETAIL = "User session is no longer active."

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])
logger = logging.getLogger("auth-service.router")


def _login_rate_limit_key(client_ip: str, tenant_slug: str, email: str) -> str:
    return f"login_fail:{client_ip}:{tenant_slug}:{email}"


async def _is_login_rate_limited(
    redis_client: Any,
    key: str,
    max_attempts: int,
) -> bool:
    if redis_client is None or not hasattr(redis_client, "get"):
        return False
    raw = await redis_client.get(key)
    if raw is None:
        return False
    try:
        return int(raw) >= max_attempts
    except (TypeError, ValueError):
        return False


async def _record_failed_login(
    redis_client: Any,
    key: str,
    window_seconds: int,
) -> None:
    if redis_client is None or not hasattr(redis_client, "incr"):
        return
    attempts = int(await redis_client.incr(key))
    if hasattr(redis_client, "expire"):
        needs_ttl = attempts == 1
        if not needs_ttl and hasattr(redis_client, "ttl"):
            needs_ttl = int(await redis_client.ttl(key)) < 0
        if needs_ttl:
            await redis_client.expire(key, window_seconds)


async def _clear_failed_login(redis_client: Any, key: str) -> None:
    if redis_client is None or not hasattr(redis_client, "delete"):
        return
    await redis_client.delete(key)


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
    redis_client = getattr(request.app.state, "redis", None)
    client_ip = extract_client_ip(request)
    rate_key = _login_rate_limit_key(client_ip, body.tenant_slug, body.email)

    if await _is_login_rate_limited(
        redis_client,
        rate_key,
        settings.login_rate_limit_max_attempts,
    ):
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content={"detail": RATE_LIMIT_DETAIL},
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
            client_ip=client_ip,
        )
        await _record_failed_login(
            redis_client,
            rate_key,
            settings.login_rate_limit_window_seconds,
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
        await _record_failed_login(
            redis_client,
            rate_key,
            settings.login_rate_limit_window_seconds,
        )
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={"detail": INVALID_CREDENTIALS_DETAIL},
        )

    await _clear_failed_login(redis_client, rate_key)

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


@router.post("/refresh", response_model=RefreshResponse, status_code=status.HTTP_200_OK)
async def refresh_tokens(
    body: RefreshRequest,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> RefreshResponse:
    """Validate and rotate a refresh JWT into a new access + refresh token pair."""
    settings: AuthServiceSettings = (
        getattr(request.app.state, "settings", None) or AuthServiceSettings()
    )
    try:
        payload = decode_jwt_token(
            body.refresh_token,
            expected_type="refresh",
            settings=settings,
        )
    except TokenExpiredError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=EXPIRED_REFRESH_TOKEN_DETAIL,
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    except TokenError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=INVALID_REFRESH_TOKEN_DETAIL,
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    redis_client = getattr(request.app.state, "redis", None)
    if redis_client is not None:
        if await is_jti_revoked(redis_client, payload.jti):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=REVOKED_REFRESH_TOKEN_DETAIL,
                headers={"WWW-Authenticate": "Bearer"},
            )
        revoked_after = await get_user_revoked_after(redis_client, payload.sub)
        if revoked_after is not None and payload.iat <= revoked_after:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=REVOKED_REFRESH_TOKEN_DETAIL,
                headers={"WWW-Authenticate": "Bearer"},
            )

    tenant = (
        await session.execute(
            select(Tenant).where(Tenant.id == payload.tenant_id, Tenant.is_active.is_(True))
        )
    ).scalar_one_or_none()
    if tenant is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=INACTIVE_SESSION_DETAIL,
            headers={"WWW-Authenticate": "Bearer"},
        )

    await set_tenant_context(session, tenant.id)

    user = (
        await session.execute(
            select(User).where(
                User.id == payload.sub,
                User.tenant_id == tenant.id,
                User.is_active.is_(True),
            )
        )
    ).scalar_one_or_none()
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=INACTIVE_SESSION_DETAIL,
            headers={"WWW-Authenticate": "Bearer"},
        )

    if redis_client is not None:
        now = int(datetime.now(UTC).timestamp())
        claimed = await claim_jti_revocation(
            redis_client,
            payload.jti,
            max(1, payload.exp - now),
        )
        if not claimed:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=REVOKED_REFRESH_TOKEN_DETAIL,
                headers={"WWW-Authenticate": "Bearer"},
            )

    new_access = create_access_token(
        user_id=user.id,
        tenant_id=tenant.id,
        role=user.role,
        settings=settings,
    )
    new_refresh = create_refresh_token(
        user_id=user.id,
        tenant_id=tenant.id,
        role=user.role,
        settings=settings,
    )

    return RefreshResponse(
        access_token=new_access,
        refresh_token=new_refresh,
        token_type="bearer",
        expires_in=settings.jwt_access_token_expire_minutes * 60,
    )


@router.get("/me", response_model=AuthUserOut, status_code=status.HTTP_200_OK)
async def get_me(
    response: Response,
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
            detail=INACTIVE_SESSION_DETAIL,
            headers={"WWW-Authenticate": "Bearer"},
        )

    response.headers["Cache-Control"] = "no-store"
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
        try:
            await publish_session_revocation(redis_client, jti=current_user.jti)
        except Exception as exc:
            logger.warning(
                "session_revocation_publish_failed",
                extra={"fields": {"reason": "logout", "error": str(exc)}},
            )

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


@router.get("/users", response_model=StaffUserListResponse, status_code=status.HTTP_200_OK)
async def list_staff_users(
    response: Response,
    current_user: Annotated[CurrentUser, Depends(require_manager)],
    session: Annotated[AsyncSession, Depends(get_tenant_db_session)],
) -> StaffUserListResponse:
    """List all staff accounts belonging to the manager's tenant."""
    users = (
        await session.execute(
            select(User)
            .where(User.tenant_id == current_user.tenant_id)
            .order_by(User.created_at.asc())
        )
    ).scalars().all()

    response.headers["Cache-Control"] = "no-store"
    return StaffUserListResponse(
        items=[
            StaffUserOut(
                id=u.id,
                full_name=u.full_name,
                email=u.email,
                role=UserRole(u.role),
                is_active=u.is_active,
                created_at=u.created_at,
            )
            for u in users
        ]
    )


@router.post("/users", response_model=StaffUserOut, status_code=status.HTTP_201_CREATED)
async def create_staff_user(
    body: StaffUserCreateRequest,
    current_user: Annotated[CurrentUser, Depends(require_manager)],
    session: Annotated[AsyncSession, Depends(get_tenant_db_session)],
) -> StaffUserOut:
    """Create a new Argon2id-hashed staff account inside the manager's tenant."""
    existing = (
        await session.execute(
            select(User).where(
                User.tenant_id == current_user.tenant_id,
                User.email == body.email,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A staff user with this email already exists.",
        )

    now = datetime.now(UTC)
    user = User(
        tenant_id=current_user.tenant_id,
        full_name=body.full_name,
        email=body.email,
        password_hash=hash_password(body.password),
        role=body.role.value,
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    session.add(user)
    try:
        await session.flush()
    except IntegrityError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A staff user with this email already exists.",
        ) from exc

    await write_audit_log(
        session,
        tenant_id=current_user.tenant_id,
        action=AuditAction.USER_CREATED,
        entity_type="user",
        entity_id=user.id,
        user_id=current_user.id,
        metadata={"role": user.role, "email": user.email},
    )

    result = StaffUserOut(
        id=user.id,
        full_name=user.full_name,
        email=user.email,
        role=UserRole(user.role),
        is_active=user.is_active,
        created_at=user.created_at,
    )
    await session.flush()
    if hasattr(session, "commit"):
        await session.commit()
    return result


@router.delete(
    "/users/{user_id}",
    response_model=StaffAnonymizeResponse,
    status_code=status.HTTP_200_OK,
)
async def anonymize_staff_user(
    user_id: UUID,
    request: Request,
    current_user: Annotated[CurrentUser, Depends(require_manager)],
    session: Annotated[AsyncSession, Depends(get_tenant_db_session)],
) -> StaffAnonymizeResponse:
    """Soft-deactivate and KVKK-anonymize a staff account while keeping FK integrity."""
    if user_id == current_user.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Managers cannot deactivate or anonymize their own active account.",
        )

    user = (
        await session.execute(
            select(User).where(
                User.id == user_id,
                User.tenant_id == current_user.tenant_id,
            )
        )
    ).scalar_one_or_none()
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Staff user not found.",
        )

    user.is_active = False
    user.full_name = "Deleted User"
    user.email = f"anonymized-{user.id}@redacted.local"
    user.password_hash = "!ANONYMIZED"
    user.updated_at = datetime.now(UTC)
    await session.flush()

    await write_audit_log(
        session,
        tenant_id=current_user.tenant_id,
        action=AuditAction.USER_ANONYMIZED,
        entity_type="user",
        entity_id=user.id,
        user_id=current_user.id,
        metadata={"target_role": user.role},
    )

    result = StaffAnonymizeResponse(
        id=user.id,
        is_active=False,
        detail="Staff account deactivated and anonymized.",
    )
    await session.flush()
    if hasattr(session, "commit"):
        await session.commit()

    redis_client = getattr(request.app.state, "redis", None)
    if redis_client is not None:
        settings: AuthServiceSettings = (
            getattr(request.app.state, "settings", None) or AuthServiceSettings()
        )
        ttl_seconds = (
            max(
                settings.jwt_access_token_expire_minutes * 60,
                settings.jwt_refresh_token_expire_days * 86400,
            )
            + 60
        )
        cutoff = await revoke_user_sessions(redis_client, user.id, ttl_seconds)
        try:
            await publish_session_revocation(
                redis_client,
                user_id=user.id,
                revoked_after=cutoff,
            )
        except Exception as exc:
            logger.warning(
                "session_revocation_publish_failed",
                extra={"fields": {"reason": "user_anonymized", "error": str(exc)}},
            )

    return result
