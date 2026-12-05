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
from .security import TokenError, TokenExpiredError, decode_jwt_token

_BEARER_SCHEME = HTTPBearer(auto_error=False)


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


async def get_current_user(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_BEARER_SCHEME)],
) -> CurrentUser:
    """Validate Bearer JWT, check Redis JTI revocation, and return CurrentUser."""
    if credentials is None or credentials.scheme.lower() != "bearer" or not credentials.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid Authorization Bearer token.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    settings: BaseServiceSettings = getattr(request.app.state, "settings", None) or get_settings()
    try:
        payload = decode_jwt_token(
            credentials.credentials,
            expected_type="access",
            settings=settings,
        )
    except TokenExpiredError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Access token has expired.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    except TokenError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    if await _is_jti_revoked(request, payload.jti):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token has been revoked.",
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
    error_detail = detail or "Insufficient permissions for this action."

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
    detail="Only users with the manager role can perform this action.",
)
require_cashier = require_roles(
    UserRole.CASHIER,
    detail="Only users with the cashier role can close a table bill.",
)
require_chef_or_manager = require_roles(UserRole.CHEF, UserRole.MANAGER)
require_waiter_or_manager = require_roles(UserRole.WAITER, UserRole.MANAGER)
