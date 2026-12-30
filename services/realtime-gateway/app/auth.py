"""WebSocket JWT authentication, Redis JTI revocation check, and RBAC channel/event guards."""

from __future__ import annotations

import re
import time
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import jwt
from fastapi import WebSocket
from jwt import ExpiredSignatureError, PyJWTError

from shared.cors import is_origin_allowed
from shared.redis_client import get_user_revoked_after, is_jti_revoked

from .config import RealtimeGatewaySettings

WS_CLOSE_UNAUTHORIZED = 4401
WS_CLOSE_FORBIDDEN_CHANNEL = 4403
CLIENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,128}$")

ROLE_ALLOWED_CHANNELS: dict[str, set[str]] = {
    "waiter": {"tables", "kds"},
    "chef": {"kds"},
    "cashier": {"tables", "kds"},
    "manager": {"tables", "kds"},
}

ROLE_ALLOWED_EVENTS: dict[str, set[str]] = {
    "waiter": {
        "table_status_changed",
        "stock_updated",
        "order_preparing",
        "order_ready",
        "order_cancelled",
    },
    "chef": {
        "new_order",
        "order_preparing",
        "order_ready",
        "order_cancelled",
    },
    "cashier": {
        "table_status_changed",
        "order_ready",
    },
    "manager": {
        "new_order",
        "order_preparing",
        "order_ready",
        "order_cancelled",
        "table_status_changed",
        "stock_updated",
    },
}

CANONICAL_EVENT_CHANNELS: dict[str, str] = {
    "new_order": "kds",
    "order_preparing": "kds",
    "order_ready": "kds",
    "order_cancelled": "kds",
    "table_status_changed": "tables",
    "stock_updated": "tables",
}


@dataclass(frozen=True, slots=True)
class AuthenticatedSocketContext:
    """Verified staff identity, tenant binding, and authorized WebSocket channels."""

    user_id: str
    tenant_id: str
    role: str
    jti: str
    exp: int
    channels: tuple[str, ...]
    client_id: str | None = None
    iat: int = 0


def extract_client_id(websocket: WebSocket) -> str | None:
    """Extract optional client session identifier (`?client_id=`) for reconnect dedup."""
    raw = websocket.query_params.get("client_id")
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned or not CLIENT_ID_PATTERN.fullmatch(cleaned):
        return None
    return cleaned


def validate_websocket_origin(
    websocket: WebSocket,
    settings: RealtimeGatewaySettings,
) -> bool:
    """Validate optional browser `Origin` header against CORS policy and Host."""
    origin = websocket.headers.get("origin")
    if not origin or not origin.strip():
        return True
    request_host = websocket.headers.get("x-forwarded-host") or websocket.headers.get("host")
    return is_origin_allowed(
        origin,
        allowed_origins=settings.cors_origin_list,
        allowed_origin_regex=getattr(settings, "cors_origin_regex", None),
        request_host=request_host,
    )


def extract_token(websocket: WebSocket) -> str | None:
    """Extract JWT bearer token from `?token=` query parameter or `Authorization` header."""
    query_token = websocket.query_params.get("token")
    if query_token and query_token.strip():
        return query_token.strip()

    auth_header = websocket.headers.get("authorization")
    if auth_header and auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
        if token:
            return token

    return None


def parse_channels(raw_channels: str | None, role: str) -> list[str] | None:
    """Parse and authorize requested WebSocket channels for `role`.

    Returns `None` if any requested channel is invalid or forbidden for `role`.
    """
    allowed = ROLE_ALLOWED_CHANNELS.get(role)
    if allowed is None:
        return None

    if raw_channels is None or not raw_channels.strip():
        return sorted(allowed)

    requested = [part.strip() for part in raw_channels.split(",") if part.strip()]
    if not requested or any(channel not in allowed for channel in requested):
        return None

    # Preserve caller-requested order while removing duplicates.
    return list(dict.fromkeys(requested))


