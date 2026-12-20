"""Day 18 offline unit tests verifying invalid/tampered QR errors never leak stack traces.

Covers `@Nizco07` Day 18 deliverable (`docs/IMPLEMENTATION_PLAN.md`):
- Exhaustive invalid, tampered, expired, forged, algorithm-confused, oversized, and
  injection-probe QR token vectors return sanitized `401 {"detail": QR_INVALID_TOKEN_DETAIL}`
  across `/menu`, `/orders`, `/orders/{order_id}`, and malformed `/orders/not-a-uuid`
  without executing SQL or leaking stack traces / Pydantic schemas / attacker inputs.
- DB-level invalid QR states (rotated `qr_version`, mismatched `table_number`, nonexistent
  table, cross-tenant forged token, inactive tenant) return the identical friendly `401`.
- Unhandled internal `500` errors on `/api/v1/qr/*` are sanitized to `QR_SERVER_ERROR_DETAIL`
  even when `app.debug = True` so raw tracebacks or DB credentials never reach customers.
- Nginx gateway config disables version leakage and returns JSON on gateway errors.
- Frontend `/qr/:token` shell and invalid-token view contract checks (compatible both before
  and after PR #64 merges into `dev`).
"""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import jwt
import pytest
from httpx import ASGITransport, AsyncClient
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis
from tests.integration.test_concurrent_stock_and_rls import load_service_modules
from tests.unit.test_order_day11_qr import _InMemoryQrSession

from shared.models import MenuItem, RestaurantTable, TableStatus, Tenant, UserRole
from shared.qr_protection import QR_INVALID_TOKEN_DETAIL, QR_SERVER_ERROR_DETAIL
from shared.security import create_access_token, create_qr_token, create_refresh_token

ROOT_DIR = Path(__file__).resolve().parents[2]

FORBIDDEN_LEAK_PATTERNS: tuple[str, ...] = (
    "traceback",
    "most recent call last",
    'file "',
    '.py"',
    "tokenerror",
    "invalidtokenerror",
    "expiredsignatureerror",
    "pyjwt",
    "validationerror",
    "errors.pydantic.dev",
    "pydantic",
    "sqlalchemy",
    "asyncpg",
    "psycopg",
    "select ",
    " from ",
    "uvicorn",
    "starlette",
    "fastapi",
    "internal server error",
)


def assert_no_stack_trace_or_internal_leak(
    body_text: str,
    headers: Mapping[str, str],
    *,
    forbidden_extras: Sequence[str] = (),
) -> None:
    """Assert neither HTTP/DOM text nor headers leak stack traces, internals, or secrets."""
    lowered_body = body_text.lower()
    lowered_headers = "\n".join(f"{k}: {v}" for k, v in headers.items()).lower()
    combined = f"{lowered_body}\n{lowered_headers}"

    for needle in FORBIDDEN_LEAK_PATTERNS:
        assert needle not in combined, (
            f"Leaked internal fragment {needle!r} in response/page: {body_text[:300]!r}"
        )

    for secret in (TEST_JWT_SECRET, TEST_QR_SECRET):
        assert secret not in body_text, "Leaked signing secret in response body"
        assert secret not in lowered_headers, "Leaked signing secret in response headers"

    for extra in forbidden_extras:
        if not extra:
            continue
        assert extra.lower() not in lowered_body, (
            f"Reflected sensitive/attacker token fragment {extra!r} in body: {body_text[:300]!r}"
        )


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_json(obj: dict[str, Any]) -> str:
    return _b64url_encode(json.dumps(obj, separators=(",", ":")).encode("utf-8"))


class _ZeroQueryQrSession:
    """AsyncSession double that fails the test if any SQL executes."""

    def __init__(self) -> None:
        self.executed_sql: list[str] = []

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        del params
        sql = str(statement)
        self.executed_sql.append(sql)
        raise AssertionError(f"Invalid QR token must fail before SQL query: {sql}")


