"""FastAPI entrypoint and health/readiness probes for order-service."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from shared.audit import configure_json_logging
from shared.redis_client import close_redis, create_redis_client, ping_redis

from .config import OrderServiceSettings

SERVICE_NAME = "order-service"


async def _check_postgres(engine: AsyncEngine) -> bool:
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


def create_app(
    settings: OrderServiceSettings | None = None,
    *,
    redis_client: Any = None,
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

        engine: AsyncEngine | None = None
        if db_checker is None:
            engine = create_async_engine(cfg.database_url, pool_pre_ping=True)
        application.state.db_engine = engine
        logger.info("service_started", extra={"fields": {"port": cfg.order_service_port}})
        try:
            yield
        finally:
            if owns_redis and application.state.redis is not None:
                await close_redis(application.state.redis)
            if engine is not None:
                await engine.dispose()
            logger.info("service_stopped")

    application = FastAPI(
        title="Restaurant SaaS — Order & QR Service",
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

    @application.get("/api/v1/orders/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "service": SERVICE_NAME}

    @application.get("/api/v1/orders/readyz")
    async def readyz() -> JSONResponse:
        if db_checker is not None:
            pg_ok = bool(await db_checker())
        else:
            pg_ok = await _check_postgres(application.state.db_engine)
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
