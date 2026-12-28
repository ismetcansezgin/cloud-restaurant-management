"""Kubernetes bootstrap runner for Alembic migrations and optional idempotent demo seeding.

Designed for `k8s/base/db-migrate-job.yaml` (Day 23, NFR-2/3/13):
1. Waits for PostgreSQL readiness (`SELECT 1`) up to `DB_WAIT_TIMEOUT_SECONDS`.
2. Acquires a PostgreSQL session-level advisory lock so concurrent bootstrap Jobs serialize safely.
3. Applies `alembic upgrade head` using `DATABASE_ADMIN_URL` in an isolated subprocess.
4. Optionally runs `scripts.seed.seed_database()` when `RUN_DEMO_SEED=true` (blocked in
   `APP_ENV=production` unless `ALLOW_PRODUCTION_SEED=true`).
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import pool, text
from sqlalchemy.ext.asyncio import create_async_engine

ROOT_DIR = Path(__file__).resolve().parents[1]
SERVICES_DIR = ROOT_DIR / "services"
for _path in (ROOT_DIR, SERVICES_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from scripts.seed import SeedSummary, seed_database  # noqa: E402

from shared.audit import configure_json_logging  # noqa: E402
from shared.db import create_db_engine, create_session_factory  # noqa: E402

ADVISORY_LOCK_KEY = 7281946201

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"", "0", "false", "no", "off"})

logger = configure_json_logging("db-bootstrap")


@dataclass(frozen=True, slots=True)
class BootstrapConfig:
    """Validated runtime configuration parsed strictly from environment variables."""

    database_admin_url: str
    run_demo_seed: bool = False
    allow_production_seed: bool = False
    app_env: str = "production"
    wait_timeout_seconds: float = 120.0
    wait_interval_seconds: float = 2.0
    alembic_config_path: Path = ROOT_DIR / "alembic.ini"


@dataclass(frozen=True, slots=True)
class BootstrapResult:
    """Sanitized outcome summary emitted after bootstrap completion."""

    migrated: bool
    seeded: bool
    seed_summary: SeedSummary | None = None


def parse_bool_env(name: str, raw: str | None, *, default: bool = False) -> bool:
    """Parse a strict boolean environment variable value."""
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    raise ValueError(
        f"Invalid boolean value for {name!r}: {raw!r}. "
        "Expected one of true/false/1/0/yes/no/on/off."
    )


def _parse_positive_float_env(name: str, raw: str | None, *, default: float) -> float:
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid numeric value for {name!r}: {raw!r}.") from exc
    if value <= 0:
        raise ValueError(f"{name!r} must be greater than 0, got {value}.")
    return value


def load_config_from_env(environ: Mapping[str, str] | None = None) -> BootstrapConfig:
    """Build and validate BootstrapConfig from process environment (never logs secrets)."""
    env = os.environ if environ is None else environ
    admin_url = (env.get("DATABASE_ADMIN_URL") or "").strip()
    if not admin_url:
        raise ValueError("DATABASE_ADMIN_URL is required and cannot be blank.")

    app_env = (env.get("APP_ENV") or "production").strip().lower() or "production"
    run_demo_seed = parse_bool_env("RUN_DEMO_SEED", env.get("RUN_DEMO_SEED"), default=False)
    allow_production_seed = parse_bool_env(
        "ALLOW_PRODUCTION_SEED",
        env.get("ALLOW_PRODUCTION_SEED"),
        default=False,
    )

    if app_env == "production" and run_demo_seed and not allow_production_seed:
        raise ValueError(
            "Refusing to run demo seed in APP_ENV='production' without "
            "ALLOW_PRODUCTION_SEED=true."
        )

    wait_timeout = _parse_positive_float_env(
        "DB_WAIT_TIMEOUT_SECONDS", env.get("DB_WAIT_TIMEOUT_SECONDS"), default=120.0
    )
    wait_interval = _parse_positive_float_env(
        "DB_WAIT_INTERVAL_SECONDS", env.get("DB_WAIT_INTERVAL_SECONDS"), default=2.0
    )

    raw_alembic_path = (env.get("ALEMBIC_CONFIG_PATH") or "").strip()
    if raw_alembic_path:
        alembic_config_path = Path(raw_alembic_path)
    elif Path("/app/alembic.ini").is_file():
        alembic_config_path = Path("/app/alembic.ini")
    else:
        alembic_config_path = ROOT_DIR / "alembic.ini"

    return BootstrapConfig(
        database_admin_url=admin_url,
        run_demo_seed=run_demo_seed,
        allow_production_seed=allow_production_seed,
        app_env=app_env,
        wait_timeout_seconds=wait_timeout,
        wait_interval_seconds=wait_interval,
        alembic_config_path=alembic_config_path,
    )


async def _default_db_probe(admin_url: str) -> None:
    engine = create_async_engine(admin_url, poolclass=pool.NullPool)
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    finally:
        await engine.dispose()


async def wait_for_database(
    admin_url: str,
    *,
    timeout_seconds: float,
    interval_seconds: float,
    probe_fn: Callable[[str], Awaitable[None]] | None = None,
) -> int:
    """Poll PostgreSQL with `SELECT 1` until reachable or timeout expires."""
    probe = _default_db_probe if probe_fn is None else probe_fn
    deadline = time.monotonic() + timeout_seconds
    attempts = 0
    last_error: str | None = None

    while True:
        attempts += 1
        try:
            await probe(admin_url)
            logger.info(
                "database_ready",
                extra={"fields": {"attempts": attempts}},
            )
            return attempts
        except Exception as exc:
            last_error = type(exc).__name__
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"PostgreSQL was not ready after {timeout_seconds:.1f}s "
                    f"({attempts} attempts, last_error={last_error})."
                ) from exc
            logger.warning(
                "database_not_ready_retrying",
                extra={
                    "fields": {
                        "attempt": attempts,
                        "error_type": last_error,
                        "sleep_seconds": round(min(interval_seconds, remaining), 2),
                    }
                },
            )
            await asyncio.sleep(min(interval_seconds, remaining))


@asynccontextmanager
async def advisory_lock(admin_url: str, lock_key: int = ADVISORY_LOCK_KEY) -> AsyncIterator[None]:
    """Hold a PostgreSQL session-level advisory lock across migration and seed steps."""
    engine = create_async_engine(admin_url, poolclass=pool.NullPool)
    try:
        async with engine.connect() as conn:
            await conn.execute(
                text("SELECT pg_advisory_lock(:lock_key)"),
                {"lock_key": lock_key},
            )
            logger.info("advisory_lock_acquired", extra={"fields": {"lock_key": lock_key}})
            try:
                yield
            finally:
                await conn.execute(
                    text("SELECT pg_advisory_unlock(:lock_key)"),
                    {"lock_key": lock_key},
                )
                logger.info("advisory_lock_released", extra={"fields": {"lock_key": lock_key}})
    finally:
        await engine.dispose()


def run_alembic_upgrade(alembic_config_path: Path, admin_url: str) -> None:
    """Apply `alembic upgrade head` in a clean subprocess to avoid nested event loops."""
    if not alembic_config_path.is_file():
        raise FileNotFoundError(f"Alembic config file not found: {alembic_config_path}")

    env = os.environ.copy()
    env["DATABASE_ADMIN_URL"] = admin_url
    env["DATABASE_URL"] = admin_url
    workdir = alembic_config_path.parent
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(alembic_config_path), "upgrade", "head"],
        cwd=workdir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Alembic upgrade head failed (exit {result.returncode}). "
            "Check database connectivity and migration state."
        )
    logger.info("alembic_upgrade_complete", extra={"fields": {"target": "head"}})


async def run_demo_seed(admin_url: str) -> SeedSummary:
    """Execute the deterministic idempotent demo seed inside an admin transaction."""
    engine = create_db_engine(admin_url)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            async with session.begin():
                summary = await seed_database(session)
        logger.info(
            "demo_seed_complete",
            extra={
                "fields": {
                    "tenants_created": summary.tenants_created,
                    "tenants_existing": summary.tenants_existing,
                    "users_created": summary.users_created,
                    "users_existing": summary.users_existing,
                    "tables_created": summary.tables_created,
                    "tables_existing": summary.tables_existing,
                    "menu_items_created": summary.menu_items_created,
                    "menu_items_existing": summary.menu_items_existing,
                }
            },
        )
        return summary
    finally:
        await engine.dispose()


async def run_bootstrap(
    config: BootstrapConfig,
    *,
    wait_fn: Callable[..., Awaitable[Any]] | None = None,
    lock_ctx: Callable[[str], Any] | None = None,
    migrate_fn: Callable[[Path, str], None] | None = None,
    seed_fn: Callable[[str], Awaitable[SeedSummary]] | None = None,
) -> BootstrapResult:
    """Run wait -> advisory lock -> Alembic upgrade head -> optional demo seed."""
    logger.info(
        "bootstrap_started",
        extra={
            "fields": {
                "app_env": config.app_env,
                "run_demo_seed": config.run_demo_seed,
                "alembic_config": str(config.alembic_config_path),
            }
        },
    )

    if wait_fn is None:
        await wait_for_database(
            config.database_admin_url,
            timeout_seconds=config.wait_timeout_seconds,
            interval_seconds=config.wait_interval_seconds,
        )
    else:
        await wait_fn(config)

    locker = advisory_lock if lock_ctx is None else lock_ctx
    migrator = run_alembic_upgrade if migrate_fn is None else migrate_fn
    seeder = run_demo_seed if seed_fn is None else seed_fn

    async with locker(config.database_admin_url):
        migrator(config.alembic_config_path, config.database_admin_url)
        summary: SeedSummary | None = None
        if config.run_demo_seed:
            summary = await seeder(config.database_admin_url)

    logger.info(
        "bootstrap_succeeded",
        extra={"fields": {"migrated": True, "seeded": config.run_demo_seed}},
    )
    return BootstrapResult(
        migrated=True,
        seeded=config.run_demo_seed,
        seed_summary=summary,
    )


def main() -> int:
    """CLI entrypoint returning process exit code 0 on success or 1 on failure."""
    try:
        config = load_config_from_env()
        asyncio.run(run_bootstrap(config))
        return 0
    except Exception as exc:
        logger.error(
            "bootstrap_failed",
            extra={"fields": {"error_type": type(exc).__name__, "reason": str(exc)}},
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
