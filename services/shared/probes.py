"""Shared Kubernetes liveness (`/healthz`) and readiness (`/readyz`) probe helpers."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncEngine

from .db import check_database_health, check_session_factory_health
from .redis_client import ping_redis

NO_STORE_HEADERS: dict[str, str] = {"Cache-Control": "no-store"}


def healthz_response(service_name: str) -> JSONResponse:
    """Return a non-cacheable 200 OK liveness probe response."""
    return JSONResponse(
        status_code=200,
        content={"status": "ok", "service": service_name},
        headers=NO_STORE_HEADERS,
    )


async def evaluate_readiness(
    *,
    service_name: str,
    db_checker: Callable[[], Awaitable[bool]] | None = None,
    db_engine: AsyncEngine | None = None,
    db_session_factory: Any = None,
    redis_client: Any = None,
    timeout_seconds: float = 3.0,
    is_shutting_down: bool = False,
    include_postgres: bool = True,
    extra_ready: bool = True,
) -> JSONResponse:
    """Run bounded PostgreSQL and Redis readiness checks concurrently for Kubernetes probes."""
    if is_shutting_down:
        down_checks: dict[str, bool] = (
            {"postgres": False, "redis": False} if include_postgres else {"redis": False}
        )
        return JSONResponse(
            status_code=503,
            content={
                "status": "shutting_down",
                "service": service_name,
                "checks": down_checks,
            },
            headers=NO_STORE_HEADERS,
        )

    async def _check_postgres() -> bool:
        if db_checker is not None:
            try:
                return bool(await asyncio.wait_for(db_checker(), timeout=timeout_seconds))
            except Exception:
                return False
        if db_engine is not None:
            return await check_database_health(db_engine, timeout_seconds=timeout_seconds)
        if db_session_factory is not None:
            return await check_session_factory_health(
                db_session_factory,
                timeout_seconds=timeout_seconds,
            )
        return False

    async def _check_redis() -> bool:
        return await ping_redis(redis_client, timeout_seconds=timeout_seconds)

    if include_postgres:
        pg_ok, redis_ok = await asyncio.gather(_check_postgres(), _check_redis())
        checks = {"postgres": pg_ok, "redis": redis_ok}
        is_ready = pg_ok and redis_ok and bool(extra_ready)
    else:
        redis_ok = await _check_redis()
        checks = {"redis": redis_ok}
        is_ready = redis_ok and bool(extra_ready)

    if is_ready:
        return JSONResponse(
            status_code=200,
            content={"status": "ok", "service": service_name, "checks": checks},
            headers=NO_STORE_HEADERS,
        )
    return JSONResponse(
        status_code=503,
        content={"status": "not_ready", "service": service_name, "checks": checks},
        headers=NO_STORE_HEADERS,
    )