def _zero_query_factory(session: _ZeroQueryQrSession) -> Any:
    class _Factory:
        def __call__(self) -> Any:
            @asynccontextmanager
            async def _ctx():
                @asynccontextmanager
                async def _begin():
                    yield

                session.begin = _begin  # type: ignore[attr-defined]
                yield session

            return _ctx()

    return _Factory()


class _CrashingQrSession:
    """AsyncSession double raising a secret-bearing DB RuntimeError to test 500 sanitization."""

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        del statement, params
        raise RuntimeError(
            "FATAL: password authentication failed for user restaurant_app; "
            "secret=TOP_SECRET_LEAK_123"
        )


def _crashing_factory() -> Any:
    class _Factory:
        def __call__(self) -> Any:
            @asynccontextmanager
            async def _ctx():
                session = _CrashingQrSession()

                @asynccontextmanager
                async def _begin():
                    yield

                session.begin = _begin  # type: ignore[attr-defined]
                yield session

            return _ctx()

    return _Factory()


def _build_order_app(
    *,
    redis: InMemoryRedis,
    session_factory: Any,
    invalid_limit: int = 500,
) -> tuple[Any, Any]:
    order_cfg_cls, create_order_app = load_service_modules(
        "order-service", "OrderServiceSettings"
    )
    cfg = order_cfg_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
        qr_max_token_length=2048,
        qr_invalid_token_rate_limit_max_requests=invalid_limit,
        qr_invalid_token_rate_limit_window_seconds=60,
        qr_read_rate_limit_max_requests=500,
        qr_read_rate_limit_window_seconds=60,
        qr_order_rate_limit_max_requests=500,
        qr_order_rate_limit_window_seconds=60,
    )
    app = create_order_app(cfg, redis_client=redis, db_session_factory=session_factory)
    return cfg, app


