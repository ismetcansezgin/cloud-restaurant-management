"""Offline unit tests for Day 11 QR token expiry, signature security, and rate limiting."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import jwt
import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis
from tests.integration.test_concurrent_stock_and_rls import load_service_modules

from shared.config import BaseServiceSettings
from shared.models import RestaurantTable, TableStatus, Tenant, UserRole
from shared.qr_protection import (
    QR_INVALID_TOKEN_DETAIL,
    QR_RATE_LIMIT_DETAIL,
    QRRateLimitMiddleware,
    consume_rate_limit,
    extract_client_ip,
    match_qr_endpoint,
    qr_invalid_token_rate_limit_key,
    qr_order_rate_limit_key,
    qr_read_rate_limit_key,
    verify_qr_table_access,
)
from shared.security import (
    InvalidTokenError,
    TokenExpiredError,
    create_access_token,
    create_qr_token,
    create_refresh_token,
    decode_qr_token,
)


class _FakeScalarResult:
    def __init__(self, row: Any) -> None:
        self._row = row

    def scalar_one_or_none(self) -> Any:
        return self._row


class _InMemoryQRVerifySession:
    """AsyncSession double enforcing `SET LOCAL app.tenant_id` for `verify_qr_table_access`."""

    def __init__(
        self,
        tenants: list[Tenant],
        tables: list[RestaurantTable],
    ) -> None:
        self._tenants = tenants
        self._tables = tables
        self.bound_tenant_id: str | None = None

    def _extract_criteria(self, statement: Any) -> dict[str, Any]:
        values: dict[str, Any] = {}
        for criterion in getattr(statement, "_where_criteria", ()):
            left = getattr(criterion, "left", None)
            right = getattr(criterion, "right", None)
            col_name = getattr(left, "name", None)
            if col_name is not None and hasattr(right, "value"):
                values[col_name] = right.value
        return values

    async def execute(
        self,
        statement: Any,
        params: dict[str, Any] | None = None,
    ) -> _FakeScalarResult:
        sql = str(statement)
        if "set_config('app.tenant_id'" in sql and params is not None:
            self.bound_tenant_id = str(params["tenant_id"])
            return _FakeScalarResult(None)

        column_descriptions = getattr(statement, "column_descriptions", None)
        entity = column_descriptions[0].get("entity") if column_descriptions else None
        criteria = self._extract_criteria(statement)

        if entity is Tenant:
            target_id = criteria.get("id")
            matched = next(
                (t for t in self._tenants if t.id == target_id and t.is_active),
                None,
            )
            return _FakeScalarResult(matched)

        if entity is RestaurantTable:
            if self.bound_tenant_id is None:
                return _FakeScalarResult(None)
            target_id = criteria.get("id")
            target_tenant = criteria.get("tenant_id")
            matched = next(
                (
                    tbl
                    for tbl in self._tables
                    if str(tbl.tenant_id) == self.bound_tenant_id
                    and (target_id is None or tbl.id == target_id)
                    and (target_tenant is None or tbl.tenant_id == target_tenant)
                ),
                None,
            )
            return _FakeScalarResult(matched)

        raise AssertionError(f"Unexpected SQL statement in QR session double: {sql}")


class _FailingRedis:
    async def incr(self, key: str) -> int:
        del key
        raise ConnectionError("Redis unavailable")


class _StubRedisNoIncr:
    async def ping(self) -> bool:
        return True


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(segment: str) -> bytes:
    padding = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(f"{segment}{padding}")


def _make_settings(**overrides: Any) -> BaseServiceSettings:
    defaults: dict[str, Any] = {
        "jwt_secret_key": TEST_JWT_SECRET,
        "qr_token_secret_key": TEST_QR_SECRET,
        "qr_token_expire_days": 365,
        "qr_max_token_length": 2048,
        "qr_order_rate_limit_max_requests": 3,
        "qr_order_rate_limit_window_seconds": 60,
        "qr_read_rate_limit_max_requests": 5,
        "qr_read_rate_limit_window_seconds": 60,
        "qr_invalid_token_rate_limit_max_requests": 4,
        "qr_invalid_token_rate_limit_window_seconds": 60,
    }
    defaults.update(overrides)
    return BaseServiceSettings(**defaults)


def _build_qr_test_app(
    settings: BaseServiceSettings,
    redis_client: Any,
) -> FastAPI:
    app = FastAPI()
    app.state.settings = settings
    app.state.redis = redis_client
    app.add_middleware(QRRateLimitMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["https://localhost"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/api/v1/qr/{token}/menu")
    async def qr_menu(token: str, request: Request) -> dict[str, Any]:
        payload = getattr(request.state, "qr_token_payload", None)
        if payload is None:
            raise HTTPException(status_code=401, detail=QR_INVALID_TOKEN_DETAIL)
        return {"token": token, "table_id": str(payload.table_id)}

    @app.get("/api/v1/qr/{token}/orders/{order_id}")
    async def qr_order_status(token: str, order_id: UUID, request: Request) -> dict[str, str]:
        del token
        payload = getattr(request.state, "qr_token_payload", None)
        if payload is None:
            raise HTTPException(status_code=401, detail=QR_INVALID_TOKEN_DETAIL)
        return {"order_id": str(order_id), "table_id": str(payload.table_id)}

    @app.post("/api/v1/qr/{token}/orders", status_code=201)
    async def qr_create_order(token: str, request: Request) -> dict[str, str]:
        del token
        payload = getattr(request.state, "qr_token_payload", None)
        if payload is None:
            raise HTTPException(status_code=401, detail=QR_INVALID_TOKEN_DETAIL)
        return {"status": "created", "table_id": str(payload.table_id)}

    @app.get("/api/v1/orders/healthz")
    async def non_qr_health() -> dict[str, str]:
        return {"status": "ok"}

    return app


def test_qr_token_valid_default_lifetime_and_expiry_checks() -> None:
    settings = _make_settings()
    tenant_id = uuid4()
    table_id = uuid4()

    token = create_qr_token(
        tenant_id=tenant_id,
        table_id=table_id,
        table_number=7,
        qr_version=3,
        settings=settings,
    )
    decoded = decode_qr_token(token, settings=settings)
    assert decoded.typ == "table_qr"
    assert decoded.tenant_id == tenant_id
    assert decoded.table_id == table_id
    assert decoded.table_number == 7
    assert decoded.qr_version == 3
    assert decoded.exp - decoded.iat == 365 * 86400

    for delta in (timedelta(seconds=-1), timedelta(days=-1)):
        expired_token = create_qr_token(
            tenant_id=tenant_id,
            table_id=table_id,
            table_number=7,
            qr_version=3,
            settings=settings,
            expires_delta=delta,
        )
        with pytest.raises(TokenExpiredError):
            decode_qr_token(expired_token, settings=settings)


def test_qr_token_signature_tampering_alg_confusion_and_jwt_substitution() -> None:
    settings = _make_settings()
    tenant_id = uuid4()
    table_id = uuid4()
    user_id = uuid4()

    valid_token = create_qr_token(
        tenant_id=tenant_id,
        table_id=table_id,
        table_number=5,
        qr_version=1,
        settings=settings,
    )
    header_b64, payload_b64, sig_b64 = valid_token.split(".")

    # 1. Wrong secret (including signing with staff JWT secret instead of QR secret)
    wrong_secret_token = jwt.encode(
        {
            "typ": "table_qr",
            "tenant_id": str(tenant_id),
            "table_id": str(table_id),
            "table_number": 5,
            "qr_version": 1,
            "iat": int(datetime.now(UTC).timestamp()),
            "exp": int((datetime.now(UTC) + timedelta(days=1)).timestamp()),
        },
        TEST_JWT_SECRET,
        algorithm="HS256",
    )
    with pytest.raises(InvalidTokenError):
        decode_qr_token(wrong_secret_token, settings=settings)

    # 2. Tampered signature or tampered payload body
    flipped_char = "A" if sig_b64[-1] != "A" else "B"
    tampered_sig_token = f"{header_b64}.{payload_b64}.{sig_b64[:-1]}{flipped_char}"
    with pytest.raises(InvalidTokenError):
        decode_qr_token(tampered_sig_token, settings=settings)

    raw_claims = json.loads(_b64url_decode(payload_b64))
    raw_claims["table_number"] = 99
    tampered_payload_b64 = _b64url_encode(json.dumps(raw_claims).encode("utf-8"))
    with pytest.raises(InvalidTokenError):
        decode_qr_token(f"{header_b64}.{tampered_payload_b64}.{sig_b64}", settings=settings)

    # 3. Algorithm confusion / downgrade (`none`, `HS384`, `HS512`)
    none_header = _b64url_encode(b'{"alg":"none","typ":"JWT"}')
    with pytest.raises(InvalidTokenError):
        decode_qr_token(f"{none_header}.{payload_b64}.", settings=settings)

    for disallowed_alg in ("HS384", "HS512"):
        other_alg_token = jwt.encode(raw_claims, TEST_QR_SECRET, algorithm=disallowed_alg)
        with pytest.raises(InvalidTokenError):
            decode_qr_token(other_alg_token, settings=settings)

    # 4. Staff access/refresh JWT substitution (both distinct and identical secret scenarios)
    shared_secret_settings = _make_settings(
        jwt_secret_key=TEST_QR_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    for cfg in (settings, shared_secret_settings):
        access_jwt = create_access_token(
            user_id=user_id,
            tenant_id=tenant_id,
            role=UserRole.WAITER,
            settings=cfg,
        )
        refresh_jwt = create_refresh_token(
            user_id=user_id,
            tenant_id=tenant_id,
            role=UserRole.MANAGER,
            settings=cfg,
        )
        with pytest.raises(InvalidTokenError):
            decode_qr_token(access_jwt, settings=cfg)
        with pytest.raises(InvalidTokenError):
            decode_qr_token(refresh_jwt, settings=cfg)


def test_qr_token_rejects_malformed_claims_bounds_and_oversized_inputs() -> None:
    settings = _make_settings(qr_max_token_length=512)
    now = int(datetime.now(UTC).timestamp())
    base_claims: dict[str, Any] = {
        "typ": "table_qr",
        "tenant_id": str(uuid4()),
        "table_id": str(uuid4()),
        "table_number": 5,
        "qr_version": 1,
        "iat": now,
        "exp": now + 3600,
    }

    # Missing required claims
    for missing_key in ("typ", "tenant_id", "table_id", "table_number", "qr_version", "iat", "exp"):
        claims = {k: v for k, v in base_claims.items() if k != missing_key}
        bad_token = jwt.encode(claims, TEST_QR_SECRET, algorithm="HS256")
        with pytest.raises(InvalidTokenError):
            decode_qr_token(bad_token, settings=settings)

    # Invalid claim values and invariants
    invalid_mutations: list[dict[str, Any]] = [
        {"typ": "staff_access"},
        {"tenant_id": "not-a-uuid"},
        {"table_id": "not-a-uuid"},
        {"table_number": 0},
        {"table_number": -3},
        {"qr_version": 0},
        {"qr_version": -1},
        {"iat": now + 600, "exp": now + 600},
        {"iat": now + 600, "exp": now + 300},
    ]
    for mutation in invalid_mutations:
        claims = {**base_claims, **mutation}
        bad_token = jwt.encode(claims, TEST_QR_SECRET, algorithm="HS256")
        with pytest.raises(InvalidTokenError):
            decode_qr_token(bad_token, settings=settings)

    # Empty, whitespace, garbage, and oversized inputs
    for raw_bad in ("", "   ", "not-a-jwt", "a.b", "x" * 513):
        with pytest.raises(InvalidTokenError):
            decode_qr_token(raw_bad, settings=settings)


@pytest.mark.asyncio
async def test_verify_qr_table_access_enforces_rls_rotation_and_tenant_state() -> None:
    settings = _make_settings()
    now = datetime.now(UTC)
    tenant_a = Tenant(
        id=uuid4(), slug="bistro", name="Bistro Istanbul", currency="TRY", is_active=True
    )
    tenant_inactive = Tenant(
        id=uuid4(), slug="closed", name="Closed Bistro", currency="TRY", is_active=False
    )
    table_a = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant_a.id,
        table_number=5,
        name="Table 5",
        capacity=4,
        status=TableStatus.EMPTY.value,
        qr_version=2,
        created_at=now,
        updated_at=now,
    )
    table_inactive = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant_inactive.id,
        table_number=1,
        name="Table 1",
        capacity=2,
        status=TableStatus.EMPTY.value,
        qr_version=1,
        created_at=now,
        updated_at=now,
    )
    session = _InMemoryQRVerifySession([tenant_a, tenant_inactive], [table_a, table_inactive])

    valid_token = create_qr_token(
        tenant_id=tenant_a.id,
        table_id=table_a.id,
        table_number=5,
        qr_version=2,
        settings=settings,
    )
    verified = await verify_qr_table_access(session, valid_token, settings=settings)  # type: ignore[arg-type]
    assert session.bound_tenant_id == str(tenant_a.id)
    assert verified.tenant_name == "Bistro Istanbul"
    assert verified.currency == "TRY"
    assert verified.table_name == "Table 5"
    assert verified.payload.qr_version == 2

    bad_tokens = [
        # Stale / rotated qr_version
        create_qr_token(
            tenant_id=tenant_a.id,
            table_id=table_a.id,
            table_number=5,
            qr_version=1,
            settings=settings,
        ),
        # Mismatched table_number claim
        create_qr_token(
            tenant_id=tenant_a.id,
            table_id=table_a.id,
            table_number=9,
            qr_version=2,
            settings=settings,
        ),
        # Non-existent table in tenant
        create_qr_token(
            tenant_id=tenant_a.id,
            table_id=uuid4(),
            table_number=5,
            qr_version=2,
            settings=settings,
        ),
        # Cross-tenant table ID mismatch
        create_qr_token(
            tenant_id=tenant_a.id,
            table_id=table_inactive.id,
            table_number=1,
            qr_version=1,
            settings=settings,
        ),
        # Inactive tenant
        create_qr_token(
            tenant_id=tenant_inactive.id,
            table_id=table_inactive.id,
            table_number=1,
            qr_version=1,
            settings=settings,
        ),
        # Expired token
        create_qr_token(
            tenant_id=tenant_a.id,
            table_id=table_a.id,
            table_number=5,
            qr_version=2,
            settings=settings,
            expires_delta=timedelta(seconds=-10),
        ),
        # Tampered token
        f"{valid_token}tamper",
    ]
    for bad in bad_tokens:
        with pytest.raises(HTTPException) as exc_info:
            await verify_qr_table_access(session, bad, settings=settings)  # type: ignore[arg-type]
        assert exc_info.value.status_code == 401
        assert exc_info.value.detail == QR_INVALID_TOKEN_DETAIL


def test_qr_route_matcher_and_client_ip_extraction() -> None:
    assert match_qr_endpoint("GET", "/api/v1/qr/tok123/menu") == match_qr_endpoint(
        "get", "/api/v1/qr/tok123/menu/"
    )
    read_match = match_qr_endpoint("GET", "/api/v1/qr/tok%20123/menu")
    assert read_match is not None
    assert read_match.token == "tok 123"
    assert read_match.action == "read"

    order_match = match_qr_endpoint("POST", "/api/v1/qr/tok123/orders")
    assert order_match is not None
    assert order_match.action == "order"

    assert match_qr_endpoint("OPTIONS", "/api/v1/qr/tok123/orders") is None
    assert match_qr_endpoint("POST", "/api/v1/orders") is None

    def _fake_request(
        headers: list[tuple[bytes, bytes]],
        client_host: str = "127.0.0.1",
    ) -> Request:
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/qr/abc/menu",
            "headers": headers,
            "client": (client_host, 12345),
        }
        return Request(scope)

    # X-Real-IP takes precedence over X-Forwarded-For
    req_real = _fake_request(
        [
            (b"x-forwarded-for", b"10.0.0.1, 198.51.100.7"),
            (b"x-real-ip", b"203.0.113.5"),
        ]
    )
    assert extract_client_ip(req_real) == "203.0.113.5"

    # Spoofed leading XFF entries are ignored; rightmost Nginx-appended entry wins
    req_xff = _fake_request([(b"x-forwarded-for", b"10.0.0.99, 198.51.100.44")])
    assert extract_client_ip(req_xff) == "198.51.100.44"

    # Malformed headers fall back to socket peer host
    req_bad = _fake_request([(b"x-real-ip", b"bad ip\nheader")], client_host="192.0.2.15")
    assert extract_client_ip(req_bad) == "192.0.2.15"


def test_qr_rate_limit_middleware_per_ip_table_action_and_abuse_protection(
    fake_redis: InMemoryRedis,
) -> None:
    settings = _make_settings(
        qr_max_token_length=512,
        qr_order_rate_limit_max_requests=2,
        qr_order_rate_limit_window_seconds=45,
        qr_read_rate_limit_max_requests=3,
        qr_read_rate_limit_window_seconds=30,
        qr_invalid_token_rate_limit_max_requests=3,
        qr_invalid_token_rate_limit_window_seconds=60,
    )
    app = _build_qr_test_app(settings, fake_redis)
    tenant_id = uuid4()
    table_1 = uuid4()
    table_2 = uuid4()

    token_t1 = create_qr_token(
        tenant_id=tenant_id, table_id=table_1, table_number=1, settings=settings
    )
    token_t2 = create_qr_token(
        tenant_id=tenant_id, table_id=table_2, table_number=2, settings=settings
    )

    with TestClient(app) as client:
        # 1. Per (IP, table_id) order limit = 2; 3rd returns 429 with Retry-After + CORS headers
        for expected_remaining in ("1", "0"):
            ok_res = client.post(
                f"/api/v1/qr/{token_t1}/orders",
                headers={"X-Real-IP": "203.0.113.10", "Origin": "https://localhost"},
            )
            assert ok_res.status_code == 201
            assert ok_res.headers["X-RateLimit-Limit"] == "2"
            assert ok_res.headers["X-RateLimit-Remaining"] == expected_remaining

        limited_res = client.post(
            f"/api/v1/qr/{token_t1}/orders",
            headers={"X-Real-IP": "203.0.113.10", "Origin": "https://localhost"},
        )
        assert limited_res.status_code == 429
        assert limited_res.json() == {"detail": QR_RATE_LIMIT_DETAIL}
        assert int(limited_res.headers["Retry-After"]) == 45
        assert limited_res.headers["X-RateLimit-Remaining"] == "0"
        assert limited_res.headers["access-control-allow-origin"] == "https://localhost"

        # Rotating leading X-Forwarded-For cannot bypass rightmost-IP enforcement
        spoof_1 = client.post(
            f"/api/v1/qr/{token_t2}/orders",
            headers={"X-Forwarded-For": "10.0.0.1, 198.51.100.77"},
        )
        spoof_2 = client.post(
            f"/api/v1/qr/{token_t2}/orders",
            headers={"X-Forwarded-For": "10.0.0.2, 198.51.100.77"},
        )
        spoof_3 = client.post(
            f"/api/v1/qr/{token_t2}/orders",
            headers={"X-Forwarded-For": "10.0.0.3, 198.51.100.77"},
        )
        assert spoof_1.status_code == 201
        assert spoof_2.status_code == 201
        assert spoof_3.status_code == 429

        # Different IP on table_1 succeeds independently
        other_ip_res = client.post(
            f"/api/v1/qr/{token_t1}/orders",
            headers={"X-Real-IP": "203.0.113.11"},
        )
        assert other_ip_res.status_code == 201

        # Same rate-limited IP on table_1 can still read menu up to read limit = 3
        for _ in range(3):
            read_ok = client.get(
                f"/api/v1/qr/{token_t1}/menu",
                headers={"X-Real-IP": "203.0.113.10"},
            )
            assert read_ok.status_code == 200
        read_limited = client.get(
            f"/api/v1/qr/{token_t1}/orders/{uuid4()}",
            headers={"X-Real-IP": "203.0.113.10"},
        )
        assert read_limited.status_code == 429

        # 2. Invalid/oversized token probe flooding triggers per-IP 429
        oversized_token = "x" * 513
        probe_1 = client.get(
            f"/api/v1/qr/{oversized_token}/menu",
            headers={"X-Real-IP": "198.51.100.200"},
        )
        assert probe_1.status_code == 401
        assert probe_1.json() == {"detail": QR_INVALID_TOKEN_DETAIL}

        probe_2 = client.get(
            "/api/v1/qr/tampered.jwt.token/menu",
            headers={"X-Real-IP": "198.51.100.200"},
        )
        probe_3 = client.post(
            "/api/v1/qr/tampered.jwt.token/orders",
            headers={"X-Real-IP": "198.51.100.200"},
        )
        assert probe_2.status_code == 401
        assert probe_3.status_code == 401

        probe_4 = client.get(
            "/api/v1/qr/tampered.jwt.token/menu",
            headers={"X-Real-IP": "198.51.100.200"},
        )
        assert probe_4.status_code == 429
        assert probe_4.json() == {"detail": QR_RATE_LIMIT_DETAIL}

        # Different IP is unaffected by attacker's invalid-token block
        clean_ip_probe = client.get(
            f"/api/v1/qr/{token_t1}/menu",
            headers={"X-Real-IP": "203.0.113.99"},
        )
        assert clean_ip_probe.status_code == 200

        # Non-QR endpoints and OPTIONS preflight are never throttled
        for _ in range(5):
            assert client.get("/api/v1/orders/healthz").status_code == 200
            assert (
                client.options(
                    f"/api/v1/qr/{token_t1}/orders",
                    headers={
                        "Origin": "https://localhost",
                        "Access-Control-Request-Method": "POST",
                    },
                ).status_code
                == 200
            )


@pytest.mark.asyncio
async def test_consume_rate_limit_window_reset_missing_ttl_and_fail_open(
    fake_redis: InMemoryRedis,
) -> None:
    key = qr_order_rate_limit_key("203.0.113.5", uuid4())
    assert qr_read_rate_limit_key("203.0.113.5", "t1") == "qr_rl:read:203.0.113.5:t1"
    assert qr_invalid_token_rate_limit_key("203.0.113.5") == "qr_rl:invalid:203.0.113.5"

    # Self-heals missing TTL (ttl == -1) if key existed without expiration
    fake_redis.store[key] = "1"
    decision = await consume_rate_limit(fake_redis, key=key, max_requests=2, window_seconds=30)
    assert decision.allowed is True
    assert decision.remaining == 0
    assert fake_redis.ttls[key] == 30

    exceeded = await consume_rate_limit(fake_redis, key=key, max_requests=2, window_seconds=30)
    assert exceeded.allowed is False

    # Window reset once key expires/deleted
    await fake_redis.delete(key)
    reset_decision = await consume_rate_limit(
        fake_redis, key=key, max_requests=2, window_seconds=30
    )
    assert reset_decision.allowed is True
    assert reset_decision.remaining == 1

    # Fail open on None, missing incr, or Redis connection failure
    for broken_redis in (None, _StubRedisNoIncr(), _FailingRedis()):
        open_decision = await consume_rate_limit(
            broken_redis, key=key, max_requests=1, window_seconds=30
        )
        assert open_decision.allowed is True
        assert open_decision.remaining == 1


def test_order_service_mounts_qr_rate_limit_and_preserves_idempotency_behavior(
    fake_redis: InMemoryRedis,
) -> None:
    order_settings_cls, create_order_app = load_service_modules(
        "order-service",
        "OrderServiceSettings",
    )
    settings = order_settings_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
        qr_order_rate_limit_max_requests=2,
        qr_order_rate_limit_window_seconds=60,
        qr_invalid_token_rate_limit_max_requests=3,
        qr_invalid_token_rate_limit_window_seconds=60,
    )
    order_app = create_order_app(settings, redis_client=fake_redis)

    middleware_classes = [mw.cls for mw in order_app.user_middleware]
    assert QRRateLimitMiddleware in middleware_classes

    valid_qr = create_qr_token(
        tenant_id=uuid4(),
        table_id=uuid4(),
        table_number=4,
        settings=settings,
    )

    with TestClient(order_app) as client:
        # Day 06 behavior preserved: invalid/sample token without Idempotency-Key returns 400
        missing_idem = client.post(
            "/api/v1/qr/sample-token/orders",
            headers={"X-Real-IP": "198.51.100.55"},
            json={},
        )
        assert missing_idem.status_code == 400

        # Valid QR token missing Idempotency-Key consumes order bucket up to 429 with CORS headers
        for _ in range(2):
            res = client.post(
                f"/api/v1/qr/{valid_qr}/orders",
                headers={"X-Real-IP": "203.0.113.55", "Origin": "https://localhost"},
                json={},
            )
            assert res.status_code == 400
            assert "X-RateLimit-Limit" in res.headers

        throttled = client.post(
            f"/api/v1/qr/{valid_qr}/orders",
            headers={"X-Real-IP": "203.0.113.55", "Origin": "https://localhost"},
            json={},
        )
        assert throttled.status_code == 429
        assert throttled.json() == {"detail": QR_RATE_LIMIT_DETAIL}
        assert throttled.headers["access-control-allow-origin"] == "https://localhost"
