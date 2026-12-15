"""FastAPI WebSocket gateway entrypoint, health/readiness probes, and /ws handler."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from shared.audit import configure_json_logging
from shared.redis_client import close_redis, create_redis_client, ping_redis

from .auth import (
    CANONICAL_EVENT_CHANNELS,
    ROLE_ALLOWED_CHANNELS,
    ROLE_ALLOWED_EVENTS,
    WS_CLOSE_FORBIDDEN_CHANNEL,
    WS_CLOSE_UNAUTHORIZED,
    authenticate_websocket,
    extract_token,
    parse_channels,
)
from .config import RealtimeGatewaySettings
from .hub import ClientConnection, TenantRoomHub

SERVICE_NAME = "realtime-gateway"

# Preserve Day 04 symbol names for callers/tests importing from app.main.
_extract_token = extract_token
_parse_channels = parse_channels

__all__ = [
    "CANONICAL_EVENT_CHANNELS",
    "ROLE_ALLOWED_CHANNELS",
    "ROLE_ALLOWED_EVENTS",
    "SERVICE_NAME",
    "WS_CLOSE_FORBIDDEN_CHANNEL",
    "WS_CLOSE_UNAUTHORIZED",
    "_extract_token",
    "_parse_channels",
    "app",
    "create_app",
]


def _utc_now_z() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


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
        hub = TenantRoomHub(
            application.state.redis,
            poll_timeout=cfg.ws_pubsub_poll_timeout_seconds,
            send_timeout=cfg.ws_send_timeout_seconds,
            reconnect_delay=cfg.ws_pubsub_reconnect_delay_seconds,
            logger=logger,
        )
        application.state.hub = hub
        await hub.start()
        logger.info("service_started", extra={"fields": {"port": cfg.realtime_gateway_port}})
        try:
            yield
        finally:
            await hub.stop()
            if owns_redis and application.state.redis is not None:
                await close_redis(application.state.redis)
            logger.info("service_stopped")

    application = FastAPI(
        title="Restaurant SaaS — Realtime WebSocket Gateway",
        version="0.1.0",
        lifespan=lifespan,
    )
    application.state.settings = cfg
    if redis_client is not None:
        application.state.redis = redis_client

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
        ctx, close_code, close_reason = await authenticate_websocket(
            websocket,
            cfg,
            getattr(application.state, "redis", None),
        )
        if ctx is None:
            await websocket.close(
                code=close_code or WS_CLOSE_UNAUTHORIZED,
                reason=close_reason or "Unauthorized",
            )
            return

        await websocket.accept()
        hub: TenantRoomHub = application.state.hub
        conn = ClientConnection(
            websocket=websocket,
            tenant_id=ctx.tenant_id,
            user_id=ctx.user_id,
            role=ctx.role,
            channels=frozenset(ctx.channels),
        )
        await hub.register(conn)

        try:
            sent_hello = await conn.send_json(
                {
                    "type": "connected",
                    "tenant_id": ctx.tenant_id,
                    "channels": list(ctx.channels),
                },
                send_timeout=cfg.ws_send_timeout_seconds,
            )
            if not sent_hello:
                return

            while True:
                raw_text = await asyncio.wait_for(
                    websocket.receive_text(),
                    timeout=cfg.ws_idle_timeout_seconds,
                )
                try:
                    message = json.loads(raw_text)
                except json.JSONDecodeError:
                    continue

                if isinstance(message, dict) and message.get("type") == "ping":
                    sent_pong = await conn.send_json(
                        {
                            "type": "pong",
                            "timestamp": _utc_now_z(),
                        },
                        send_timeout=cfg.ws_send_timeout_seconds,
                    )
                    if not sent_pong:
                        break
        except TimeoutError:
            try:
                await websocket.close(code=1000, reason="Idle timeout")
            except Exception:
                pass
        except WebSocketDisconnect:
            return
        finally:
            await hub.unregister(conn)

    return application


app = create_app()
