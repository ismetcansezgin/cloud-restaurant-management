"""Unit tests for Day 09 realtime-gateway WebSocket auth, RBAC, Pub/Sub fan-out, and keepalive."""

from __future__ import annotations

import asyncio
import importlib
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID, uuid4

import jwt
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from tests.conftest import TEST_JWT_SECRET, InMemoryRedis

from shared.redis_client import kds_channel, publish_event, revoked_jti_key, tables_channel

ROOT_DIR = Path(__file__).resolve().parents[2]


class _FakePubSub:
    """Async Redis Pub/Sub subscription double supporting standard `timeout` kwarg."""

    def __init__(
        self,
        owner: FakePubSubRedis,
        *,
        ignore_subscribe_messages: bool = True,
    ) -> None:
        self._owner = owner
        self._ignore_subscribe_messages = ignore_subscribe_messages
        self.channels: set[str] = set()
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def subscribe(self, *channels: str) -> None:
        for channel in channels:
            self.channels.add(channel)
            if not self._ignore_subscribe_messages:
                await self.queue.put({"type": "subscribe", "channel": channel, "data": 1})

    async def unsubscribe(self, *channels: str) -> None:
        targets = channels or tuple(self.channels)
        for channel in targets:
            self.channels.discard(channel)

    async def get_message(
        self,
        *,
        ignore_subscribe_messages: bool = True,
        timeout: float = 0.0,  # noqa: ASYNC109 - mirrors redis.asyncio.client.PubSub.get_message
    ) -> dict[str, Any] | None:
        del ignore_subscribe_messages
        if timeout <= 0:
            try:
                return self.queue.get_nowait()
            except asyncio.QueueEmpty:
                return None
        try:
            return await asyncio.wait_for(self.queue.get(), timeout=timeout)
        except TimeoutError:
            return None

    async def aclose(self) -> None:
        self._owner.subscribers.discard(self)
        self.channels.clear()


class _WaitSecondsPubSub(_FakePubSub):
    """PubSub double mirroring `wait_seconds` parameter signature."""

    async def get_message(  # type: ignore[override]
        self,
        *,
        ignore_subscribe_messages: bool | None = None,
        wait_seconds: float = 0.0,
    ) -> dict[str, Any] | None:
        del ignore_subscribe_messages
        if wait_seconds <= 0:
            try:
                return self.queue.get_nowait()
            except asyncio.QueueEmpty:
                return None
        try:
            return await asyncio.wait_for(self.queue.get(), timeout=wait_seconds)
        except TimeoutError:
            return None


class FakePubSubRedis(InMemoryRedis):
    """InMemoryRedis extended with async `pubsub()` fan-out and optional `exists()` fault."""

    def __init__(
        self,
        *,
        healthy: bool = True,
        fail_exists: bool = False,
        use_wait_seconds: bool = False,
    ) -> None:
        super().__init__(healthy=healthy)
        self.fail_exists = fail_exists
        self.use_wait_seconds = use_wait_seconds
        self.subscribers: set[_FakePubSub] = set()

    async def exists(self, *keys: str) -> int:
        if self.fail_exists:
            raise ConnectionError("Redis unavailable during JTI check")
        return await super().exists(*keys)

    def pubsub(self, *, ignore_subscribe_messages: bool = True) -> _FakePubSub:
        cls = _WaitSecondsPubSub if self.use_wait_seconds else _FakePubSub
        sub = cls(self, ignore_subscribe_messages=ignore_subscribe_messages)
        self.subscribers.add(sub)
        return sub

    async def publish(self, channel: str, message: str) -> int:
        await super().publish(channel, message)
        delivered = 0
        for sub in list(self.subscribers):
            if channel in sub.channels:
                await sub.queue.put(
                    {"type": "message", "channel": channel, "data": str(message)}
                )
                delivered += 1
        return delivered


