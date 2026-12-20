"""Customer QR token verification, rate limiting, and abuse protection (FR-4, NFR-4, NFR-8)."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import unquote
from uuid import UUID

from fastapi import HTTPException, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

from .config import BaseServiceSettings, get_settings
from .db import set_tenant_context
from .models import RestaurantTable, Tenant
from .security import QRTokenPayload, TokenError, decode_qr_token

logger = logging.getLogger(__name__)

QR_INVALID_TOKEN_DETAIL = (
    "This table QR code is invalid or has expired. Please ask your waiter for assistance."
)
QR_RATE_LIMIT_DETAIL = "Too many QR requests. Please wait a moment and try again."
QR_SERVER_ERROR_DETAIL = (
    "Unable to process this table QR request right now. Please ask your waiter for assistance."
)

_QR_ROUTE_RE = re.compile(r"^/api/v1/qr/(?P<token>[^/]+)/(?P<subpath>.+)$")
_MAX_CLIENT_IP_LENGTH = 64


@dataclass(frozen=True, slots=True)
class QRRouteMatch:
    """Parsed `/api/v1/qr/{token}/...` request target and rate-limit bucket action."""

    token: str
    action: Literal["order", "read"]


@dataclass(frozen=True, slots=True)
class RateLimitDecision:
    """Result of evaluating a Redis fixed-window rate-limit counter."""

    allowed: bool
    limit: int
    remaining: int
    reset_seconds: int
    key: str


@dataclass(frozen=True, slots=True)
class VerifiedQRTable:
    """Verified signed QR claims cross-checked against active tenant & table DB state."""

    payload: QRTokenPayload
    tenant_name: str
    currency: str
    table_name: str
    table_status: str


def match_qr_endpoint(method: str, path: str) -> QRRouteMatch | None:
    """Match `/api/v1/qr/{token}/*` endpoints while skipping CORS preflight requests."""
    if method.upper() == "OPTIONS":
        return None
    normalized = path.rstrip("/") or "/"
    match = _QR_ROUTE_RE.match(normalized)
    if match is None:
        return None
    token = unquote(match.group("token"))
    subpath = match.group("subpath")
    action: Literal["order", "read"] = (
        "order" if method.upper() == "POST" and subpath == "orders" else "read"
    )
    return QRRouteMatch(token=token, action=action)


def _is_valid_ip_candidate(value: str) -> bool:
    return bool(
        value
        and len(value) <= _MAX_CLIENT_IP_LENGTH
        and not any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value)
    )


def extract_client_ip(request: Request) -> str:
    """Extract a spoof-resistant client IP from Nginx-forwarded or socket peer headers."""
    x_real_ip = (request.headers.get("X-Real-IP") or "").strip()
    if _is_valid_ip_candidate(x_real_ip):
        return x_real_ip

    x_forwarded_for = request.headers.get("X-Forwarded-For") or ""
    if x_forwarded_for:
        for raw_part in reversed(x_forwarded_for.split(",")):
            candidate = raw_part.strip()
            if _is_valid_ip_candidate(candidate):
                return candidate

    client_host = request.client.host.strip() if request.client and request.client.host else ""
    if _is_valid_ip_candidate(client_host):
        return client_host

    return "unknown"


def qr_order_rate_limit_key(client_ip: str, table_id: UUID | str) -> str:
    """Return Redis key limiting QR order submissions per client IP and table."""
    return f"qr_rl:order:{client_ip}:{table_id}"


def qr_read_rate_limit_key(client_ip: str, table_id: UUID | str) -> str:
    """Return Redis key limiting QR menu/status reads per client IP and table."""
    return f"qr_rl:read:{client_ip}:{table_id}"


def qr_invalid_token_rate_limit_key(client_ip: str) -> str:
    """Return Redis key limiting invalid/expired/tampered QR token probes per client IP."""
    return f"qr_rl:invalid:{client_ip}"


async def consume_rate_limit(
    redis_client: Any,
    *,
    key: str,
    max_requests: int,
    window_seconds: int,
) -> RateLimitDecision:
    """Increment a fixed-window Redis rate-limit bucket, failing open if Redis is unavailable."""
    if redis_client is None or not hasattr(redis_client, "incr"):
        return RateLimitDecision(
            allowed=True,
            limit=max_requests,
            remaining=max_requests,
            reset_seconds=window_seconds,
            key=key,
        )

    try:
        count = int(await redis_client.incr(key))
        ttl = int(await redis_client.ttl(key)) if hasattr(redis_client, "ttl") else -2
        if count == 1 or ttl < 0:
            if hasattr(redis_client, "expire"):
                await redis_client.expire(key, window_seconds)
            ttl = window_seconds

        reset_seconds = max(1, ttl)
        allowed = count <= max_requests
        remaining = max(0, max_requests - count)
        return RateLimitDecision(
            allowed=allowed,
            limit=max_requests,
            remaining=remaining,
            reset_seconds=reset_seconds,
            key=key,
        )
    except Exception:
        return RateLimitDecision(
            allowed=True,
            limit=max_requests,
            remaining=max_requests,
            reset_seconds=window_seconds,
            key=key,
        )


def _invalid_qr_http_exception() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=QR_INVALID_TOKEN_DETAIL,
    )


async def verify_qr_table_access(
    session: AsyncSession,
    token: str,
    *,
    settings: BaseServiceSettings | None = None,
) -> VerifiedQRTable:
    """Verify QR JWT signature/expiry, bind PostgreSQL RLS, and check rotatable `qr_version`."""
    cfg = settings or get_settings()
    try:
        payload = decode_qr_token(token, settings=cfg)
    except TokenError as exc:
        raise _invalid_qr_http_exception() from exc

    tenant = (
        await session.execute(
            select(Tenant).where(Tenant.id == payload.tenant_id, Tenant.is_active.is_(True))
        )
    ).scalar_one_or_none()
    if tenant is None:
        raise _invalid_qr_http_exception()

    await set_tenant_context(session, payload.tenant_id)

    table = (
        await session.execute(
            select(RestaurantTable).where(
                RestaurantTable.id == payload.table_id,
                RestaurantTable.tenant_id == payload.tenant_id,
            )
        )
    ).scalar_one_or_none()
    if (
        table is None
        or table.qr_version != payload.qr_version
        or table.table_number != payload.table_number
    ):
        raise _invalid_qr_http_exception()

    return VerifiedQRTable(
        payload=payload,
        tenant_name=tenant.name,
        currency=tenant.currency,
        table_name=table.name,
        table_status=table.status,
    )


def _rate_limit_headers(decision: RateLimitDecision) -> dict[str, str]:
    return {
        "X-RateLimit-Limit": str(decision.limit),
        "X-RateLimit-Remaining": str(decision.remaining),
        "X-RateLimit-Reset": str(decision.reset_seconds),
    }


def _too_many_requests_response(decision: RateLimitDecision) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        content={"detail": QR_RATE_LIMIT_DETAIL},
        headers={
            "Retry-After": str(decision.reset_seconds),
            **_rate_limit_headers(decision),
        },
    )


def _invalid_qr_response(decision: RateLimitDecision) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_401_UNAUTHORIZED,
        content={"detail": QR_INVALID_TOKEN_DETAIL},
        headers=_rate_limit_headers(decision),
    )


def _server_error_qr_response(decision: RateLimitDecision) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": QR_SERVER_ERROR_DETAIL},
        headers=_rate_limit_headers(decision),
    )


class QRRateLimitMiddleware(BaseHTTPMiddleware):
    """Enforce Redis rate limiting and abuse protection on `/api/v1/qr/{token}/*` routes."""

    async def dispatch(
        self,
        request: Request,
        call_next: RequestResponseEndpoint,
    ) -> Response:
        match = match_qr_endpoint(request.method, request.url.path)
        if match is None:
            return await call_next(request)

        settings: BaseServiceSettings = (
            getattr(request.app.state, "settings", None) or get_settings()
        )
        redis_client = getattr(request.app.state, "redis", None)
        client_ip = extract_client_ip(request)

        if len(match.token) > settings.qr_max_token_length:
            decision = await consume_rate_limit(
                redis_client,
                key=qr_invalid_token_rate_limit_key(client_ip),
                max_requests=settings.qr_invalid_token_rate_limit_max_requests,
                window_seconds=settings.qr_invalid_token_rate_limit_window_seconds,
            )
            if not decision.allowed:
                return _too_many_requests_response(decision)
            return _invalid_qr_response(decision)

        try:
            payload = decode_qr_token(match.token, settings=settings)
        except TokenError:
            decision = await consume_rate_limit(
                redis_client,
                key=qr_invalid_token_rate_limit_key(client_ip),
                max_requests=settings.qr_invalid_token_rate_limit_max_requests,
                window_seconds=settings.qr_invalid_token_rate_limit_window_seconds,
            )
            if not decision.allowed:
                return _too_many_requests_response(decision)
            if match.action == "read":
                return _invalid_qr_response(decision)
            try:
                response = await call_next(request)
            except Exception:
                logger.exception(
                    "qr_request_unhandled_error",
                    extra={"fields": {"method": request.method, "action": match.action}},
                )
                return _server_error_qr_response(decision)
            for header_name, header_value in _rate_limit_headers(decision).items():
                response.headers[header_name] = header_value
            return response

        request.state.qr_token_payload = payload
        if match.action == "order":
            key = qr_order_rate_limit_key(client_ip, payload.table_id)
            max_requests = settings.qr_order_rate_limit_max_requests
            window_seconds = settings.qr_order_rate_limit_window_seconds
        else:
            key = qr_read_rate_limit_key(client_ip, payload.table_id)
            max_requests = settings.qr_read_rate_limit_max_requests
            window_seconds = settings.qr_read_rate_limit_window_seconds

        decision = await consume_rate_limit(
            redis_client,
            key=key,
            max_requests=max_requests,
            window_seconds=window_seconds,
        )
        if not decision.allowed:
            return _too_many_requests_response(decision)

        try:
            response = await call_next(request)
        except Exception:
            logger.exception(
                "qr_request_unhandled_error",
                extra={"fields": {"method": request.method, "action": match.action}},
            )
            return _server_error_qr_response(decision)
        for header_name, header_value in _rate_limit_headers(decision).items():
            response.headers[header_name] = header_value
        return response
