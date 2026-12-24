"""Async SQLAlchemy engine, session factory, and transaction-scoped RLS helpers."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from .auth import CurrentUser, get_current_user
from .config import get_settings


def create_db_engine(database_url: str | None = None, *, echo: bool = False) -> AsyncEngine:
    """Create an async SQLAlchemy engine using asyncpg with pre-ping enabled."""
    settings = get_settings()
    url = database_url or settings.database_url
    effective_echo = False if settings.is_strict_env else bool(echo)
    return create_async_engine(
        url,
        echo=effective_echo,
        pool_pre_ping=True,
        pool_size=10,
        max_overflow=20,
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Build an AsyncSession factory with expire_on_commit disabled for async endpoints."""
    return async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )


async def set_tenant_context(session: AsyncSession, tenant_id: UUID | str) -> UUID:
    """Bind PostgreSQL `app.tenant_id` locally to the active transaction (`SET LOCAL`)."""
    parsed_id = tenant_id if isinstance(tenant_id, UUID) else UUID(str(tenant_id))
    await session.execute(
        text("SELECT set_config('app.tenant_id', :tenant_id, true)"),
        {"tenant_id": str(parsed_id)},
    )
    return parsed_id


async def check_database_health(
    engine: AsyncEngine,
    *,
    timeout_seconds: float = 3.0,
) -> bool:
    """Execute a bounded `SELECT 1` readiness probe against PostgreSQL."""

    async def _probe() -> bool:
        async with engine.connect() as conn:
            result = await conn.execute(text("SELECT 1"))
            return result.scalar() == 1

    try:
        return bool(await asyncio.wait_for(_probe(), timeout=timeout_seconds))
    except Exception:
        return False


async def check_session_factory_health(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    timeout_seconds: float = 3.0,
) -> bool:
    """Execute a bounded `SELECT 1` readiness probe using an AsyncSession factory."""

    async def _probe() -> bool:
        async with session_factory() as session:
            result = await session.execute(text("SELECT 1"))
            return result.scalar() == 1

    try:
        return bool(await asyncio.wait_for(_probe(), timeout=timeout_seconds))
    except Exception:
        return False


@asynccontextmanager
async def tenant_session(
    session_factory: async_sessionmaker[AsyncSession],
    tenant_id: UUID | str,
) -> AsyncIterator[AsyncSession]:
    """Open an atomic transaction bound to `tenant_id` for background or non-HTTP callers."""
    async with session_factory() as session:
        async with session.begin():
            await set_tenant_context(session, tenant_id)
            yield session


def _resolve_session_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    factory = getattr(request.app.state, "db_session_factory", None)
    if factory is not None:
        return factory

    engine = getattr(request.app.state, "db_engine", None)
    if engine is None:
        engine = create_db_engine()
        request.app.state.db_engine = engine

    factory = create_session_factory(engine)
    request.app.state.db_session_factory = factory
    return factory


async def get_db_session(request: Request) -> AsyncIterator[AsyncSession]:
    """Yield an unbound AsyncSession for public endpoints (e.g., login slug resolution)."""
    factory = _resolve_session_factory(request)
    async with factory() as session:
        async with session.begin():
            yield session


async def get_tenant_db_session(
    request: Request,
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> AsyncIterator[AsyncSession]:
    """Yield an AsyncSession bound to the authenticated user's JWT tenant_id via RLS."""
    factory = _resolve_session_factory(request)
    async with factory() as session:
        async with session.begin():
            await set_tenant_context(session, current_user.tenant_id)
            yield session
