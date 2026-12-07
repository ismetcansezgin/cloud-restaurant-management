"""FastAPI WebSocket gateway entrypoint and health/readiness probes."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import jwt
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from jwt import PyJWTError

from shared.audit import configure_json_logging
from shared.redis_client import close_redis, create_redis_client, is_jti_revoked, ping_redis

from .config import RealtimeGatewaySettings

SERVICE_NAME = "realtime-gateway"

ROLE_ALLOWED_CHANNELS: dict[str, set[str]] = {
    "waiter": {"tables", "kds"},
    "chef": {"kds"},
    "cashier": {"tables", "kds"},
    "manager": {"tables", "kds"},
}


def _extract_token(websocket: WebSocket) -> str | None:
    query_token = websocket.query_params.get("token")
    if query_token:
        return query_token.strip()
    auth_header = websocket.headers.get("authorization")
    if auth_header and auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    return None


def _parse_channels(raw_channels: str | None, role: str) -> list[str] | None:
    allowed = ROLE_ALLOWED_CHANNELS.get(role, set())
    if raw_channels is None or not raw_channels.strip():
        return sorted(allowed)
    requested = [part.strip() for part in raw_channels.split(",") if part.strip()]
    if not requested or any(channel not in allowed for channel in requested):
        return None
    # Preserve order while removing duplicates
    return list(dict.fromkeys(requested))


def create_app(
    settings: RealtimeGatewaySettings | None = None,
    *,
    redis_client: Any = None,
) -> FastAPI:
    """Build and configure the realtime-gateway FastAPI application."""
    cfg = settings or RealtimeGatewaySettings()
    logger = configure_json_logging(SERVICE_NAME, cfg.log_level)

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        owns_redis = redis_client is None
        application.state.redis = (
            redis_client if redis_client is not None else create_redis_client(cfg.redis_url)
        )
        logger.info("service_started", extra={"fields": {"port": cfg.realtime_gateway_port}})
        try:
            yield
        finally:
            if owns_redis and application.state.redis is not None:
                await close_redis(application.state.redis)
            logger.info("service_stopped")

    application = FastAPI(
        title="Restaurant SaaS — Realtime WebSocket Gateway",
        version="0.1.0",
        lifespan=lifespan,
    )
    application.state.settings = cfg

    application.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @application.get("/ws/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "service": SERVICE_NAME}

    @application.get("/ws/readyz")
    async def readyz() -> JSONResponse:
        redis_ok = await ping_redis(application.state.redis)
        checks = {"redis": redis_ok}
        if redis_ok:
            return JSONResponse(
                status_code=200,
                content={"status": "ok", "service": SERVICE_NAME, "checks": checks},
            )
        return JSONResponse(
            status_code=503,
            content={"status": "not_ready", "service": SERVICE_NAME, "checks": checks},
        )

    @application.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket) -> None:
        token = _extract_token(websocket)
        if not token:
            await websocket.close(code=4401, reason="Unauthorized")
            return

        try:
            claims = jwt.decode(
                token,
                cfg.jwt_secret_key,
                algorithms=[cfg.jwt_algorithm],
            )
        except PyJWTError:
            await websocket.close(code=4401, reason="Unauthorized")
            return

        token_type = claims.get("type")
        tenant_id = claims.get("tenant_id")
        role = claims.get("role")
        jti = claims.get("jti")
        if (
            token_type != "access"
            or not tenant_id
            or role not in ROLE_ALLOWED_CHANNELS
            or not jti
        ):
            await websocket.close(code=4401, reason="Unauthorized")
            return

        try:
            if await is_jti_revoked(application.state.redis, str(jti)):
                await websocket.close(code=4401, reason="Token revoked")
                return
        except Exception:
            await websocket.close(code=4401, reason="Unauthorized")
            return

        channels = _parse_channels(websocket.query_params.get("channels"), str(role))
        if channels is None:
            await websocket.close(code=4403, reason="Forbidden channel")
            return

        await websocket.accept()
        await websocket.send_json(
            {
                "type": "connected",
                "tenant_id": str(tenant_id),
                "channels": channels,
            }
        )

        try:
            while True:
                message = await asyncio.wait_for(
                    websocket.receive_json(),
                    timeout=cfg.ws_idle_timeout_seconds,
                )
                if isinstance(message, dict) and message.get("type") == "ping":
                    await websocket.send_json(
                        {
                            "type": "pong",
                            "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                        }
                    )
        except TimeoutError:
            await websocket.close(code=1000, reason="Idle timeout")
        except WebSocketDisconnect:
            return

    return application


app = create_app()
