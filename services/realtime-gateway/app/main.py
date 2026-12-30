"""FastAPI WebSocket gateway entrypoint, hardened probes, and /ws handler."""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from shared.audit import configure_json_logging
from shared.cors import configure_cors
from shared.probes import NO_STORE_HEADERS, evaluate_readiness, healthz_response
from shared.redis_client import close_redis, create_redis_client

from .auth import (
    CANONICAL_EVENT_CHANNELS,
    ROLE_ALLOWED_CHANNELS,
    ROLE_ALLOWED_EVENTS,
    WS_CLOSE_FORBIDDEN_CHANNEL,
    WS_CLOSE_UNAUTHORIZED,
    authenticate_websocket,
    extract_token,
    parse_channels,
    revalidate_active_session,
    validate_websocket_origin,
)
from .config import RealtimeGatewaySettings
from .hub import WS_CLOSE_GOING_AWAY, ClientConnection, TenantRoomHub, utc_now_z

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
    "WS_CLOSE_GOING_AWAY",
    "WS_CLOSE_UNAUTHORIZED",
    "_extract_token",
    "_parse_channels",
    "app",
    "create_app",
]


_utc_now_z = utc_now_z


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
        application.state.is_shutting_down = False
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
        logger.info(
            "service_started",
            extra={
                "fields": {
                    "port": cfg.realtime_gateway_port,
                    "app_env": cfg.app_env,
                    "log_level": cfg.log_level,
                }
            },
        )
        try:
            yield
        finally:
            application.state.is_shutting_down = True
            await hub.stop(
                close_timeout=cfg.ws_close_timeout_seconds,
                drain_timeout=cfg.ws_shutdown_drain_seconds,
            )
            if owns_redis and application.state.redis is not None:
                await close_redis(application.state.redis)
            logger.info("service_stopped")

    application = FastAPI(
        title="Restaurant SaaS — Realtime WebSocket Gateway",
        version="0.1.0",
        debug=False,
        docs_url=None if cfg.is_strict_env else "/docs",
        redoc_url=None if cfg.is_strict_env else "/redoc",
        openapi_url=None if cfg.is_strict_env else "/openapi.json",
        lifespan=lifespan,
    )
    application.state.settings = cfg
    application.state.is_shutting_down = False
    application.state.redis = redis_client
    application.state.hub = None

    configure_cors(application, cfg)

    @application.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        logger.error(
            "unhandled_exception",
            extra={
                "fields": {
                    "path": request.url.path,
                    "method": request.method,
                    "error_type": type(exc).__name__,
                }
            },
        )
        return JSONResponse(
            status_code=500,
            content={"detail": "Internal server error."},
            headers=NO_STORE_HEADERS,
        )

    @application.get("/ws/healthz")
    @application.get("/healthz", include_in_schema=False)
    async def healthz() -> JSONResponse:
        return healthz_response(SERVICE_NAME)

    @application.get("/ws/readyz")
    @application.get("/readyz", include_in_schema=False)
    async def readyz() -> JSONResponse:
        hub = getattr(application.state, "hub", None)
        redis_conn = getattr(application.state, "redis", None)
        requires_listener = callable(getattr(redis_conn, "pubsub", None))
        hub_ok = True if (hub is None or not requires_listener) else bool(hub.is_listener_running)
        return await evaluate_readiness(
            service_name=SERVICE_NAME,
            include_postgres=False,
            redis_client=redis_conn,
            timeout_seconds=cfg.readiness_probe_timeout_seconds,
            is_shutting_down=bool(getattr(application.state, "is_shutting_down", False)),
            extra_ready=hub_ok,
        )

    @application.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket) -> None:
        active_hub = getattr(application.state, "hub", None)
        if getattr(application.state, "is_shutting_down", False) or (
            active_hub is not None and active_hub.is_draining
        ):
            await websocket.close(
                code=WS_CLOSE_GOING_AWAY,
                reason="Server shutting down",
            )
            return

        if not validate_websocket_origin(websocket, cfg):
            await websocket.close(
                code=WS_CLOSE_FORBIDDEN_CHANNEL,
                reason="Forbidden origin",
            )
            return

        ctx, close_code, close_reason = await authenticate_websocket(
            websocket,
            cfg,
            getattr(application.state, "redis", None),
        )
        if ctx is None:
            # Accept then immediately close so browsers receive real RFC 6455
            # close codes (4401/4403) instead of HTTP 403 -> opaque 1006.
            try:
                await websocket.accept()
                await websocket.close(
                    code=close_code or WS_CLOSE_UNAUTHORIZED,
                    reason=close_reason or "Unauthorized",
                )
            except Exception:
                pass
            return

        await websocket.accept()
        hub: TenantRoomHub = application.state.hub
        conn = ClientConnection(
            websocket=websocket,
            tenant_id=ctx.tenant_id,
            user_id=ctx.user_id,
            role=ctx.role,
            channels=frozenset(ctx.channels),
            jti=ctx.jti,
            exp=ctx.exp,
            client_id=ctx.client_id,
            iat=ctx.iat,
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

            last_activity = time.monotonic()
            last_revalidation = last_activity
            revalidation_interval = min(
                cfg.ws_revalidation_interval_seconds,
                cfg.ws_idle_timeout_seconds,
            )

            while True:
                elapsed_idle = time.monotonic() - last_activity
                remaining_idle = cfg.ws_idle_timeout_seconds - elapsed_idle
                if remaining_idle <= 0:
                    try:
                        await websocket.close(code=1000, reason="Idle timeout")
                    except Exception:
                        pass
                    break

                wait_timeout = min(remaining_idle, revalidation_interval)
                try:
                    frame = await asyncio.wait_for(
                        websocket.receive(),
                        timeout=wait_timeout,
                    )
                except TimeoutError:
                    now_mono = time.monotonic()
                    if now_mono - last_activity >= cfg.ws_idle_timeout_seconds:
                        try:
                            await websocket.close(code=1000, reason="Idle timeout")
                        except Exception:
                            pass
                        break

                    session_ok, close_reason = await revalidate_active_session(
                        conn.jti,
                        conn.exp,
                        getattr(application.state, "redis", None),
                        user_id=conn.user_id,
                        iat=conn.iat,
                    )
                    last_revalidation = now_mono
                    if not session_ok:
                        try:
                            await websocket.close(
                                code=WS_CLOSE_UNAUTHORIZED,
                                reason=close_reason or "Unauthorized",
                            )
                        except Exception:
                            pass
                        break
                    continue

                if frame.get("type") == "websocket.disconnect":
                    return

                last_activity = time.monotonic()

                raw_text = frame.get("text")
                if not isinstance(raw_text, str):
                    if last_activity - last_revalidation >= 1.0:
                        session_ok, close_reason = await revalidate_active_session(
                            conn.jti,
                            conn.exp,
                            getattr(application.state, "redis", None),
                            user_id=conn.user_id,
                            iat=conn.iat,
                        )
                        last_revalidation = last_activity
                        if not session_ok:
                            try:
                                await websocket.close(
                                    code=WS_CLOSE_UNAUTHORIZED,
                                    reason=close_reason or "Unauthorized",
                                )
                            except Exception:
                                pass
                            break
                    continue

                if len(raw_text.encode("utf-8")) > cfg.ws_max_message_bytes:
                    try:
                        await websocket.close(code=1009, reason="Message too big")
                    except Exception:
                        pass
                    break

                try:
                    message = json.loads(raw_text)
                except json.JSONDecodeError:
                    message = None

                is_ping = isinstance(message, dict) and message.get("type") == "ping"
                if is_ping or (last_activity - last_revalidation >= 1.0):
                    session_ok, close_reason = await revalidate_active_session(
                        conn.jti,
                        conn.exp,
                        getattr(application.state, "redis", None),
                        user_id=conn.user_id,
                        iat=conn.iat,
                    )
                    last_revalidation = last_activity
                    if not session_ok:
                        try:
                            await websocket.close(
                                code=WS_CLOSE_UNAUTHORIZED,
                                reason=close_reason or "Unauthorized",
                            )
                        except Exception:
                            pass
                        break

                if is_ping:
                    sent_pong = await conn.send_json(
                        {
                            "type": "pong",
                            "timestamp": utc_now_z(),
                        },
                        send_timeout=cfg.ws_send_timeout_seconds,
                    )
                    if not sent_pong:
                        break
        except WebSocketDisconnect:
            return
        finally:
            await hub.unregister(conn)

    return application


app = create_app()
