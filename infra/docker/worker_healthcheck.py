#!/usr/bin/env python3
"""Healthcheck probe for background worker containers (e.g., stock-worker, Day 10–13).

Verifies live connectivity to Redis (`PING`) and PostgreSQL (`SELECT 1`), plus
optional worker event-loop heartbeat freshness (`WORKER_HEARTBEAT_PATH`) when
`WORKER_REQUIRE_HEARTBEAT=true`. Exits with code 0 when all checks pass, or 1 otherwise.
"""

from __future__ import annotations

import argparse
import asyncio
import json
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
    """Return True when the worker heartbeat file exists, is non-empty, and is fresh."""
    path = Path(heartbeat_path)
    if not path.is_file():
        return False
    stat_info = path.stat()
    if stat_info.st_size <= 0:
        return False
    current_ts = time.time() if now is None else now
    age_seconds = current_ts - stat_info.st_mtime
    return age_seconds <= max_age_seconds


def read_heartbeat_metadata(heartbeat_path: str | Path) -> dict[str, object] | None:
    """Read structured JSON metadata (or legacy ISO timestamp text) from a heartbeat file."""
    path = Path(heartbeat_path)
    if not path.is_file():
        return None
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {"timestamp": raw}
    if isinstance(parsed, dict):
        return parsed
    return {"timestamp": raw}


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

    async def _check_redis() -> bool:
        return bool(redis_url.strip()) and await r_probe(redis_url.strip(), timeout_seconds)

    async def _check_postgres() -> bool:
        return bool(database_url.strip()) and await p_probe(database_url.strip(), timeout_seconds)

    redis_ok, postgres_ok = await asyncio.gather(_check_redis(), _check_postgres())
    checks: dict[str, bool] = {"redis": redis_ok, "postgres": postgres_ok}
    if heartbeat_path is not None:
        checks["heartbeat"] = check_heartbeat_fresh(
            heartbeat_path,
            max_age_seconds=heartbeat_max_age_seconds,
        )
    return checks


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Kubernetes liveness and readiness probe for stock-worker.",
    )
    parser.add_argument(
        "--mode",
        choices=("readiness", "liveness"),
        default="readiness",
        help="liveness checks heartbeat freshness only; readiness checks Redis + PG (+ heartbeat).",
    )
    parser.add_argument(
        "--require-heartbeat",
        action="store_true",
        help="Require fresh worker heartbeat file during readiness probe.",
    )
    parser.add_argument(
        "--heartbeat-path",
        default=None,
        help="Override WORKER_HEARTBEAT_PATH.",
    )
    parser.add_argument(
        "--heartbeat-max-age",
        type=float,
        default=None,
        help="Override WORKER_HEARTBEAT_MAX_AGE_SECONDS.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="Override WORKER_HEALTHCHECK_TIMEOUT_SECONDS.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    resolved_heartbeat_path = args.heartbeat_path or os.getenv(
        "WORKER_HEARTBEAT_PATH", "/tmp/stock-worker-heartbeat"
    )
    heartbeat_max_age = (
        args.heartbeat_max_age
        if args.heartbeat_max_age is not None
        else float(
            os.getenv("WORKER_HEARTBEAT_MAX_AGE_SECONDS", str(DEFAULT_HEARTBEAT_MAX_AGE_SECONDS))
        )
    )

    if args.mode == "liveness":
        heartbeat_ok = check_heartbeat_fresh(
            resolved_heartbeat_path,
            max_age_seconds=heartbeat_max_age,
        )
        if heartbeat_ok:
            return 0
        print(
            f"[worker-healthcheck] Liveness failed: "
            f"{{'heartbeat': False, 'path': {resolved_heartbeat_path!r}}}",
            file=sys.stderr,
        )
        return 1

    redis_url = os.getenv("REDIS_URL", "")
    database_url = os.getenv("DATABASE_URL", "")
    timeout_seconds = (
        args.timeout
        if args.timeout is not None
        else float(os.getenv("WORKER_HEALTHCHECK_TIMEOUT_SECONDS", str(DEFAULT_TIMEOUT_SECONDS)))
    )
    require_heartbeat = (
        args.require_heartbeat
        or args.heartbeat_path is not None
        or os.getenv("WORKER_REQUIRE_HEARTBEAT", "false").strip().lower() == "true"
    )
    heartbeat_path = resolved_heartbeat_path if require_heartbeat else None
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
