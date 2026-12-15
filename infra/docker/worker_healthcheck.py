#!/usr/bin/env python3
"""Healthcheck probe for background worker containers (e.g., stock-worker, Day 10–13).

Verifies live connectivity to Redis (`PING`) and PostgreSQL (`SELECT 1`), plus
optional worker event-loop heartbeat freshness (`WORKER_HEARTBEAT_PATH`) when
`WORKER_REQUIRE_HEARTBEAT=true`. Exits with code 0 when all checks pass, or 1 otherwise.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

import asyncpg
from redis.asyncio import Redis

DEFAULT_TIMEOUT_SECONDS = 3.0
DEFAULT_HEARTBEAT_MAX_AGE_SECONDS = 60.0


def normalize_asyncpg_dsn(database_url: str) -> str:
    """Convert SQLAlchemy asyncpg DSN (`postgresql+asyncpg://`) to raw `postgresql://`."""
    cleaned = database_url.strip()
    if cleaned.startswith("postgresql+asyncpg://"):
        return "postgresql://" + cleaned.removeprefix("postgresql+asyncpg://")
    if cleaned.startswith("postgres+asyncpg://"):
        return "postgres://" + cleaned.removeprefix("postgres+asyncpg://")
    return cleaned


def check_heartbeat_fresh(
    heartbeat_path: str | Path,
    *,
    max_age_seconds: float = DEFAULT_HEARTBEAT_MAX_AGE_SECONDS,
    now: float | None = None,
) -> bool:
    """Return True when the worker heartbeat file exists and was updated within max_age_seconds."""
    path = Path(heartbeat_path)
    if not path.is_file():
        return False
    current_ts = time.time() if now is None else now
    age_seconds = current_ts - path.stat().st_mtime
    return age_seconds <= max_age_seconds


async def _default_redis_probe(redis_url: str, probe_timeout: float) -> bool:
    client = Redis.from_url(
        redis_url,
        encoding="utf-8",
        decode_responses=True,
        socket_timeout=probe_timeout,
        socket_connect_timeout=probe_timeout,
    )
    try:
        return bool(await asyncio.wait_for(client.ping(), timeout=probe_timeout))
    except Exception:
        return False
    finally:
        await client.aclose()


async def _default_postgres_probe(database_url: str, probe_timeout: float) -> bool:
    dsn = normalize_asyncpg_dsn(database_url)
    conn: asyncpg.Connection | None = None
    try:
        conn = await asyncio.wait_for(
            asyncpg.connect(dsn=dsn, timeout=probe_timeout),
            timeout=probe_timeout,
        )
        value = await asyncio.wait_for(conn.fetchval("SELECT 1"), timeout=probe_timeout)
        return value == 1
    except Exception:
        return False
    finally:
        if conn is not None:
            await conn.close()


async def check_worker_dependencies(
    *,
    redis_url: str,
    database_url: str,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    heartbeat_path: str | Path | None = None,
    heartbeat_max_age_seconds: float = DEFAULT_HEARTBEAT_MAX_AGE_SECONDS,
    redis_probe: Callable[[str, float], Awaitable[bool]] | None = None,
    postgres_probe: Callable[[str, float], Awaitable[bool]] | None = None,
) -> dict[str, bool]:
    """Check Redis, PostgreSQL, and optional worker heartbeat freshness."""
    r_probe = redis_probe or _default_redis_probe
    p_probe = postgres_probe or _default_postgres_probe

    redis_ok = bool(redis_url.strip()) and await r_probe(redis_url.strip(), timeout_seconds)
    postgres_ok = bool(database_url.strip()) and await p_probe(
        database_url.strip(), timeout_seconds
    )
    checks: dict[str, bool] = {"redis": redis_ok, "postgres": postgres_ok}
    if heartbeat_path is not None:
        checks["heartbeat"] = check_heartbeat_fresh(
            heartbeat_path,
            max_age_seconds=heartbeat_max_age_seconds,
        )
    return checks


def main() -> int:
    redis_url = os.getenv("REDIS_URL", "")
    database_url = os.getenv("DATABASE_URL", "")
    timeout_seconds = float(
        os.getenv("WORKER_HEALTHCHECK_TIMEOUT_SECONDS", str(DEFAULT_TIMEOUT_SECONDS))
    )
    require_heartbeat = os.getenv("WORKER_REQUIRE_HEARTBEAT", "false").strip().lower() == "true"
    heartbeat_path = (
        os.getenv("WORKER_HEARTBEAT_PATH", "/tmp/stock-worker-heartbeat")
        if require_heartbeat
        else None
    )
    heartbeat_max_age = float(
        os.getenv("WORKER_HEARTBEAT_MAX_AGE_SECONDS", str(DEFAULT_HEARTBEAT_MAX_AGE_SECONDS))
    )
    checks = asyncio.run(
        check_worker_dependencies(
            redis_url=redis_url,
            database_url=database_url,
            timeout_seconds=timeout_seconds,
            heartbeat_path=heartbeat_path,
            heartbeat_max_age_seconds=heartbeat_max_age,
        )
    )
    if all(checks.values()):
        return 0
    print(f"[worker-healthcheck] Unhealthy dependencies: {checks}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
