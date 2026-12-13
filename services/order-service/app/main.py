"""FastAPI entrypoint and health/readiness probes for order-service."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncEngine

from shared.audit import configure_json_logging
from shared.db import check_database_health, create_db_engine, create_session_factory
from shared.qr_protection import QRRateLimitMiddleware
from shared.redis_client import close_redis, create_redis_client, ping_redis

from .config import OrderServiceSettings
from .idempotency import IdempotencyKeyMiddleware
from .kds_router import router as kds_router
from .qr_router import router as qr_router
from .router import SoldOutError
from .router import router as order_router

SERVICE_NAME = "order-service"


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
        owns_redis = redis_client is None
        application.state.redis = (
            redis_client if redis_client is not None else create_redis_client(cfg.redis_url)
        )

        owns_engine = db_engine is None and db_checker is None
        engine: AsyncEngine | None = db_engine
        if owns_engine:
            engine = create_db_engine(cfg.database_url)
        application.state.db_engine = engine
        if db_session_factory is not None:
            application.state.db_session_factory = db_session_factory
        elif engine is not None:
            application.state.db_session_factory = create_session_factory(engine)

        logger.info("service_started", extra={"fields": {"port": cfg.order_service_port}})
        try:
            yield
        finally:
            if owns_redis and application.state.redis is not None:
                await close_redis(application.state.redis)
            if owns_engine and engine is not None:
                await engine.dispose()
            logger.info("service_stopped")

    application = FastAPI(
        title="Restaurant SaaS — Order & QR Service",
        version="0.1.0",
        lifespan=lifespan,
    )
    application.state.settings = cfg
    if redis_client is not None:
        application.state.redis = redis_client
    if db_engine is not None:
        application.state.db_engine = db_engine
    if db_session_factory is not None:
        application.state.db_session_factory = db_session_factory

    # Register IdempotencyKeyMiddleware and QRRateLimitMiddleware before CORSMiddleware
    # (LIFO execution order) so CORS headers wrap 429/401/400 middleware responses.
    application.add_middleware(IdempotencyKeyMiddleware)
    application.add_middleware(QRRateLimitMiddleware)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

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

    application.include_router(order_router)
    application.include_router(kds_router)
    application.include_router(qr_router)

    @application.get("/api/v1/orders/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "service": SERVICE_NAME}

    @application.get("/api/v1/orders/readyz")
    async def readyz() -> JSONResponse:
        if db_checker is not None:
            pg_ok = bool(await db_checker())
        elif application.state.db_engine is not None:
            pg_ok = await check_database_health(application.state.db_engine)
        else:
            pg_ok = False

        redis_ok = await ping_redis(application.state.redis)
        checks = {"postgres": pg_ok, "redis": redis_ok}
        if pg_ok and redis_ok:
            return JSONResponse(
                status_code=200,
                content={"status": "ok", "service": SERVICE_NAME, "checks": checks},
            )
        return JSONResponse(
            status_code=503,
            content={"status": "not_ready", "service": SERVICE_NAME, "checks": checks},
        )

    return application


app = create_app()
