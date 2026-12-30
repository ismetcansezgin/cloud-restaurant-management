"""FastAPI authentication and RBAC dependencies shared across microservices."""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

from .config import BaseServiceSettings, get_settings
from .models import UserRole
from .redis_client import get_user_revoked_after
from .security import TokenError, TokenExpiredError, decode_jwt_token

_BEARER_SCHEME = HTTPBearer(auto_error=False)

MISSING_BEARER_DETAIL = "Missing or invalid Authorization Bearer token."
EXPIRED_ACCESS_TOKEN_DETAIL = "Access token has expired."
INVALID_TOKEN_DETAIL = "Invalid authentication token."
REVOKED_TOKEN_DETAIL = "Token has been revoked."
INSUFFICIENT_PERMISSIONS_DETAIL = "Insufficient permissions for this action."
MANAGER_ONLY_DETAIL = "Only users with the manager role can perform this action."
CASHIER_ONLY_DETAIL = "Only users with the cashier role can close a table bill."


class CurrentUser(BaseModel):
    """Authenticated staff identity extracted solely from a verified access JWT."""

    id: UUID
    tenant_id: UUID
    role: UserRole
    jti: str
    exp: int


async def _is_jti_revoked(request: Request, jti: str) -> bool:
    redis_client = getattr(request.app.state, "redis", None)
    if redis_client is None:
        return False
    return bool(await redis_client.exists(f"revoked_jti:{jti}"))


async def _is_user_session_revoked(request: Request, user_id: UUID, iat: int) -> bool:
    redis_client = getattr(request.app.state, "redis", None)
    if redis_client is None:
        return False
    revoked_after = await get_user_revoked_after(redis_client, user_id)
    return revoked_after is not None and iat <= revoked_after


async def get_current_user(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_BEARER_SCHEME)],
) -> CurrentUser:
    """Validate Bearer JWT, check Redis JTI revocation, and return CurrentUser."""
    raw_token = credentials.credentials.strip() if credentials and credentials.credentials else ""
    if credentials is None or credentials.scheme.lower() != "bearer" or not raw_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=MISSING_BEARER_DETAIL,
            headers={"WWW-Authenticate": "Bearer"},
        )

    settings: BaseServiceSettings = getattr(request.app.state, "settings", None) or get_settings()
    try:
        payload = decode_jwt_token(
            raw_token,
            expected_type="access",
            settings=settings,
        )
    except TokenExpiredError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=EXPIRED_ACCESS_TOKEN_DETAIL,
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    except TokenError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=INVALID_TOKEN_DETAIL,
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    if await _is_jti_revoked(request, payload.jti) or await _is_user_session_revoked(
        request, payload.sub, payload.iat
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=REVOKED_TOKEN_DETAIL,
            headers={"WWW-Authenticate": "Bearer"},
        )

    return CurrentUser(
        id=payload.sub,
        tenant_id=payload.tenant_id,
        role=payload.role,
        jti=payload.jti,
        exp=payload.exp,
    )


def require_roles(
    *allowed_roles: UserRole | str,
    detail: str | None = None,
) -> Callable[[CurrentUser], Coroutine[Any, Any, CurrentUser]]:
    """Return a FastAPI dependency enforcing that the caller holds one of allowed_roles."""
    normalized = {
        role.value if isinstance(role, UserRole) else UserRole(role).value
        for role in allowed_roles
    }
    error_detail = detail or INSUFFICIENT_PERMISSIONS_DETAIL

    async def _role_guard(
        current_user: Annotated[CurrentUser, Depends(get_current_user)],
    ) -> CurrentUser:
        if current_user.role.value not in normalized:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=error_detail,
            )
        return current_user

    return _role_guard


require_manager = require_roles(
    UserRole.MANAGER,
    detail=MANAGER_ONLY_DETAIL,
)
require_cashier = require_roles(
    UserRole.CASHIER,
    detail=CASHIER_ONLY_DETAIL,
)
require_chef_or_manager = require_roles(UserRole.CHEF, UserRole.MANAGER)
require_waiter_or_manager = require_roles(UserRole.WAITER, UserRole.MANAGER)
