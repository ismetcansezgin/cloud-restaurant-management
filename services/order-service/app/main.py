"""FastAPI entrypoint and hardened health/readiness probes for order-service."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.types import ASGIApp, Receive, Scope, Send

from shared.audit import configure_json_logging
from shared.cors import configure_cors
from shared.db import create_db_engine, create_session_factory
from shared.probes import NO_STORE_HEADERS, evaluate_readiness, healthz_response
from shared.qr_protection import QRRateLimitMiddleware
from shared.redis_client import close_redis, create_redis_client

from .config import OrderServiceSettings
from .idempotency import IdempotencyKeyMiddleware
from .kds_router import router as kds_router
from .qr_router import router as qr_router
from .router import SoldOutError
from .router import router as order_router
from .snapshot_router import router as snapshot_router

SERVICE_NAME = "order-service"

_PROBE_PATHS: frozenset[str] = frozenset(
    {
        "/healthz",
        "/readyz",
        "/api/v1/orders/healthz",
        "/api/v1/orders/readyz",
    }
)


class InFlightRequestTrackerMiddleware:
    """Pure-ASGI middleware tracking active non-probe HTTP requests for graceful drain."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http" or scope.get("path", "") in _PROBE_PATHS:
            await self.app(scope, receive, send)
            return

        fastapi_app = scope.get("app")
        app_state = getattr(fastapi_app, "state", None)
        if app_state is None or not hasattr(app_state, "in_flight_drained"):
            await self.app(scope, receive, send)
            return

        app_state.in_flight_requests = int(getattr(app_state, "in_flight_requests", 0)) + 1
        app_state.in_flight_drained.clear()
        try:
            await self.app(scope, receive, send)
        finally:
            remaining = max(0, int(getattr(app_state, "in_flight_requests", 0)) - 1)
            app_state.in_flight_requests = remaining
            if remaining == 0:
                app_state.in_flight_drained.set()


async def drain_in_flight_requests(
    application: FastAPI,
    *,
    timeout_seconds: float = 25.0,
    logger: logging.Logger | None = None,
) -> tuple[bool, int]:
    """Mark order-service shutting down and wait for active requests to finish committing."""
    application.state.is_shutting_down = True
    in_flight = int(getattr(application.state, "in_flight_requests", 0))
    if in_flight <= 0:
        return True, 0

    if logger is not None:
        logger.info(
            "order_shutdown_drain_started",
            extra={
                "fields": {
                    "in_flight_requests": in_flight,
                    "timeout_seconds": timeout_seconds,
                }
            },
        )

    drained_event: asyncio.Event | None = getattr(application.state, "in_flight_drained", None)
    drained_cleanly = True
    if drained_event is not None:
        try:
            await asyncio.wait_for(drained_event.wait(), timeout=timeout_seconds)
        except TimeoutError:
            drained_cleanly = False

    remaining = int(getattr(application.state, "in_flight_requests", 0))
    if logger is not None:
        logger.info(
            "order_shutdown_drain_completed",
            extra={
                "fields": {
                    "drained_cleanly": drained_cleanly,
                    "remaining_in_flight": remaining,
                }
            },
        )
    return drained_cleanly, remaining


def create_app(
    settings: OrderServiceSettings | None = None,
    *,
    redis_client: Any = None,
    db_engine: AsyncEngine | None = None,
    db_session_factory: Any = None,
    db_checker: Callable[[], Awaitable[bool]] | None = None,
) -> FastAPI:
    """Build and configure the order-service FastAPI application."""
    cfg = settings or OrderServiceSettings()
    logger = configure_json_logging(SERVICE_NAME, cfg.log_level)

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        application.state.is_shutting_down = False
        owns_redis = redis_client is None
        application.state.redis = (
            redis_client if redis_client is not None else create_redis_client(cfg.redis_url)
        )

        owns_engine = db_engine is None and db_checker is None
        engine: AsyncEngine | None = db_engine
        if owns_engine:
            engine = create_db_engine(cfg.database_url, echo=False)
        application.state.db_engine = engine
        if db_session_factory is not None:
            application.state.db_session_factory = db_session_factory
        elif engine is not None:
            application.state.db_session_factory = create_session_factory(engine)

        logger.info(
            "service_started",
            extra={
                "fields": {
                    "port": cfg.order_service_port,
                    "app_env": cfg.app_env,
                    "log_level": cfg.log_level,
                }
            },
        )
        try:
            yield
        finally:
            await drain_in_flight_requests(
                application,
                timeout_seconds=cfg.order_shutdown_drain_timeout_seconds,
                logger=logger,
            )
            if owns_redis and application.state.redis is not None:
                await close_redis(application.state.redis)
            if owns_engine and engine is not None:
                await engine.dispose()
            logger.info("service_stopped")

    application = FastAPI(
        title="Restaurant SaaS — Order & QR Service",
        version="0.1.0",
        debug=False,
        docs_url=None if cfg.is_strict_env else "/docs",
        redoc_url=None if cfg.is_strict_env else "/redoc",
        openapi_url=None if cfg.is_strict_env else "/openapi.json",
        lifespan=lifespan,
    )
    application.state.settings = cfg
    application.state.is_shutting_down = False
    application.state.in_flight_requests = 0
    drained_event = asyncio.Event()
    drained_event.set()
    application.state.in_flight_drained = drained_event
    application.state.redis = redis_client
    application.state.db_engine = db_engine
    application.state.db_session_factory = db_session_factory

    # Register InFlightRequestTrackerMiddleware outermost (LIFO) so even 429/401/400
    # middleware responses are tracked accurately during shutdown drain.
    application.add_middleware(IdempotencyKeyMiddleware)
    application.add_middleware(QRRateLimitMiddleware)
    configure_cors(application, cfg)
    application.add_middleware(InFlightRequestTrackerMiddleware)

    @application.exception_handler(SoldOutError)
    async def sold_out_exception_handler(
        request: Request,
        exc: SoldOutError,
    ) -> JSONResponse:
        del request
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={
                "detail": "This item is currently sold out",
                "menu_item_id": str(exc.menu_item_id),
            },
        )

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

    application.include_router(order_router)
    application.include_router(snapshot_router)
    application.include_router(kds_router)
    application.include_router(qr_router)

    @application.get("/api/v1/orders/healthz")
    @application.get("/healthz", include_in_schema=False)
    async def healthz() -> JSONResponse:
        return healthz_response(SERVICE_NAME)

    @application.get("/api/v1/orders/readyz")
    @application.get("/readyz", include_in_schema=False)
    async def readyz() -> JSONResponse:
        return await evaluate_readiness(
            service_name=SERVICE_NAME,
            db_checker=db_checker,
            db_engine=getattr(application.state, "db_engine", None),
            db_session_factory=getattr(application.state, "db_session_factory", None),
            redis_client=getattr(application.state, "redis", None),
            timeout_seconds=cfg.readiness_probe_timeout_seconds,
            is_shutting_down=bool(getattr(application.state, "is_shutting_down", False)),
        )

    return application


app = create_app()