def _load_realtime_gateway() -> tuple[ModuleType, ModuleType]:
    service_path = ROOT_DIR / "services" / "realtime-gateway"
    for name in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
        sys.modules.pop(name, None)
    sys.path.insert(0, str(service_path))
    try:
        config_mod = importlib.import_module("app.config")
        main_mod = importlib.import_module("app.main")
        return config_mod, main_mod
    finally:
        if sys.path and sys.path[0] == str(service_path):
            sys.path.pop(0)


def _make_ws_token(
    *,
    tenant_id: UUID | str | None = None,
    user_id: UUID | str | None = None,
    role: str = "waiter",
    jti: str | None = None,
    token_type: str = "access",
    expires_delta: timedelta = timedelta(minutes=15),
    secret: str = TEST_JWT_SECRET,
) -> str:
    now = datetime.now(UTC)
    payload = {
        "sub": str(user_id or uuid4()),
        "tenant_id": str(tenant_id or uuid4()),
        "role": role,
        "type": token_type,
        "jti": jti or str(uuid4()),
        "iat": int(now.timestamp()),
        "exp": int((now + expires_delta).timestamp()),
    }
    return jwt.encode(payload, secret, algorithm="HS256")


def _canonical_events(tenant_id: UUID) -> list[tuple[str, dict[str, Any]]]:
    tid = str(tenant_id)
    ts = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    return [
        (
            kds_channel(tid),
            {
                "event": "new_order",
                "tenant_id": tid,
                "order_id": str(uuid4()),
                "table_id": str(uuid4()),
                "table_number": 5,
                "table_name": "Table 5",
                "source": "qr",
                "status": "pending",
                "items": [
                    {
                        "menu_item_id": str(uuid4()),
                        "name": "Adana Kebap",
                        "quantity": 2,
                        "notes": None,
                    }
                ],
                "created_at": ts,
            },
        ),
        (
            kds_channel(tid),
            {
                "event": "order_ready",
                "tenant_id": tid,
                "order_id": str(uuid4()),
                "table_id": str(uuid4()),
                "table_number": 5,
                "table_name": "Table 5",
                "status": "ready",
                "timestamp": ts,
            },
        ),
        (
            kds_channel(tid),
            {
                "event": "order_cancelled",
                "tenant_id": tid,
                "order_id": str(uuid4()),
                "table_id": str(uuid4()),
                "table_number": 5,
                "reason": "Customer changed mind",
                "timestamp": ts,
            },
        ),
        (
            tables_channel(tid),
            {
                "event": "table_status_changed",
                "tenant_id": tid,
                "table_id": str(uuid4()),
                "table_number": 5,
                "status": "awaiting_order",
                "timestamp": ts,
            },
        ),
        (
            tables_channel(tid),
            {
                "event": "stock_updated",
                "tenant_id": tid,
                "menu_item_id": str(uuid4()),
                "stock_qty": 0,
                "is_sold_out": True,
                "timestamp": ts,
            },
        ),
    ]


def _receive_events_until_pong(ws: Any) -> list[dict[str, Any]]:
    """Send a ping frame and collect all buffered server events before its pong."""
    ws.send_json({"type": "ping"})
    events: list[dict[str, Any]] = []
    while True:
        frame = ws.receive_json()
        if frame.get("type") == "pong":
            assert str(frame.get("timestamp", "")).endswith("Z")
            return events
        events.append(frame)


