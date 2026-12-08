"""Unit tests for Day 06 Nginx menu/billing upstreams and shared tests/conftest.py fixtures."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

import pytest
from tests.conftest import (
    InMemoryRedis,
    build_isolated_db_urls,
    validate_pg_identifier,
)

from shared.config import BaseServiceSettings
from shared.models import UserRole
from shared.security import decode_jwt_token

ROOT_DIR = Path(__file__).resolve().parents[2]
NGINX_CONF = ROOT_DIR / "infra" / "nginx" / "nginx.conf"


def _extract_location_block(nginx_text: str, location_header: str) -> str:
    pattern = re.compile(
        re.escape(location_header) + r"\s*\{(?P<body>[^}]*)\}",
        re.MULTILINE,
    )
    match = pattern.search(nginx_text)
    assert match is not None, f"Could not find Nginx location block {location_header!r}"
    return match.group("body")


def test_nginx_menu_stock_and_billing_upstreams_preserve_headers_and_streaming() -> None:
    nginx_text = NGINX_CONF.read_text(encoding="utf-8")

    # Server-level shared headers & HTTP/1.1 connection reuse
    assert 'proxy_set_header Connection        "";' in nginx_text
    assert "proxy_set_header X-Forwarded-Host  $host;" in nginx_text
    assert "proxy_set_header X-Forwarded-Port  $server_port;" in nginx_text

    menu_block = _extract_location_block(
        nginx_text,
        "location ~ ^/api/v1/(menu|tables|audit-logs)(/|$)",
    )
    assert "http://menu-stock-service:8002" in menu_block
    assert "proxy_pass $upstream_menu;" in menu_block
    assert "proxy_buffering off;" in menu_block
    assert "proxy_next_upstream error timeout http_502 http_503 http_504;" in menu_block
    # Location must not override server-level proxy_set_header or add_header inheritance
    assert "proxy_set_header" not in menu_block
    assert "add_header" not in menu_block

    billing_block = _extract_location_block(
        nginx_text,
        "location ~ ^/api/v1/(bills|reports)(/|$)",
    )
    assert "http://billing-reports-service:8004" in billing_block
    assert "proxy_pass $upstream_billing;" in billing_block
    assert "proxy_buffering off;" in billing_block
    assert "proxy_read_timeout 60s;" in billing_block
    assert "proxy_next_upstream error timeout http_502 http_503 http_504;" in billing_block
    assert "proxy_set_header" not in billing_block
    assert "add_header" not in billing_block


def test_validate_pg_identifier_and_build_isolated_db_urls() -> None:
    valid_name = "restaurant_saas_test_a1b2c3d4"
    assert validate_pg_identifier(valid_name) == valid_name

    for invalid in (
        "",
        "UpperCase",
        "bad-hyphen",
        "drop; --",
        "1starts_with_digit",
        "a" * 64,
    ):
        with pytest.raises(ValueError):
            validate_pg_identifier(invalid)

    maint, iso_admin, iso_app, app_role = build_isolated_db_urls(
        "postgresql+asyncpg://postgres:adminpw@127.0.0.1:5432/restaurant_saas",
        "postgresql+asyncpg://restaurant_app:apppw@127.0.0.1:5432/restaurant_saas",
        "restaurant_saas_test_deadbeef",
    )
    assert maint == "postgresql+asyncpg://postgres:adminpw@127.0.0.1:5432/postgres"
    assert iso_admin == (
        "postgresql+asyncpg://postgres:adminpw@127.0.0.1:5432/restaurant_saas_test_deadbeef"
    )
    assert iso_app == (
        "postgresql+asyncpg://restaurant_app:apppw@127.0.0.1:5432/restaurant_saas_test_deadbeef"
    )
    assert app_role == "restaurant_app"


def test_shared_auth_header_fixtures_issue_valid_tokens_for_all_roles(
    test_settings: BaseServiceSettings,
    make_auth_headers: Callable[..., dict[str, str]],
) -> None:
    tenant_id = uuid4()
    for role in (UserRole.WAITER, UserRole.CHEF, UserRole.CASHIER, UserRole.MANAGER):
        user_id = uuid4()
        headers = make_auth_headers(user_id=user_id, tenant_id=tenant_id, role=role)
        assert headers["Authorization"].startswith("Bearer ")
        token = headers["Authorization"].removeprefix("Bearer ")
        claims = decode_jwt_token(token, expected_type="access", settings=test_settings)
        assert claims.sub == user_id
        assert claims.tenant_id == tenant_id
        assert claims.role == role


@pytest.mark.asyncio
async def test_shared_fake_redis_fixture_supports_kv_queue_and_pubsub(
    fake_redis: InMemoryRedis,
) -> None:
    assert await fake_redis.ping() is True
    assert await fake_redis.get("missing") is None
    assert await fake_redis.ttl("missing") == -2

    await fake_redis.set("tenant:1:menu", '[{"id":"a"}]', ex=300)
    assert await fake_redis.exists("tenant:1:menu") == 1
    assert await fake_redis.ttl("tenant:1:menu") == 300
    assert await fake_redis.get("tenant:1:menu") == '[{"id":"a"}]'
    assert await fake_redis.delete("tenant:1:menu") == 1
    assert await fake_redis.exists("tenant:1:menu") == 0

    assert await fake_redis.incr("rl:login:ip") == 1
    assert await fake_redis.incr("rl:login:ip") == 2
    assert await fake_redis.expire("rl:login:ip", 60) is True
    assert await fake_redis.ttl("rl:login:ip") == 60

    await fake_redis.lpush("queue:stock_deduction", "job-1")
    await fake_redis.lpush("queue:stock_deduction", "job-2")
    assert await fake_redis.brpop(["queue:stock_deduction"], timeout=1) == (
        "queue:stock_deduction",
        "job-1",
    )
    assert await fake_redis.brpop(["queue:stock_deduction"], timeout=1) == (
        "queue:stock_deduction",
        "job-2",
    )
    assert await fake_redis.brpop(["queue:stock_deduction"], timeout=1) is None

    await fake_redis.publish("tenant:1:tables", '{"event":"table_status_changed"}')
    assert fake_redis.published == [("tenant:1:tables", '{"event":"table_status_changed"}')]

    await fake_redis.aclose()
    assert fake_redis.closed is True

    down_redis = InMemoryRedis(healthy=False)
    with pytest.raises(ConnectionError):
        await down_redis.ping()
