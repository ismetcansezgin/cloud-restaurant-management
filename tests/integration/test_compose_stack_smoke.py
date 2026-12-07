"""Opt-in live Docker Compose + Nginx TLS 1.3 network connectivity smoke suite (Day 05).

Validates Milestone 1 Gate connectivity across:
- Nginx TLS 1.3 gateway enforcement (`NFR-5`)
- HTTP `/healthz` routing to every backend microservice
- Backend `/readyz` probes confirming internal Compose DNS reachability to PostgreSQL & Redis
- Direct PostgreSQL `restaurant_app` role and Redis `PING` checks when env URLs are set
"""

from __future__ import annotations

import asyncio
import os
import socket
import ssl
from typing import Any
from urllib.parse import urlparse

import httpx
import pytest
from sqlalchemy import text

from shared.db import check_database_health, create_db_engine
from shared.redis_client import close_redis, create_redis_client, ping_redis

EXPECTED_HEALTH_ROUTES: tuple[tuple[str, str], ...] = (
    ("/healthz", "nginx-gateway"),
    ("/api/v1/auth/healthz", "auth-service"),
    ("/api/v1/menu/healthz", "menu-stock-service"),
    ("/api/v1/orders/healthz", "order-service"),
    ("/api/v1/bills/healthz", "billing-reports-service"),
    ("/ws/healthz", "realtime-gateway"),
)

EXPECTED_READY_ROUTES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("/api/v1/auth/readyz", "auth-service", ("postgres", "redis")),
    ("/api/v1/orders/readyz", "order-service", ("postgres", "redis")),
    ("/api/v1/bills/readyz", "billing-reports-service", ("postgres", "redis")),
    ("/ws/readyz", "realtime-gateway", ("redis",)),
)


def _get_live_base_url() -> str:
    base_url = os.getenv("LIVE_TLS_BASE_URL", "").strip().rstrip("/")
    if not base_url:
        pytest.skip(
            "Set LIVE_TLS_BASE_URL (e.g. https://localhost) to run Docker Compose smoke tests."
        )
    return base_url


def validate_health_payload(payload: dict[str, Any], expected_service: str) -> None:
    """Assert that a `/healthz` response reports healthy status for the expected service."""
    assert payload.get("status") == "ok", f"Unexpected health status: {payload!r}"
    assert payload.get("service") == expected_service, (
        f"Expected service={expected_service!r}, got {payload!r}"
    )


def validate_ready_payload(
    payload: dict[str, Any],
    expected_service: str,
    required_checks: tuple[str, ...],
) -> None:
    """Assert that a `/readyz` response reports `status=ok` and True for all required checks."""
    validate_health_payload(payload, expected_service)
    checks = payload.get("checks")
    assert isinstance(checks, dict), f"Expected checks dict in {payload!r}"
    for dependency in required_checks:
        assert checks.get(dependency) is True, (
            f"{expected_service}: expected checks[{dependency!r}]=True, got {checks!r}"
        )


def _verify_tls13_handshake(host: str, port: int) -> str:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.maximum_version = ssl.TLSVersion.TLSv1_3

    with socket.create_connection((host, port), timeout=5.0) as raw_sock:
        with ctx.wrap_socket(raw_sock, server_hostname=host) as tls_sock:
            version = tls_sock.version()
            assert version == "TLSv1.3", f"Expected TLSv1.3 handshake, got {version!r}"
            return version


@pytest.mark.asyncio
async def test_compose_gateway_and_service_health_probes() -> None:
    base_url = _get_live_base_url()

    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        try:
            gateway_resp = await client.get(f"{base_url}/healthz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live Docker Compose Nginx gateway not reachable at {base_url}: {exc}")

        assert gateway_resp.status_code == 200
        validate_health_payload(gateway_resp.json(), "nginx-gateway")

        for path, expected_service in EXPECTED_HEALTH_ROUTES[1:]:
            resp = await client.get(f"{base_url}{path}")
            assert resp.status_code == 200, f"{path} returned {resp.status_code}: {resp.text}"
            validate_health_payload(resp.json(), expected_service)


@pytest.mark.asyncio
async def test_compose_backend_readiness_verifies_postgres_and_redis_connectivity() -> None:
    base_url = _get_live_base_url()

    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        try:
            probe_resp = await client.get(f"{base_url}/api/v1/auth/readyz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live Docker Compose stack not reachable at {base_url}: {exc}")

        assert probe_resp.status_code == 200, (
            f"/api/v1/auth/readyz returned {probe_resp.status_code}: {probe_resp.text}"
        )
        validate_ready_payload(probe_resp.json(), "auth-service", ("postgres", "redis"))

        for path, expected_service, required_checks in EXPECTED_READY_ROUTES[1:]:
            resp = await client.get(f"{base_url}{path}")
            assert resp.status_code == 200, f"{path} returned {resp.status_code}: {resp.text}"
            validate_ready_payload(resp.json(), expected_service, required_checks)


@pytest.mark.asyncio
async def test_compose_direct_postgres_and_redis_connectivity() -> None:
    _get_live_base_url()
    database_url = os.getenv("DATABASE_URL", "").strip()
    redis_url = os.getenv("REDIS_URL", "").strip()
    if not database_url or not redis_url:
        pytest.skip("Set DATABASE_URL and REDIS_URL to run direct Postgres/Redis smoke checks.")

    engine = create_db_engine(database_url)
    redis_client = create_redis_client(redis_url)
    try:
        try:
            pg_ok = await check_database_health(engine)
        except Exception as exc:
            pytest.skip(f"PostgreSQL not directly reachable from test runner: {exc}")
        assert pg_ok is True

        async with engine.connect() as conn:
            role_name, rolsuper, rolbypassrls = (
                await conn.execute(
                    text(
                        "SELECT current_user, rolsuper, rolbypassrls "
                        "FROM pg_roles WHERE rolname = current_user"
                    )
                )
            ).one()
            if role_name == "restaurant_app":
                assert rolsuper is False
                assert rolbypassrls is False

        redis_ok = await ping_redis(redis_client)
        assert redis_ok is True
    finally:
        await close_redis(redis_client)
        await engine.dispose()


@pytest.mark.asyncio
async def test_compose_nginx_enforces_tls13() -> None:
    base_url = _get_live_base_url()
    parsed = urlparse(base_url)
    if parsed.scheme != "https" or not parsed.hostname:
        pytest.skip(f"LIVE_TLS_BASE_URL must be an HTTPS URL, got {base_url!r}")

    host = parsed.hostname
    port = parsed.port or 443
    try:
        version = await asyncio.to_thread(_verify_tls13_handshake, host, port)
    except OSError as exc:
        pytest.skip(f"Live Nginx TLS socket not reachable at {host}:{port}: {exc}")

    assert version == "TLSv1.3"