def test_ws_auth_4401_rejections() -> None:
    config_mod, main_mod = _load_realtime_gateway()
    settings = config_mod.RealtimeGatewaySettings(jwt_secret_key=TEST_JWT_SECRET)
    redis = FakePubSubRedis(healthy=True)
    redis.store[revoked_jti_key("revoked-jti")] = "1"
    app = main_mod.create_app(settings, redis_client=redis)

    tenant_id = uuid4()
    bad_tokens = [
        "",
        _make_ws_token(tenant_id=tenant_id, secret="wrong-jwt-secret-key-at-least-32b"),
        _make_ws_token(tenant_id=tenant_id, expires_delta=timedelta(minutes=-1)),
        _make_ws_token(tenant_id=tenant_id, token_type="refresh"),
        _make_ws_token(tenant_id="not-a-uuid"),
        _make_ws_token(tenant_id=tenant_id, user_id="not-a-uuid"),
        _make_ws_token(tenant_id=tenant_id, role="guest"),
        _make_ws_token(tenant_id=tenant_id, jti="revoked-jti"),
    ]

    with TestClient(app) as client:
        for bad_token in bad_tokens:
            url = "/ws" if not bad_token else f"/ws?token={bad_token}"
            with pytest.raises(WebSocketDisconnect) as exc:
                with client.websocket_connect(url) as ws:
                    ws.receive_json()
            assert exc.value.code == 4401

    # Fail-closed when Redis JTI lookup raises an error
    failing_redis = FakePubSubRedis(healthy=True, fail_exists=True)
    fail_app = main_mod.create_app(settings, redis_client=failing_redis)
    valid_token = _make_ws_token(tenant_id=tenant_id, role="waiter")
    with TestClient(fail_app) as client:
        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect(f"/ws?token={valid_token}") as ws:
                ws.receive_json()
        assert exc.value.code == 4401


def test_ws_auth_header_query_and_tenant_spoof_ignored() -> None:
    config_mod, main_mod = _load_realtime_gateway()
    settings = config_mod.RealtimeGatewaySettings(jwt_secret_key=TEST_JWT_SECRET)
    redis = FakePubSubRedis(healthy=True)
    app = main_mod.create_app(settings, redis_client=redis)

    tenant_a = uuid4()
    tenant_b = uuid4()
    chef_token = _make_ws_token(tenant_id=tenant_a, role="chef")
    waiter_token = _make_ws_token(tenant_id=tenant_a, role="waiter")

    with TestClient(app) as client:
        # Authorization: Bearer header auth + spoofed ?tenant_id ignored
        with client.websocket_connect(
            f"/ws?channels=kds&tenant_id={tenant_b}",
            headers={"Authorization": f"Bearer {chef_token}"},
        ) as ws_chef:
            assert ws_chef.receive_json() == {
                "type": "connected",
                "tenant_id": str(tenant_a),
                "channels": ["kds"],
            }

        # Query ?token= auth + order-preserving channel deduplication
        with client.websocket_connect(
            f"/ws?token={waiter_token}&channels=tables,kds,tables&tenant_id={tenant_b}"
        ) as ws_waiter:
            assert ws_waiter.receive_json() == {
                "type": "connected",
                "tenant_id": str(tenant_a),
                "channels": ["tables", "kds"],
            }


def test_ws_channel_authorization_4403_and_defaults() -> None:
    config_mod, main_mod = _load_realtime_gateway()
    settings = config_mod.RealtimeGatewaySettings(jwt_secret_key=TEST_JWT_SECRET)
    redis = FakePubSubRedis(healthy=True)
    app = main_mod.create_app(settings, redis_client=redis)

    tenant_id = uuid4()
    chef_token = _make_ws_token(tenant_id=tenant_id, role="chef")
    manager_token = _make_ws_token(tenant_id=tenant_id, role="manager")

    with TestClient(app) as client:
        for forbidden_query in (
            f"/ws?token={chef_token}&channels=tables",
            f"/ws?token={chef_token}&channels=kds,tables",
            f"/ws?token={manager_token}&channels=billing",
            f"/ws?token={manager_token}&channels=,,,",
        ):
            with pytest.raises(WebSocketDisconnect) as exc:
                with client.websocket_connect(forbidden_query) as ws:
                    ws.receive_json()
            assert exc.value.code == 4403

        # Omitted or whitespace ?channels defaults to sorted allowed channels
        with client.websocket_connect(f"/ws?token={manager_token}") as ws_mgr:
            assert ws_mgr.receive_json() == {
                "type": "connected",
                "tenant_id": str(tenant_id),
                "channels": ["kds", "tables"],
            }