def _parse_uuid_str(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return str(UUID(value.strip()))
    except ValueError:
        return None


async def authenticate_websocket(
    websocket: WebSocket,
    settings: RealtimeGatewaySettings,
    redis_client: Any,
) -> tuple[AuthenticatedSocketContext | None, int | None, str | None]:
    """Authenticate WS handshake against Origin, JWT signature, JTI revocation, and RBAC."""
    if not validate_websocket_origin(websocket, settings):
        return None, WS_CLOSE_FORBIDDEN_CHANNEL, "Forbidden origin"

    token = extract_token(websocket)
    if not token:
        return None, WS_CLOSE_UNAUTHORIZED, "Unauthorized"

    try:
        claims = jwt.decode(
            token,
            settings.jwt_secret_key,
            algorithms=[settings.jwt_algorithm],
            options={"require": ["sub", "tenant_id", "role", "type", "jti", "iat", "exp"]},
        )
    except ExpiredSignatureError:
        return None, WS_CLOSE_UNAUTHORIZED, "Token expired"
    except PyJWTError:
        return None, WS_CLOSE_UNAUTHORIZED, "Unauthorized"

    token_type = claims.get("type")
    user_id = _parse_uuid_str(claims.get("sub"))
    tenant_id = _parse_uuid_str(claims.get("tenant_id"))
    role = claims.get("role")
    jti = claims.get("jti")
    exp = claims.get("exp")
    iat = claims.get("iat")

    if (
        token_type != "access"
        or user_id is None
        or tenant_id is None
        or not isinstance(role, str)
        or role not in ROLE_ALLOWED_CHANNELS
        or not isinstance(jti, str)
        or not jti.strip()
        or not isinstance(exp, int)
        or not isinstance(iat, int)
    ):
        return None, WS_CLOSE_UNAUTHORIZED, "Unauthorized"

    if redis_client is None:
        return None, WS_CLOSE_UNAUTHORIZED, "Unauthorized"

    try:
        if await is_jti_revoked(redis_client, jti.strip()):
            return None, WS_CLOSE_UNAUTHORIZED, "Token revoked"
        revoked_after = await get_user_revoked_after(redis_client, user_id)
        if revoked_after is not None and iat <= revoked_after:
            return None, WS_CLOSE_UNAUTHORIZED, "Session has been revoked"
    except Exception:
        return None, WS_CLOSE_UNAUTHORIZED, "Unauthorized"

    channels = parse_channels(websocket.query_params.get("channels"), role)
    if channels is None:
        return None, WS_CLOSE_FORBIDDEN_CHANNEL, "Forbidden channel"

    return (
        AuthenticatedSocketContext(
            user_id=user_id,
            tenant_id=tenant_id,
            role=role,
            jti=jti.strip(),
            exp=exp,
            channels=tuple(channels),
            client_id=extract_client_id(websocket),
            iat=iat,
        ),
        None,
        None,
    )


async def revalidate_active_session(
    jti: str,
    exp: int,
    redis_client: Any,
    *,
    now_ts: float | None = None,
    user_id: str = "",
    iat: int = 0,
) -> tuple[bool, str | None]:
    """Verify an active WebSocket session has not expired or been revoked."""
    current_ts = time.time() if now_ts is None else now_ts
    if exp > 0 and current_ts >= exp:
        return False, "Token expired"

    if redis_client is not None and (jti.strip() or user_id.strip()):
        try:
            if jti.strip() and await is_jti_revoked(redis_client, jti.strip()):
                return False, "Token revoked"
            if user_id.strip():
                revoked_after = await get_user_revoked_after(redis_client, user_id.strip())
                if revoked_after is not None and iat <= revoked_after:
                    return False, "Session has been revoked"
        except Exception:
            return False, "Session validation unavailable"

    return True, None


def is_event_permitted(
    *,
    client_tenant_id: str,
    client_role: str,
    client_channels: Collection[str],
    logical_channel: str,
    payload: dict[str, Any],
) -> bool:
    """Enforce tenant, subscribed-channel, and role-event authorization before WS fan-out."""
    allowed_channels = ROLE_ALLOWED_CHANNELS.get(client_role)
    allowed_events = ROLE_ALLOWED_EVENTS.get(client_role)
    if allowed_channels is None or allowed_events is None:
        return False

    if logical_channel not in allowed_channels or logical_channel not in client_channels:
        return False

    payload_tenant_id = payload.get("tenant_id")
    if not isinstance(payload_tenant_id, str) or payload_tenant_id != client_tenant_id:
        return False

    event_name = payload.get("event")
    if not isinstance(event_name, str):
        return False

    if CANONICAL_EVENT_CHANNELS.get(event_name) != logical_channel:
        return False

    return event_name in allowed_events
