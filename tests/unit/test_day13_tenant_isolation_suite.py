"""Offline unit tests for Day 13 cross-tenant RLS, JWT, REST, and WebSocket isolation."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import jwt
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis
from tests.integration.test_concurrent_stock_and_rls import load_service_modules
from tests.integration.test_tenant_isolation import (
    EXPECTED_RLS_TABLES,
    assert_no_foreign_tenant_markers,
    build_alg_none_jwt,
    build_tampered_tenant_jwt,
    spoofed_tenant_headers,
)
from tests.integration.test_ws_tenant_isolation import (
    CANONICAL_EVENT_CHANNELS,
    ROLE_ALLOWED_CHANNELS,
    ROLE_ALLOWED_EVENTS,
    build_canonical_event,
)
from tests.unit.test_day09_ws_isolation_suite import PubSubFakeRedis

from shared.config import BaseServiceSettings
from shared.models import TENANT_SCOPED_TABLES, UserRole
from shared.redis_client import kds_channel, publish_event, revoked_jti_key, tables_channel
from shared.security import create_access_token, create_refresh_token

ROOT_DIR = Path(__file__).resolve().parents[2]
RLS_MIGRATION_PATH = ROOT_DIR / "alembic" / "versions" / "002_rls_policies.py"


def test_rls_migration_covers_all_nine_tenant_scoped_tables() -> None:
    expected = (
        "users",
        "tables",
        "menu_items",
        "orders",
        "order_items",
        "bills",
        "idempotency_keys",
        "stock_ledger",
        "audit_logs",
    )
    assert EXPECTED_RLS_TABLES == TENANT_SCOPED_TABLES == expected
    migration_text = RLS_MIGRATION_PATH.read_text(encoding="utf-8")
    assert "ENABLE ROW LEVEL SECURITY" in migration_text
    assert "FORCE ROW LEVEL SECURITY" in migration_text
    assert "tenant_isolation_policy" in migration_text
    assert "TENANT_SCOPED_TABLES" in migration_text


def test_penetration_helpers_spoofing_tampering_and_leak_detection() -> None:
    tenant_a = uuid4()
    tenant_b = uuid4()
    user_a = uuid4()
    settings = BaseServiceSettings(jwt_secret_key=TEST_JWT_SECRET)

    valid_tok = create_access_token(
        user_id=user_a,
        tenant_id=tenant_a,
        role=UserRole.MANAGER,
        settings=settings,
    )
    hdrs = spoofed_tenant_headers(valid_tok, tenant_b)
    assert hdrs["Authorization"] == f"Bearer {valid_tok}"
    assert hdrs["X-Tenant-Id"] == str(tenant_b)
    assert hdrs["X-Forwarded-Tenant"] == str(tenant_b)
    assert hdrs["X-Restaurant-Tenant"] == str(tenant_b)

    tampered = build_tampered_tenant_jwt(valid_tok, tenant_b)
    assert tampered != valid_tok
    unverified = jwt.decode(tampered, options={"verify_signature": False})
    assert unverified["tenant_id"] == str(tenant_b)

    alg_none = build_alg_none_jwt(user_a, tenant_b, role="manager")
    alg_none_header = jwt.get_unverified_header(alg_none)
    assert alg_none_header["alg"] == "none"

    clean_payload = {
        "tenant_id": str(tenant_a),
        "items": [{"id": str(uuid4()), "name": "Adana Kebap"}],
    }
    assert_no_foreign_tenant_markers(
        clean_payload,
        foreign_markers=[str(tenant_b), "aegean-kitchen", "waiter@aegean.local"],
        context="clean-check",
    )

    with pytest.raises(AssertionError, match="Cross-tenant data leak detected"):
        assert_no_foreign_tenant_markers(
            {"nested": [{"tenant_id": str(tenant_b)}]},
            foreign_markers=[str(tenant_b)],
            context="nested-json-leak",
        )

    with pytest.raises(AssertionError, match="Cross-tenant data leak detected"):
        assert_no_foreign_tenant_markers(
            f"id,tenant_id,action\n1,{tenant_b},BILL_CLOSED\n",
            foreign_markers=[str(tenant_b)],
            context="csv-leak",
        )


def test_all_http_services_reject_tampered_alg_none_and_revoked_jwts() -> None:
    redis = InMemoryRedis(healthy=True)
    revoked_jti = "day13-revoked-jti"
    redis.store[revoked_jti_key(revoked_jti)] = "1"

    auth_cfg, create_auth_app = load_service_modules("auth-service", "AuthServiceSettings")
    menu_cfg, create_menu_app = load_service_modules(
        "menu-stock-service", "MenuStockServiceSettings"
    )
    order_cfg, create_order_app = load_service_modules("order-service", "OrderServiceSettings")
    billing_cfg, create_billing_app = load_service_modules(
        "billing-reports-service", "BillingReportsServiceSettings"
    )

    apps_and_paths = (
        (
            create_auth_app(
                auth_cfg(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET),
                redis_client=redis,
            ),
            "/api/v1/auth/me",
        ),
        (
            create_menu_app(
                menu_cfg(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET),
                redis_client=redis,
            ),
            "/api/v1/menu",
        ),
        (
            create_order_app(
                order_cfg(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET),
                redis_client=redis,
            ),
            "/api/v1/orders/kds",
        ),
        (
            create_billing_app(
                billing_cfg(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET),
                redis_client=redis,
            ),
            "/api/v1/bills/active",
        ),
    )

    tenant_a = uuid4()
    tenant_b = uuid4()
    user_a = uuid4()
    settings = BaseServiceSettings(jwt_secret_key=TEST_JWT_SECRET)

    valid_tok = create_access_token(
        user_id=user_a,
        tenant_id=tenant_a,
        role=UserRole.MANAGER,
        settings=settings,
    )
    tampered_tok = build_tampered_tenant_jwt(valid_tok, tenant_b)
    alg_none_tok = build_alg_none_jwt(user_a, tenant_b, role="manager")
    expired_tok = create_access_token(
        user_id=user_a,
        tenant_id=tenant_a,
        role=UserRole.MANAGER,
        settings=settings,
        expires_delta=timedelta(minutes=-5),
    )
    refresh_tok = create_refresh_token(
        user_id=user_a,
        tenant_id=tenant_a,
        role=UserRole.MANAGER,
        settings=settings,
    )
    revoked_tok = jwt.encode(
        {
            "sub": str(user_a),
            "tenant_id": str(tenant_a),
            "role": "manager",
            "type": "access",
            "jti": revoked_jti,
            "iat": int(datetime.now(UTC).timestamp()),
            "exp": int((datetime.now(UTC) + timedelta(minutes=15)).timestamp()),
        },
        TEST_JWT_SECRET,
        algorithm="HS256",
    )

    for app, path in apps_and_paths:
        with TestClient(app) as client:
            for bad_tok in (tampered_tok, alg_none_tok, expired_tok, refresh_tok, revoked_tok):
                res = client.get(path, headers={"Authorization": f"Bearer {bad_tok}"})
                assert res.status_code == 401, (
                    f"{path} returned {res.status_code} instead of 401"
                )


class _MockWebSocket:
    """Minimal async WebSocket test double for single-loop TenantRoomHub tests."""

    def __init__(self) -> None:
        self.sent: list[dict[str, object]] = []
        self.closed: list[tuple[int, str]] = []

    async def send_json(self, payload: dict[str, object]) -> None:
        self.sent.append(payload)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed.append((code, reason))


def test_realtime_gateway_ws_penetration_handshake_and_tampered_tokens() -> None:
    ws_cfg_cls, create_ws_app = load_service_modules("realtime-gateway", "RealtimeGatewaySettings")
    ws_settings = ws_cfg_cls(jwt_secret_key=TEST_JWT_SECRET, ws_idle_timeout_seconds=5)
    token_settings = BaseServiceSettings(jwt_secret_key=TEST_JWT_SECRET)
    redis = PubSubFakeRedis(healthy=True)
    app = create_ws_app(ws_settings, redis_client=redis)

    tenant_a = uuid4()
    tenant_b = uuid4()
    user_a = uuid4()

    valid_a_mgr = create_access_token(
        user_id=user_a,
        tenant_id=tenant_a,
        role=UserRole.MANAGER,
        settings=token_settings,
    )
    tampered_ws_tok = build_tampered_tenant_jwt(valid_a_mgr, tenant_b)
    alg_none_ws_tok = build_alg_none_jwt(user_a, tenant_b, role="manager")

    with TestClient(app) as client:
        for bad_tok in (tampered_ws_tok, alg_none_ws_tok):
            with pytest.raises(WebSocketDisconnect) as exc_info:
                with client.websocket_connect(f"/ws?token={bad_tok}&channels=kds,tables") as ws:
                    ws.receive_json()
            assert exc_info.value.code == 4401

        # Spoofed ?tenant_id= on handshake must be ignored for every role.
        for role in ROLE_ALLOWED_CHANNELS:
            channels = ",".join(sorted(ROLE_ALLOWED_CHANNELS[role]))
            tok_a = create_access_token(
                user_id=uuid4(),
                tenant_id=tenant_a,
                role=role,
                settings=token_settings,
            )
            with client.websocket_connect(
                f"/ws?token={tok_a}&channels={channels}&tenant_id={tenant_b}"
            ) as ws:
                hello = ws.receive_json()
                assert hello["type"] == "connected"
                assert hello["tenant_id"] == str(tenant_a)


@pytest.mark.asyncio
async def test_realtime_gateway_hub_forged_pubsub_and_burst_isolation() -> None:
    load_service_modules("realtime-gateway", "RealtimeGatewaySettings")
    from app.hub import ClientConnection, TenantRoomHub

    redis = PubSubFakeRedis(healthy=True)
    hub = TenantRoomHub(redis, poll_timeout=0.01)
    await hub.start()

    tenant_a = uuid4()
    tenant_b = uuid4()
    sockets: dict[tuple[str, str], _MockWebSocket] = {}

    try:
        for tenant_id in (tenant_a, tenant_b):
            for role, allowed_channels in ROLE_ALLOWED_CHANNELS.items():
                ws = _MockWebSocket()
                conn = ClientConnection(
                    websocket=ws,  # type: ignore[arg-type]
                    tenant_id=str(tenant_id),
                    user_id=str(uuid4()),
                    role=role,
                    channels=frozenset(allowed_channels),
                )
                await hub.register(conn)
                sockets[(str(tenant_id), role)] = ws

        # 1. Forged Tenant B payload on Tenant A's channels must be dropped completely.
        forged_kds = build_canonical_event("new_order", tenant_b)
        forged_tbl = build_canonical_event("table_status_changed", tenant_b)
        assert await hub.broadcast_event(str(tenant_a), "kds", forged_kds) == 0
        assert await hub.broadcast_event(str(tenant_a), "tables", forged_tbl) == 0
        await publish_event(redis, kds_channel(tenant_a), forged_kds)
        await publish_event(redis, tables_channel(tenant_a), forged_tbl)
        await asyncio.sleep(0.08)

        assert all(ws.sent == [] for ws in sockets.values())

        # 2. Legitimate Tenant A and Tenant B events must stay strictly inside their tenant.
        valid_a_kds = build_canonical_event("order_ready", tenant_a)
        valid_b_tbl = build_canonical_event("table_status_changed", tenant_b)
        await publish_event(redis, kds_channel(tenant_a), valid_a_kds)
        await publish_event(redis, tables_channel(tenant_b), valid_b_tbl)
        await asyncio.sleep(0.08)

        for (tid_str, role), ws in sockets.items():
            if tid_str == str(tenant_a):
                assert [ev["event"] for ev in ws.sent] == ["order_ready"]
                assert all(ev["tenant_id"] == str(tenant_a) for ev in ws.sent)
            else:
                expected_events = (
                    ["table_status_changed"]
                    if "table_status_changed" in ROLE_ALLOWED_EVENTS[role]
                    else []
                )
                assert [ev["event"] for ev in ws.sent] == expected_events
                assert all(ev["tenant_id"] == str(tenant_b) for ev in ws.sent)
    finally:
        await hub.stop()
        await redis.aclose()

    assert set(CANONICAL_EVENT_CHANNELS.keys()) == ROLE_ALLOWED_EVENTS["manager"]