def test_ws_pubsub_fanout_all_5_events_and_4_roles_over_websocket() -> None:
    config_mod, main_mod = _load_realtime_gateway()
    settings = config_mod.RealtimeGatewaySettings(
        jwt_secret_key=TEST_JWT_SECRET,
        ws_pubsub_poll_timeout_seconds=0.01,
    )
    redis = FakePubSubRedis(healthy=True)
    app = main_mod.create_app(settings, redis_client=redis)

    tenant_a = uuid4()
    tenant_b = uuid4()

    tok_a_mgr = _make_ws_token(tenant_id=tenant_a, role="manager")
    tok_a_waiter = _make_ws_token(tenant_id=tenant_a, role="waiter")
    tok_a_chef = _make_ws_token(tenant_id=tenant_a, role="chef")
    tok_a_cashier = _make_ws_token(tenant_id=tenant_a, role="cashier")
    tok_b_mgr = _make_ws_token(tenant_id=tenant_b, role="manager")

    with TestClient(app) as client:
        with (
            client.websocket_connect(f"/ws?token={tok_a_mgr}&channels=kds,tables") as ws_a_mgr,
            client.websocket_connect(
                f"/ws?token={tok_a_waiter}&channels=kds,tables"
            ) as ws_a_waiter,
            client.websocket_connect(f"/ws?token={tok_a_chef}&channels=kds") as ws_a_chef,
            client.websocket_connect(
                f"/ws?token={tok_a_cashier}&channels=kds,tables"
            ) as ws_a_cashier,
            client.websocket_connect(f"/ws?token={tok_b_mgr}&channels=kds,tables") as ws_b_mgr,
        ):
            for ws in (ws_a_mgr, ws_a_waiter, ws_a_chef, ws_a_cashier, ws_b_mgr):
                hello = ws.receive_json()
                assert hello["type"] == "connected"

            assert app.state.hub.active_connection_count == 5
            assert app.state.hub.subscribed_channels == {
                kds_channel(tenant_a),
                tables_channel(tenant_a),
                kds_channel(tenant_b),
                tables_channel(tenant_b),
            }

            async def _publish_all() -> None:
                for channel, payload in _canonical_events(tenant_a):
                    await publish_event(redis, channel, payload)
                await asyncio.sleep(0.05)

            assert client.portal is not None
            client.portal.call(_publish_all)

            mgr_events = _receive_events_until_pong(ws_a_mgr)
            waiter_events = _receive_events_until_pong(ws_a_waiter)
            chef_events = _receive_events_until_pong(ws_a_chef)
            cashier_events = _receive_events_until_pong(ws_a_cashier)
            tenant_b_events = _receive_events_until_pong(ws_b_mgr)

            assert {ev["event"] for ev in mgr_events} == {
                "new_order",
                "order_ready",
                "order_cancelled",
                "table_status_changed",
                "stock_updated",
            }
            assert {ev["event"] for ev in waiter_events} == {
                "table_status_changed",
                "stock_updated",
                "order_ready",
                "order_cancelled",
            }
            assert {ev["event"] for ev in chef_events} == {
                "new_order",
                "order_ready",
                "order_cancelled",
            }
            assert {ev["event"] for ev in cashier_events} == {
                "table_status_changed",
                "order_ready",
            }
            assert tenant_b_events == []