@pytest.mark.asyncio
async def test_invalid_and_tampered_qr_tokens_return_sanitized_401_with_zero_sql_and_zero_leaks(
) -> None:
    """15+ invalid/tampered QR vectors return friendly 401 with zero SQL and zero leaks."""
    redis = InMemoryRedis(healthy=True)
    zero_session = _ZeroQueryQrSession()
    cfg, order_app = _build_order_app(
        redis=redis,
        session_factory=_zero_query_factory(zero_session),
    )

    tenant_id = uuid4()
    table_id = uuid4()
    user_id = uuid4()
    now = datetime.now(UTC)

    valid_qr = create_qr_token(
        tenant_id=tenant_id,
        table_id=table_id,
        table_number=5,
        qr_version=1,
        settings=cfg,
    )
    header_b64, payload_b64, sig_b64 = valid_qr.split(".")
    flipped_sig = sig_b64[:-1] + ("A" if sig_b64[-1] != "A" else "B")
    tampered_payload = _b64url_json(
        {
            "typ": "table_qr",
            "tenant_id": str(tenant_id),
            "table_id": str(table_id),
            "table_number": 99,
            "qr_version": 1,
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(days=1)).timestamp()),
        }
    )
    none_header = _b64url_json({"alg": "none", "typ": "JWT"})
    base_claims = {
        "typ": "table_qr",
        "tenant_id": str(tenant_id),
        "table_id": str(table_id),
        "table_number": 5,
        "qr_version": 1,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(days=1)).timestamp()),
    }

    vectors: list[tuple[str, str, tuple[str, ...]]] = [
        ("garbage_plain", "not-a-jwt", ("not-a-jwt",)),
        ("garbage_tampered", "tampered-token", ("tampered-token",)),
        ("garbage_null", "null", ()),
        ("truncated_two_part", f"{header_b64}.{payload_b64}", (sig_b64,)),
        ("sig_bit_flip", f"{header_b64}.{payload_b64}.{flipped_sig}", (flipped_sig,)),
        ("tampered_payload", f"{header_b64}.{tampered_payload}.{sig_b64}", (tampered_payload,)),
        ("alg_none", f"{none_header}.{payload_b64}.", ("alg",)),
        (
            "alg_hs384",
            jwt.encode(base_claims, TEST_QR_SECRET, algorithm="HS384"),
            ("hs384",),
        ),
        (
            "alg_hs512",
            jwt.encode(base_claims, TEST_QR_SECRET, algorithm="HS512"),
            ("hs512",),
        ),
        (
            "wrong_secret",
            jwt.encode(
                base_claims,
                "completely-different-secret-key-over-32-bytes",
                algorithm="HS256",
            ),
            ("completely-different-secret-key",),
        ),
        (
            "staff_access_jwt",
            create_access_token(
                user_id=user_id,
                tenant_id=tenant_id,
                role=UserRole.WAITER,
                settings=cfg,
            ),
            (str(user_id),),
        ),
        (
            "staff_refresh_jwt",
            create_refresh_token(
                user_id=user_id,
                tenant_id=tenant_id,
                role=UserRole.MANAGER,
                settings=cfg,
            ),
            ("refresh",),
        ),
        (
            "expired_qr",
            create_qr_token(
                tenant_id=tenant_id,
                table_id=table_id,
                table_number=5,
                qr_version=1,
                settings=cfg,
                expires_delta=timedelta(seconds=-60),
            ),
            (),
        ),
        (
            "missing_qr_version",
            jwt.encode(
                {k: v for k, v in base_claims.items() if k != "qr_version"},
                TEST_QR_SECRET,
                algorithm="HS256",
            ),
            ("qr_version",),
        ),
        (
            "table_number_zero",
            jwt.encode({**base_claims, "table_number": 0}, TEST_QR_SECRET, algorithm="HS256"),
            ("table_number",),
        ),
        (
            "non_uuid_table_id",
            jwt.encode(
                {**base_claims, "table_id": "not-a-uuid"},
                TEST_QR_SECRET,
                algorithm="HS256",
            ),
            ("not-a-uuid",),
        ),
        (
            "exp_before_iat",
            jwt.encode(
                {
                    **base_claims,
                    "iat": int((now + timedelta(hours=1)).timestamp()),
                    "exp": int(now.timestamp()),
                },
                TEST_QR_SECRET,
                algorithm="HS256",
            ),
            (),
        ),
        ("oversized_token", "a" * 2100, ("aaaaaaa",)),
        ("xss_probe", quote("<script>alert(1)</script>", safe=""), ("<script>", "alert(1)")),
        ("sqli_probe", quote("' OR 1=1 --", safe=""), ("or 1=1",)),
        (
            "path_traversal_probe",
            quote("../../etc/passwd", safe=""),
            ("etc/passwd",),
        ),
        ("unicode_probe", quote("masa-şğü-🚀", safe=""), ("masa-şğü", "🚀")),
    ]

    valid_order_body = {"items": [{"menu_item_id": str(uuid4()), "quantity": 1}]}
    random_order_id = uuid4()

    async with AsyncClient(
        transport=ASGITransport(app=order_app), base_url="http://order-test"
    ) as client:
        for idx, (label, tok, extras) in enumerate(vectors):
            ip_headers = {
                "Origin": "https://localhost",
                "X-Real-IP": f"198.51.100.{(idx % 200) + 1}",
            }
            calls = (
                ("GET", f"/api/v1/qr/{tok}/menu", {}),
                (
                    "POST",
                    f"/api/v1/qr/{tok}/orders",
                    {
                        "headers": {**ip_headers, "Idempotency-Key": str(uuid4())},
                        "json": valid_order_body,
                    },
                ),
                ("GET", f"/api/v1/qr/{tok}/orders/{random_order_id}", {}),
                # Malformed order_id must still return 401 (never Pydantic 422 schema leak)
                ("GET", f"/api/v1/qr/{tok}/orders/not-a-uuid", {}),
            )
            for method, path, kwargs in calls:
                req_kwargs = dict(kwargs)
                headers = req_kwargs.pop("headers", ip_headers)
                resp = await client.request(method, path, headers=headers, **req_kwargs)
                assert resp.status_code == 401, (
                    f"[{label}] Expected 401 on {method} {path}, "
                    f"got {resp.status_code}: {resp.text}"
                )
                assert resp.json() == {"detail": QR_INVALID_TOKEN_DETAIL}
                assert resp.headers.get("access-control-allow-origin") == "https://localhost"
                assert_no_stack_trace_or_internal_leak(
                    resp.text,
                    resp.headers,
                    forbidden_extras=extras,
                )

    assert zero_session.executed_sql == []


