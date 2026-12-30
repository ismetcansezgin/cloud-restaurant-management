"""Day 17 offline unit tests verifying Chef RBAC `403 Forbidden` across all staff endpoints.

Covers `@Nizco07` Day 17 deliverable (`docs/IMPLEMENTATION_PLAN.md`):
- Exhaustive route-enumeration audit across `auth-service`, `menu-stock-service`,
  `order-service`, and `billing-reports-service` proving every authenticated staff
  route is explicitly classified as Chef-allowed or Chef-forbidden.
- Complete 22-call Waiter/Cashier/Manager `403 Forbidden` matrix with valid payloads,
  `Idempotency-Key`, `Origin: https://localhost` CORS headers, and zero DB queries.
- Positive controls proving Chef retains access to authorized KDS and self-service routes
  (`/auth/me`, `/menu`, `/orders/kds`, `/orders/snapshot?channels=kds`, `/preparing`,
  `/ready`, `/delivered`).
- `realtime-gateway` WebSocket RBAC proving Chef cannot join `tables` (`4403`) and never
  receives `table_status_changed` or `stock_updated` events.
- Frontend route-guard, navigation-shell, and WS-channel parity checks for `chef`.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID, uuid4

import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from starlette.websockets import WebSocketDisconnect
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis
from tests.integration.test_concurrent_stock_and_rls import load_service_modules
from tests.unit.test_order_day10_kds_cancel import _InMemoryKdsSession
from tests.unit.test_realtime_gateway_day09 import FakePubSubRedis

from shared.auth import CASHIER_ONLY_DETAIL
from shared.models import (
    MenuItem,
    Order,
    OrderItem,
    OrderSource,
    OrderStatus,
    RestaurantTable,
    TableStatus,
    Tenant,
    User,
    UserRole,
)
from shared.redis_client import kds_channel, publish_event, tables_channel

ROOT_DIR = Path(__file__).resolve().parents[2]

EXCLUDED_ROUTE_PREFIXES: tuple[str, ...] = (
    "/openapi.json",
    "/docs",
    "/redoc",
    "/api/v1/qr/",
)
EXCLUDED_EXACT_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("POST", "/api/v1/auth/login"),
        ("POST", "/api/v1/auth/refresh"),
    }
)

# Exhaustive authenticated staff route classification for UserRole.CHEF.
CHEF_ALLOWED_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/api/v1/auth/me"),
        ("POST", "/api/v1/auth/logout"),
        ("GET", "/api/v1/menu"),
        ("GET", "/api/v1/orders/kds"),
        ("GET", "/api/v1/orders/snapshot"),
        ("PATCH", "/api/v1/orders/{order_id}/preparing"),
        ("PATCH", "/api/v1/orders/{order_id}/ready"),
        ("PATCH", "/api/v1/orders/{order_id}/delivered"),
    }
)

CHEF_FORBIDDEN_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        # auth-service (Manager-only)
        ("GET", "/api/v1/auth/users"),
        ("POST", "/api/v1/auth/users"),
        ("DELETE", "/api/v1/auth/users/{user_id}"),
        # menu-stock-service (Waiter / Cashier / Manager)
        ("POST", "/api/v1/menu"),
        ("PATCH", "/api/v1/menu/{item_id}"),
        ("PATCH", "/api/v1/menu/{item_id}/stock"),
        ("GET", "/api/v1/tables"),
        ("POST", "/api/v1/tables"),
        ("PATCH", "/api/v1/tables/{table_id}"),
        ("GET", "/api/v1/tables/{table_id}/qr-token"),
        ("POST", "/api/v1/tables/{table_id}/qr-token/rotate"),
        ("GET", "/api/v1/audit-logs"),
        # order-service (Waiter / Manager)
        ("POST", "/api/v1/orders"),
        ("PATCH", "/api/v1/orders/{order_id}/cancel"),
        # billing-reports-service (Waiter / Cashier / Manager)
        ("GET", "/api/v1/bills/active"),
        ("GET", "/api/v1/bills/history"),
        ("GET", "/api/v1/bills/table/{table_id}"),
        ("POST", "/api/v1/bills/close"),
        ("GET", "/api/v1/bills/{bill_id}"),
        ("GET", "/api/v1/reports/revenue"),
    }
)


def _load_service(service_dir: str, settings_attr: str) -> tuple[ModuleType, ModuleType, type[Any]]:
    service_path = ROOT_DIR / "services" / service_dir
    for name in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
        sys.modules.pop(name, None)
    sys.path.insert(0, str(service_path))
    try:
        config_mod = importlib.import_module("app.config")
        main_mod = importlib.import_module("app.main")
        settings_cls = getattr(config_mod, settings_attr)
        return config_mod, main_mod, settings_cls
    finally:
        if sys.path and sys.path[0] == str(service_path):
            sys.path.pop(0)


def _make_jwt(*, tenant_id: UUID, role: str, user_id: UUID | None = None) -> str:
    now = datetime.now(UTC)
    payload = {
        "sub": str(user_id or uuid4()),
        "tenant_id": str(tenant_id),
        "role": role,
        "type": "access",
        "jti": str(uuid4()),
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=15)).timestamp()),
    }
    return jwt.encode(payload, TEST_JWT_SECRET, algorithm="HS256")


def _drain_events_until_pong(ws: Any) -> list[dict[str, Any]]:
    ws.send_json({"type": "ping"})
    events: list[dict[str, Any]] = []
    while True:
        msg = ws.receive_json()
        if msg.get("type") == "pong":
            return events
        events.append(msg)


def _collect_staff_routes(app: FastAPI) -> set[tuple[str, str]]:
    discovered: set[tuple[str, str]] = set()
    schema = app.openapi()
    for path, path_item in schema.get("paths", {}).items():
        if path.endswith("/healthz") or path.endswith("/readyz"):
            continue
        if any(path.startswith(prefix) for prefix in EXCLUDED_ROUTE_PREFIXES):
            continue
        for method in path_item:
            upper = method.upper()
            if upper not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
                continue
            pair = (upper, path)
            if pair in EXCLUDED_EXACT_ROUTES:
                continue
            discovered.add(pair)
    return discovered


class _ForbiddenDbResult:
    def scalar_one_or_none(self) -> Any:
        return None


class _ZeroQuerySession:
    """AsyncSession double that allows only RLS `set_config` and rejects all SQL queries."""

    def __init__(self) -> None:
        self.executed_sql: list[str] = []

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        del params
        sql = str(statement)
        if "set_config('app.tenant_id'" in sql:
            return _ForbiddenDbResult()
        self.executed_sql.append(sql)
        raise AssertionError(f"Chef 403 RBAC guard must block before SQL query: {sql}")


def _zero_query_session_factory(session: _ZeroQuerySession) -> Any:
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


class _FakeScalarSeq:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)


class _FakeResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    def one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    def scalars(self) -> _FakeScalarSeq:
        return _FakeScalarSeq(self._rows)


class _ChefPositiveAuthSession:
    """Minimal session double serving `GET /api/v1/auth/me` for the Chef user."""

    def __init__(self, user: User, tenant: Tenant) -> None:
        self._user = user
        self._tenant = tenant

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        del params
        sql = str(statement)
        if "set_config('app.tenant_id'" in sql:
            return _FakeResult([])
        if "FROM users" in sql:
            return _FakeResult([self._user])
        if "FROM tenants" in sql:
            return _FakeResult([self._tenant])
        raise AssertionError(f"Unexpected SQL in Chef auth/me positive test: {sql}")

    async def __aenter__(self) -> _ChefPositiveAuthSession:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        del exc_type, exc, tb

    def begin(self) -> _ChefPositiveAuthSession:
        return self


def _build_all_http_apps(
    *,
    redis: InMemoryRedis,
    session_factory: Any,
) -> dict[str, FastAPI]:
    services = (
        ("auth", "auth-service", "AuthServiceSettings"),
        ("menu", "menu-stock-service", "MenuStockServiceSettings"),
        ("order", "order-service", "OrderServiceSettings"),
        ("billing", "billing-reports-service", "BillingReportsServiceSettings"),
    )
    apps: dict[str, FastAPI] = {}
    for key, dir_name, settings_name in services:
        cfg_cls, create_app = load_service_modules(dir_name, settings_name)
        cfg = cfg_cls(
            jwt_secret_key=TEST_JWT_SECRET,
            qr_token_secret_key=TEST_QR_SECRET,
        )
        apps[key] = create_app(
            cfg,
            redis_client=redis,
            db_session_factory=session_factory,
        )
    return apps


def test_all_authenticated_staff_routes_are_explicitly_classified_for_chef() -> None:
    """Zero unclassified authenticated routes may exist across the 4 HTTP microservices."""
    redis = InMemoryRedis(healthy=True)
    session = _ZeroQuerySession()
    apps = _build_all_http_apps(
        redis=redis,
        session_factory=_zero_query_session_factory(session),
    )

    discovered: set[tuple[str, str]] = set()
    for app in apps.values():
        discovered.update(_collect_staff_routes(app))

    expected_all = CHEF_ALLOWED_ROUTES | CHEF_FORBIDDEN_ROUTES
    assert CHEF_ALLOWED_ROUTES.isdisjoint(CHEF_FORBIDDEN_ROUTES)
    unclassified = discovered - expected_all
    missing = expected_all - discovered
    assert not unclassified, f"Unclassified staff routes found: {sorted(unclassified)}"
    assert not missing, f"Classified routes missing from apps: {sorted(missing)}"


@pytest.mark.asyncio
async def test_chef_gets_403_on_all_22_waiter_cashier_manager_calls_with_zero_sql() -> None:
    """Every Waiter, Cashier, and Manager endpoint returns 403 + CORS with zero SQL queries."""
    tenant_id = uuid4()
    chef_token = _make_jwt(tenant_id=tenant_id, role=UserRole.CHEF.value)
    base_headers = {
        "Authorization": f"Bearer {chef_token}",
        "Origin": "https://localhost",
    }

    redis = InMemoryRedis(healthy=True)
    guard_session = _ZeroQuerySession()
    apps = _build_all_http_apps(
        redis=redis,
        session_factory=_zero_query_session_factory(guard_session),
    )

    user_id = uuid4()
    item_id = uuid4()
    table_id = uuid4()
    order_id = uuid4()
    bill_id = uuid4()

    calls: list[tuple[str, str, str, dict[str, Any]]] = [
        # auth-service (3)
        ("auth", "GET", "/api/v1/auth/users", {}),
        (
            "auth",
            "POST",
            "/api/v1/auth/users",
            {
                "json": {
                    "full_name": "Unauthorized Staff",
                    "email": "nope@bistro.local",
                    "role": "waiter",
                    "password": "StrongPassword123!",
                }
            },
        ),
        ("auth", "DELETE", f"/api/v1/auth/users/{user_id}", {}),
        # menu-stock-service (10 calls covering 9 routes + csv export)
        (
            "menu",
            "POST",
            "/api/v1/menu",
            {
                "json": {
                    "name": "Chef Forbidden Dish",
                    "category": "Main Course",
                    "price": "120.00",
                    "stock_qty": 5,
                    "is_available": True,
                }
            },
        ),
        ("menu", "PATCH", f"/api/v1/menu/{item_id}", {"json": {"price": "99.00"}}),
        (
            "menu",
            "PATCH",
            f"/api/v1/menu/{item_id}/stock",
            {"json": {"stock_qty": 0, "reason": "Chef attempt"}},
        ),
        ("menu", "GET", "/api/v1/tables", {}),
        (
            "menu",
            "POST",
            "/api/v1/tables",
            {"json": {"table_number": 99, "name": "Secret Table", "capacity": 4}},
        ),
        ("menu", "PATCH", f"/api/v1/tables/{table_id}", {"json": {"status": "occupied"}}),
        ("menu", "GET", f"/api/v1/tables/{table_id}/qr-token", {}),
        ("menu", "POST", f"/api/v1/tables/{table_id}/qr-token/rotate", {}),
        ("menu", "GET", "/api/v1/audit-logs?format=json", {}),
        ("menu", "GET", "/api/v1/audit-logs?format=csv", {}),
        # order-service (4)
        (
            "order",
            "POST",
            "/api/v1/orders",
            {
                "headers": {**base_headers, "Idempotency-Key": str(uuid4())},
                "json": {
                    "table_id": str(table_id),
                    "items": [{"menu_item_id": str(item_id), "quantity": 1}],
                },
            },
        ),
        (
            "order",
            "PATCH",
            f"/api/v1/orders/{order_id}/cancel",
            {"json": {"reason": "Chef cannot cancel"}},
        ),
        ("order", "GET", "/api/v1/orders/snapshot?channels=tables", {}),
        ("order", "GET", "/api/v1/orders/snapshot?channels=tables,kds", {}),
        # billing-reports-service (6)
        ("billing", "GET", "/api/v1/bills/active", {}),
        ("billing", "GET", "/api/v1/bills/history", {}),
        ("billing", "GET", f"/api/v1/bills/table/{table_id}", {}),
        (
            "billing",
            "POST",
            "/api/v1/bills/close",
            {"json": {"table_id": str(table_id), "payment_method": "card"}},
        ),
        ("billing", "GET", f"/api/v1/bills/{bill_id}", {}),
        ("billing", "GET", "/api/v1/reports/revenue?from=2026-12-01&to=2026-12-19", {}),
    ]

    async with (
        AsyncClient(transport=ASGITransport(app=apps["auth"]), base_url="http://auth") as auth_c,
        AsyncClient(transport=ASGITransport(app=apps["menu"]), base_url="http://menu") as menu_c,
        AsyncClient(
            transport=ASGITransport(app=apps["order"]), base_url="http://order"
        ) as order_c,
        AsyncClient(
            transport=ASGITransport(app=apps["billing"]), base_url="http://billing"
        ) as bill_c,
    ):
        clients = {"auth": auth_c, "menu": menu_c, "order": order_c, "billing": bill_c}
        for svc, method, path, kwargs in calls:
            req_kwargs = dict(kwargs)
            headers = req_kwargs.pop("headers", base_headers)
            resp = await clients[svc].request(method, path, headers=headers, **req_kwargs)
            assert resp.status_code == 403, (
                f"Expected 403 for chef on {svc} {method} {path}, "
                f"got {resp.status_code}: {resp.text}"
            )
            body = resp.json()
            assert isinstance(body.get("detail"), str) and body["detail"].strip()
            assert resp.headers.get("access-control-allow-origin") == "https://localhost", (
                f"Missing CORS header on 403 for {svc} {method} {path}"
            )
            if svc == "billing" and method == "POST" and path == "/api/v1/bills/close":
                assert body["detail"] == CASHIER_ONLY_DETAIL

    assert guard_session.executed_sql == []


@pytest.mark.asyncio
async def test_chef_positive_controls_allow_kds_and_self_service_routes() -> None:
    """Chef retains 200 OK access on `/auth/me`, `/menu`, KDS queue/snapshot, and lifecycle."""
    now = datetime.now(UTC)
    tenant = Tenant(
        id=uuid4(),
        slug="bistro-istanbul",
        name="Bistro Istanbul",
        currency="TRY",
        is_active=True,
    )
    chef = User(
        id=uuid4(),
        tenant_id=tenant.id,
        full_name="Ayse Chef",
        email="chef@bistro.local",
        password_hash="not-used-in-me",
        role=UserRole.CHEF.value,
        is_active=True,
        created_at=now,
    )
    chef_headers = {
        "Authorization": f"Bearer {_make_jwt(tenant_id=tenant.id, role='chef', user_id=chef.id)}"
    }
    redis = InMemoryRedis(healthy=True)

    # 1. auth-service GET /api/v1/auth/me
    auth_cfg, create_auth_app = load_service_modules("auth-service", "AuthServiceSettings")
    auth_app = create_auth_app(
        auth_cfg(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET),
        redis_client=redis,
        db_session_factory=lambda: _ChefPositiveAuthSession(chef, tenant),
    )
    async with AsyncClient(transport=ASGITransport(app=auth_app), base_url="http://auth") as cli:
        me_res = await cli.get("/api/v1/auth/me", headers=chef_headers)
        assert me_res.status_code == 200
        assert me_res.json()["role"] == "chef"

    # 2. menu-stock-service GET /api/v1/menu (cached read)
    menu_cfg, create_menu_app = load_service_modules(
        "menu-stock-service", "MenuStockServiceSettings"
    )
    item = MenuItem(
        id=uuid4(),
        tenant_id=tenant.id,
        name="Adana Kebap",
        category="Main Course",
        description="Charcoal lamb",
        price=Decimal("180.00"),
        stock_qty=5,
        is_available=True,
        created_at=now,
        updated_at=now,
    )
    from tests.unit.test_menu_stock_day06 import _InMemoryMenuSession

    menu_app = create_menu_app(
        menu_cfg(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET),
        redis_client=redis,
        db_session_factory=lambda: _InMemoryMenuSession([tenant], [item]),
    )
    async with AsyncClient(transport=ASGITransport(app=menu_app), base_url="http://menu") as cli:
        menu_res = await cli.get("/api/v1/menu", headers=chef_headers)
        assert menu_res.status_code == 200
        assert len(menu_res.json()["items"]) == 1

    # 3. order-service KDS queue, snapshot(kds), preparing, ready, delivered
    table = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant.id,
        table_number=4,
        name="Table 4",
        capacity=4,
        status=TableStatus.AWAITING_ORDER.value,
        qr_version=1,
        created_at=now,
        updated_at=now,
    )
    order = Order(
        id=uuid4(),
        tenant_id=tenant.id,
        table_id=table.id,
        created_by_user_id=uuid4(),
        source=OrderSource.WAITER.value,
        status=OrderStatus.PENDING.value,
        subtotal=Decimal("180.00"),
        created_at=now,
        updated_at=now,
    )
    order.items = [
        OrderItem(
            id=uuid4(),
            tenant_id=tenant.id,
            order_id=order.id,
            menu_item_id=item.id,
            item_name="Adana Kebap",
            quantity=1,
            unit_price=Decimal("180.00"),
            line_total=Decimal("180.00"),
            notes=None,
            created_at=now,
        )
    ]
    kds_session = _InMemoryKdsSession(tables=[table], menu_items=[item], orders=[order])
    order_cfg, create_order_app = load_service_modules("order-service", "OrderServiceSettings")
    order_app = create_order_app(
        order_cfg(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET),
        redis_client=redis,
        db_session_factory=lambda: kds_session,
    )
    async with AsyncClient(
        transport=ASGITransport(app=order_app), base_url="http://order"
    ) as cli:
        kds_res = await cli.get("/api/v1/orders/kds", headers=chef_headers)
        assert kds_res.status_code == 200
        assert [o["order_id"] for o in kds_res.json()["orders"]] == [str(order.id)]

        for snap_url in ("/api/v1/orders/snapshot", "/api/v1/orders/snapshot?channels=kds"):
            snap_res = await cli.get(snap_url, headers=chef_headers)
            assert snap_res.status_code == 200
            snap = snap_res.json()
            assert snap["channels"] == ["kds"]
            assert snap["tables"] == []
            assert snap["menu_items"] == []
            assert snap["ready_orders"] == []
            assert [o["order_id"] for o in snap["kds_orders"]] == [str(order.id)]

        prep_res = await cli.patch(f"/api/v1/orders/{order.id}/preparing", headers=chef_headers)
        assert prep_res.status_code == 200
        assert prep_res.json()["status"] == "preparing"

        ready_res = await cli.patch(f"/api/v1/orders/{order.id}/ready", headers=chef_headers)
        assert ready_res.status_code == 200
        assert ready_res.json()["status"] == "ready"

        deliv_res = await cli.patch(f"/api/v1/orders/{order.id}/delivered", headers=chef_headers)
        assert deliv_res.status_code == 200
        assert deliv_res.json()["status"] == "delivered"


def test_realtime_gateway_enforces_chef_4403_and_kds_event_isolation() -> None:
    """Chef WS rejects `tables` with 4403 and drops non-KDS/spoofed table & stock events."""
    _, gw_main, gw_settings_cls = _load_service("realtime-gateway", "RealtimeGatewaySettings")
    redis = FakePubSubRedis(healthy=True)
    gw_app = gw_main.create_app(
        gw_settings_cls(jwt_secret_key=TEST_JWT_SECRET, ws_pubsub_poll_timeout_seconds=0.01),
        redis_client=redis,
    )

    tenant_id = uuid4()
    chef_tok = _make_jwt(tenant_id=tenant_id, role="chef")
    order_id = str(uuid4())
    table_id = str(uuid4())
    item_id = str(uuid4())

    with TestClient(gw_app) as client:
        for forbidden_channels in ("tables", "kds,tables"):
            with pytest.raises(WebSocketDisconnect) as exc_info:
                with client.websocket_connect(
                    f"/ws?token={chef_tok}&channels={forbidden_channels}"
                ) as ws_forbidden:
                    ws_forbidden.receive_json()
            assert exc_info.value.code == 4403

        with (
            client.websocket_connect(f"/ws?token={chef_tok}&channels=kds") as ws_kds,
            client.websocket_connect(f"/ws?token={chef_tok}") as ws_default,
        ):
            for sock in (ws_kds, ws_default):
                hello = sock.receive_json()
                assert hello["type"] == "connected"
                assert hello["channels"] == ["kds"]

            async def _publish_mixed() -> None:
                # Forbidden events on tables channel AND spoofed onto kds channel
                await publish_event(
                    redis,
                    tables_channel(tenant_id),
                    {
                        "event": "table_status_changed",
                        "tenant_id": str(tenant_id),
                        "table_id": table_id,
                        "table_number": 5,
                        "status": "occupied",
                        "timestamp": "2026-12-19T12:00:00Z",
                    },
                )
                await publish_event(
                    redis,
                    tables_channel(tenant_id),
                    {
                        "event": "stock_updated",
                        "tenant_id": str(tenant_id),
                        "menu_item_id": item_id,
                        "stock_qty": 0,
                        "is_sold_out": True,
                        "timestamp": "2026-12-19T12:00:00Z",
                    },
                )
                await publish_event(
                    redis,
                    kds_channel(tenant_id),
                    {
                        "event": "stock_updated",
                        "tenant_id": str(tenant_id),
                        "menu_item_id": item_id,
                        "stock_qty": 0,
                        "is_sold_out": True,
                        "timestamp": "2026-12-19T12:00:00Z",
                    },
                )
                # Authorized KDS events
                await publish_event(
                    redis,
                    kds_channel(tenant_id),
                    {
                        "event": "new_order",
                        "tenant_id": str(tenant_id),
                        "order_id": order_id,
                        "table_id": table_id,
                        "table_number": 5,
                        "table_name": "Table 5",
                        "source": "qr",
                        "status": "pending",
                        "items": [],
                        "created_at": "2026-12-19T12:00:01Z",
                    },
                )
                await publish_event(
                    redis,
                    kds_channel(tenant_id),
                    {
                        "event": "order_ready",
                        "tenant_id": str(tenant_id),
                        "order_id": order_id,
                        "table_id": table_id,
                        "table_number": 5,
                        "table_name": "Table 5",
                        "status": "ready",
                        "timestamp": "2026-12-19T12:00:02Z",
                    },
                )
                await publish_event(
                    redis,
                    kds_channel(tenant_id),
                    {
                        "event": "order_cancelled",
                        "tenant_id": str(tenant_id),
                        "order_id": order_id,
                        "table_id": table_id,
                        "table_number": 5,
                        "reason": "Test cancel",
                        "timestamp": "2026-12-19T12:00:03Z",
                    },
                )
                await asyncio.sleep(0.05)

            assert client.portal is not None
            client.portal.call(_publish_mixed)

            for sock in (ws_kds, ws_default):
                events = _drain_events_until_pong(sock)
                assert [ev["event"] for ev in events] == [
                    "new_order",
                    "order_ready",
                    "order_cancelled",
                ]


def test_frontend_chef_route_access_nav_shell_and_ws_channel_guards() -> None:
    """Frontend route guards, navigation config, and WS channels restrict Chef to `/kds`."""
    route_access_src = (ROOT_DIR / "frontend" / "src" / "lib" / "routeAccess.ts").read_text(
        encoding="utf-8"
    )
    protected_route_src = (
        ROOT_DIR / "frontend" / "src" / "components" / "ProtectedRoute.tsx"
    ).read_text(encoding="utf-8")
    realtime_store_src = (
        ROOT_DIR / "frontend" / "src" / "lib" / "realtimeStore.ts"
    ).read_text(encoding="utf-8")
    ws_client_src = (ROOT_DIR / "frontend" / "src" / "lib" / "wsClient.ts").read_text(
        encoding="utf-8"
    )

    assert '"/waiter": ["waiter", "manager"]' in route_access_src
    assert '"/kds": ["chef", "manager"]' in route_access_src
    assert '"/cashier": ["cashier", "manager"]' in route_access_src
    assert '"/manager": ["manager"]' in route_access_src
    assert 'chef: "/kds"' in route_access_src
    assert "redirect_home" in protected_route_src
    assert 'navItems: [{ to: "/kds", label: "KDS Queue", shortLabel: "KDS" }]' in (
        realtime_store_src
    )
    assert 'chef: ["kds"]' in ws_client_src