def test_ws_channel_scoping_and_defense_in_depth_tenant_drop() -> None:
    config_mod, main_mod = _load_realtime_gateway()
    settings = config_mod.RealtimeGatewaySettings(
        jwt_secret_key=TEST_JWT_SECRET,
        ws_pubsub_poll_timeout_seconds=0.01,
    )
    redis = FakePubSubRedis(healthy=True)
    app = main_mod.create_app(settings, redis_client=redis)

    tenant_a = uuid4()
    tenant_b = uuid4()
    tok_a_mgr = _make_ws_token(tenant_id=tenant_a, role="manager")

    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={tok_a_mgr}&channels=kds") as ws_mgr_kds_only:
            assert ws_mgr_kds_only.receive_json() == {
                "type": "connected",
                "tenant_id": str(tenant_a),
                "channels": ["kds"],
            }

            async def _publish_mixed() -> None:
                # 1. `tables` channel event should not reach socket subscribed only to `kds`
                await publish_event(
                    redis,
                    tables_channel(tenant_a),
                    {
                        "event": "table_status_changed",
                        "tenant_id": str(tenant_a),
                        "table_id": str(uuid4()),
                        "table_number": 2,
                        "status": "occupied",
                        "timestamp": "2026-12-12T12:00:00Z",
                    },
                )
                # 2. Spoofed payload with Tenant B id on Tenant A's `kds` channel must be dropped
                await publish_event(
                    redis,
                    kds_channel(tenant_a),
                    {
                        "event": "new_order",
                        "tenant_id": str(tenant_b),
                        "order_id": str(uuid4()),
                        "table_id": str(uuid4()),
                        "table_number": 9,
                        "table_name": "Table 9",
                        "source": "qr",
                        "status": "pending",
                        "items": [],
                        "created_at": "2026-12-12T12:00:00Z",
                    },
                )
                # 3. Unknown event name on Tenant A's `kds` channel must be dropped
                await publish_event(
                    redis,
                    kds_channel(tenant_a),
                    {"event": "rogue_event", "tenant_id": str(tenant_a)},
                )
                # 4. Valid KDS event for Tenant A must be delivered
                await publish_event(
                    redis,
                    kds_channel(tenant_a),
                    {
                        "event": "order_ready",
                        "tenant_id": str(tenant_a),
                        "order_id": str(uuid4()),
                        "table_id": str(uuid4()),
                        "table_number": 5,
                        "table_name": "Table 5",
                        "status": "ready",
                        "timestamp": "2026-12-12T12:00:01Z",
                    },
                )
                await asyncio.sleep(0.05)

            assert client.portal is not None
            client.portal.call(_publish_mixed)

            events = _receive_events_until_pong(ws_mgr_kds_only)
            assert [ev["event"] for ev in events] == ["order_ready"]
            assert events[0]["tenant_id"] == str(tenant_a)


def test_ws_disconnect_unsubscribes_idle_redis_channels() -> None:
    config_mod, main_mod = _load_realtime_gateway()
    settings = config_mod.RealtimeGatewaySettings(
        jwt_secret_key=TEST_JWT_SECRET,
        ws_pubsub_poll_timeout_seconds=0.01,
    )
    redis = FakePubSubRedis(healthy=True)
    app = main_mod.create_app(settings, redis_client=redis)

    tenant_a = uuid4()
    tok_chef = _make_ws_token(tenant_id=tenant_a, role="chef")

    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={tok_chef}&channels=kds") as ws:
            assert ws.receive_json()["type"] == "connected"
            assert app.state.hub.active_connection_count == 1
            assert app.state.hub.subscribed_channels == {kds_channel(tenant_a)}

        assert client.portal is not None
        client.portal.call(asyncio.sleep, 0.05)
        assert app.state.hub.active_connection_count == 0
        assert app.state.hub.active_room_count == 0
        assert app.state.hub.subscribed_channels == set()