@pytest.mark.asyncio
async def test_db_level_invalid_qr_states_match_friendly_401_without_oracle_or_leak() -> None:
    """Rotated, mismatched, missing, cross-tenant, and inactive QR tokens share identical 401."""
    now = datetime.now(UTC)
    tenant_a = Tenant(
        id=uuid4(), slug="bistro-a", name="Bistro A", currency="TRY", is_active=True
    )
    tenant_b = Tenant(
        id=uuid4(), slug="bistro-b", name="Bistro B", currency="TRY", is_active=True
    )
    tenant_c = Tenant(
        id=uuid4(), slug="inactive-c", name="Inactive C", currency="TRY", is_active=False
    )
    table_a5 = RestaurantTable(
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
    item_a = MenuItem(
        id=uuid4(),
        tenant_id=tenant_a.id,
        name="Adana Kebap",
        category="Main Course",
        description="Grilled lamb",
        price=Decimal("180.00"),
        stock_qty=10,
        is_available=True,
        created_at=now,
        updated_at=now,
    )

    redis = InMemoryRedis(healthy=True)
    session = _InMemoryQrSession(
        tenants=[tenant_a, tenant_b, tenant_c],
        tables=[table_a5],
        menu_items=[item_a],
    )
    cfg, order_app = _build_order_app(redis=redis, session_factory=lambda: session)

    invalid_tokens = [
        create_qr_token(
            tenant_id=tenant_a.id,
            table_id=table_a5.id,
            table_number=5,
            qr_version=1,
            settings=cfg,
        ),  # stale rotated version
        create_qr_token(
            tenant_id=tenant_a.id,
            table_id=table_a5.id,
            table_number=99,
            qr_version=2,
            settings=cfg,
        ),  # mismatched table number
        create_qr_token(
            tenant_id=tenant_a.id,
            table_id=uuid4(),
            table_number=5,
            qr_version=2,
            settings=cfg,
        ),  # nonexistent table
        create_qr_token(
            tenant_id=tenant_b.id,
            table_id=table_a5.id,
            table_number=5,
            qr_version=2,
            settings=cfg,
        ),  # cross-tenant forged
        create_qr_token(
            tenant_id=tenant_c.id,
            table_id=uuid4(),
            table_number=1,
            qr_version=1,
            settings=cfg,
        ),  # inactive tenant
    ]
    valid_token = create_qr_token(
        tenant_id=tenant_a.id,
        table_id=table_a5.id,
        table_number=5,
        qr_version=2,
        settings=cfg,
    )

    async with AsyncClient(
        transport=ASGITransport(app=order_app), base_url="http://order-test"
    ) as client:
        order_id = uuid4()
        for tok in invalid_tokens:
            for method, path, kwargs in (
                ("GET", f"/api/v1/qr/{tok}/menu", {}),
                (
                    "POST",
                    f"/api/v1/qr/{tok}/orders",
                    {
                        "headers": {"Idempotency-Key": str(uuid4())},
                        "json": {"items": [{"menu_item_id": str(item_a.id), "quantity": 1}]},
                    },
                ),
                ("GET", f"/api/v1/qr/{tok}/orders/{order_id}", {}),
            ):
                resp = await client.request(method, path, **kwargs)
                assert resp.status_code == 401
                assert resp.json() == {"detail": QR_INVALID_TOKEN_DETAIL}
                assert_no_stack_trace_or_internal_leak(
                    resp.text,
                    resp.headers,
                    forbidden_extras=("bistro-b", "inactive-c", "qr_version"),
                )

        ok_menu = await client.get(f"/api/v1/qr/{valid_token}/menu")
        assert ok_menu.status_code == 200
        assert ok_menu.json()["table_id"] == str(table_a5.id)


@pytest.mark.asyncio
async def test_qr_middleware_sanitizes_internal_500_without_stack_trace_when_debug_true() -> None:
    """Unhandled exceptions inside QR handlers return sanitized 500 even if `app.debug=True`."""
    redis = InMemoryRedis(healthy=True)
    cfg, order_app = _build_order_app(redis=redis, session_factory=_crashing_factory())
    order_app.debug = True

    valid_qr = create_qr_token(
        tenant_id=uuid4(),
        table_id=uuid4(),
        table_number=5,
        qr_version=1,
        settings=cfg,
    )
    headers = {"Origin": "https://localhost"}

    async with AsyncClient(
        transport=ASGITransport(app=order_app, raise_app_exceptions=False),
        base_url="http://order-test",
    ) as client:
        for method, path, kwargs in (
            ("GET", f"/api/v1/qr/{valid_qr}/menu", {}),
            (
                "POST",
                f"/api/v1/qr/{valid_qr}/orders",
                {
                    "headers": {**headers, "Idempotency-Key": str(uuid4())},
                    "json": {"items": [{"menu_item_id": str(uuid4()), "quantity": 1}]},
                },
            ),
            ("GET", f"/api/v1/qr/{valid_qr}/orders/{uuid4()}", {}),
        ):
            req_kwargs = dict(kwargs)
            req_headers = req_kwargs.pop("headers", headers)
            resp = await client.request(method, path, headers=req_headers, **req_kwargs)
            assert resp.status_code == 500, resp.text
            assert resp.json() == {"detail": QR_SERVER_ERROR_DETAIL}
            assert resp.headers.get("access-control-allow-origin") == "https://localhost"
            assert_no_stack_trace_or_internal_leak(
                resp.text,
                resp.headers,
                forbidden_extras=(
                    "TOP_SECRET_LEAK_123",
                    "RuntimeError",
                    "password authentication failed",
                ),
            )


def test_nginx_gateway_config_prevents_version_and_html_error_leakage() -> None:
    """Nginx config hides server version and emits JSON for upstream/API error responses."""
    nginx_conf = (ROOT_DIR / "infra" / "nginx" / "nginx.conf").read_text(encoding="utf-8")
    normalized = " ".join(nginx_conf.split())

    assert "server_tokens off;" in normalized
    assert 'add_header X-Content-Type-Options "nosniff" always;' in normalized
    assert "error_page 502 503 504 = @upstream_unavailable;" in normalized
    assert "default_type application/json;" in normalized
    assert "return 404 '{\"detail\":\"API route not found.\",\"gateway\":\"nginx\"}';" in normalized


def test_frontend_qr_route_shell_and_invalid_token_view_contract() -> None:
    """`/qr/:token` runs isolated in QrShell and never renders raw stack traces."""
    app_src = (ROOT_DIR / "frontend" / "src" / "App.tsx").read_text(encoding="utf-8")
    qr_shell_src = (ROOT_DIR / "frontend" / "src" / "components" / "QrShell.tsx").read_text(
        encoding="utf-8"
    )
    qr_layout_src = (
        ROOT_DIR / "frontend" / "src" / "components" / "qr" / "QrMobileMenuLayout.tsx"
    ).read_text(encoding="utf-8")

    assert "<Route element={<QrShell />}>" in app_src
    assert '<Route path="/qr/:token" element={<QrOrderView />} />' in app_src
    assert ".stack" not in qr_shell_src
    assert ".stack" not in qr_layout_src

    # Verify PR #64 friendly invalid-token view contracts automatically once merged.
    invalid_view_path = (
        ROOT_DIR / "frontend" / "src" / "components" / "qr" / "QrInvalidTokenView.tsx"
    )
    hook_path = ROOT_DIR / "frontend" / "src" / "hooks" / "useQrOrdering.ts"
    if invalid_view_path.exists() and hook_path.exists():
        invalid_view_src = invalid_view_path.read_text(encoding="utf-8")
        hook_src = hook_path.read_text(encoding="utf-8")
        assert 'data-testid="qr-invalid-token-error"' in invalid_view_src
        assert 'role="alert"' in invalid_view_src
        assert ".stack" not in invalid_view_src
        assert "classifyQrError" in hook_src
        assert ".stack" not in hook_src