def test_ws_malformed_redis_json_and_client_frames_are_resilient() -> None:
    config_mod, main_mod = _load_realtime_gateway()
    settings = config_mod.RealtimeGatewaySettings(
        jwt_secret_key=TEST_JWT_SECRET,
        ws_pubsub_poll_timeout_seconds=0.01,
    )
    redis = FakePubSubRedis(healthy=True)
    app = main_mod.create_app(settings, redis_client=redis)

    tenant_a = uuid4()
    tok_chef = _make_ws_token(tenant_id=tenant_a, role="chef")

    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={tok_chef}&channels=kds") as ws:
            assert ws.receive_json()["type"] == "connected"
            ws.send_text("{not-valid-json")
            ws.send_json({"type": "unknown"})

            async def _publish_bad_then_good() -> None:
                await redis.publish(kds_channel(tenant_a), "not-json")
                await redis.publish(kds_channel(tenant_a), "[1, 2, 3]")
                await publish_event(
                    redis,
                    kds_channel(tenant_a),
                    {
                        "event": "order_cancelled",
                        "tenant_id": str(tenant_a),
                        "order_id": str(uuid4()),
                        "table_id": str(uuid4()),
                        "table_number": 3,
                        "reason": "Kitchen 86",
                        "timestamp": "2026-12-12T12:05:00Z",
                    },
                )
                await asyncio.sleep(0.05)

            assert client.portal is not None
            client.portal.call(_publish_bad_then_good)

            events = _receive_events_until_pong(ws)
            assert [ev["event"] for ev in events] == ["order_cancelled"]


def test_ws_wait_seconds_pubsub_double_compatibility() -> None:
    config_mod, main_mod = _load_realtime_gateway()
    settings = config_mod.RealtimeGatewaySettings(
        jwt_secret_key=TEST_JWT_SECRET,
        ws_pubsub_poll_timeout_seconds=0.01,
    )
    redis = FakePubSubRedis(healthy=True, use_wait_seconds=True)
    app = main_mod.create_app(settings, redis_client=redis)

    tenant_a = uuid4()
    tok_chef = _make_ws_token(tenant_id=tenant_a, role="chef")

    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={tok_chef}&channels=kds") as ws:
            assert ws.receive_json()["type"] == "connected"

            async def _publish() -> None:
                await publish_event(
                    redis,
                    kds_channel(tenant_a),
                    _canonical_events(tenant_a)[0][1],
                )
                await asyncio.sleep(0.05)

            assert client.portal is not None
            client.portal.call(_publish)

            events = _receive_events_until_pong(ws)
            assert [ev["event"] for ev in events] == ["new_order"]


def test_ws_idle_timeout_closes_with_1000() -> None:
    config_mod, main_mod = _load_realtime_gateway()
    settings = config_mod.RealtimeGatewaySettings(
        jwt_secret_key=TEST_JWT_SECRET,
        ws_idle_timeout_seconds=0.15,
    )
    redis = FakePubSubRedis(healthy=True)
    app = main_mod.create_app(settings, redis_client=redis)

    tok = _make_ws_token(tenant_id=uuid4(), role="waiter")
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect(f"/ws?token={tok}&channels=tables") as ws:
                assert ws.receive_json()["type"] == "connected"
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    ws.receive_json()
        assert exc.value.code == 1000
        assert app.state.hub.active_connection_count == 0


def test_ws_healthz_and_readyz() -> None:
    config_mod, main_mod = _load_realtime_gateway()
    settings = config_mod.RealtimeGatewaySettings(jwt_secret_key=TEST_JWT_SECRET)

    healthy_app = main_mod.create_app(settings, redis_client=FakePubSubRedis(healthy=True))
    with TestClient(healthy_app) as client:
        res_h = client.get("/ws/healthz")
        assert res_h.status_code == 200
        assert res_h.json() == {"status": "ok", "service": "realtime-gateway"}

        res_r = client.get("/ws/readyz")
        assert res_r.status_code == 200
        assert res_r.json() == {
            "status": "ok",
            "service": "realtime-gateway",
            "checks": {"redis": True},
        }

    unhealthy_app = main_mod.create_app(settings, redis_client=FakePubSubRedis(healthy=False))
    with TestClient(unhealthy_app) as client:
        res_down = client.get("/ws/readyz")
        assert res_down.status_code == 503
        assert res_down.json()["checks"] == {"redis": False}
