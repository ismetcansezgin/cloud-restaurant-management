"""Offline unit tests for Day 09 multi-tenant WebSocket isolation (`FR-3`, `FR-5`, `NFR-1`)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import jwt
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from tests.conftest import TEST_JWT_SECRET, InMemoryRedis
from tests.integration.test_concurrent_stock_and_rls import load_service_modules
from tests.integration.test_ws_tenant_isolation import (
    CANONICAL_EVENT_CHANNELS,
    ROLE_ALLOWED_CHANNELS,
    ROLE_ALLOWED_EVENTS,
    build_canonical_event,
    is_event_permitted_for_socket,
    tenant_redis_channels,
)

from shared.redis_client import kds_channel, publish_event, revoked_jti_key, tables_channel


class _InMemoryPubSub:
    """Async Redis Pub/Sub subscription double delivering matching channel messages."""

    def __init__(
        self,
        owner: PubSubFakeRedis,
        *,
        ignore_subscribe_messages: bool = True,
    ) -> None:
        self._owner = owner
        self._ignore_subscribe_messages = ignore_subscribe_messages
        self.channels: set[str] = set()
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def subscribe(self, *channels: str) -> None:
        for ch in channels:
            self.channels.add(ch)
            if not self._ignore_subscribe_messages:
                await self.queue.put({"type": "subscribe", "channel": ch, "data": 1})

    async def unsubscribe(self, *channels: str) -> None:
        targets = channels or tuple(self.channels)
        for ch in targets:
            self.channels.discard(ch)

    async def get_message(
        self,
        *,
        ignore_subscribe_messages: bool | None = None,
        timeout: float | None = None,  # noqa: ASYNC109 - mirrors redis.asyncio PubSub.get_message
        wait_seconds: float = 0.0,
    ) -> dict[str, Any] | None:
        del ignore_subscribe_messages
        effective_wait = timeout if timeout is not None else wait_seconds
        if effective_wait <= 0:
            try:
                return self.queue.get_nowait()
            except asyncio.QueueEmpty:
                return None
        try:
            return await asyncio.wait_for(self.queue.get(), timeout=effective_wait)
        except TimeoutError:
            return None

    async def aclose(self) -> None:
        self._owner._subscribers.discard(self)
        self.channels.clear()


class PubSubFakeRedis(InMemoryRedis):
    """InMemoryRedis extended with async `pubsub()` fan-out for WebSocket isolation tests."""

    def __init__(self, *, healthy: bool = True) -> None:
        super().__init__(healthy=healthy)
        self._subscribers: set[_InMemoryPubSub] = set()

    def pubsub(self, *, ignore_subscribe_messages: bool = True) -> _InMemoryPubSub:
        sub = _InMemoryPubSub(
            self,
            ignore_subscribe_messages=ignore_subscribe_messages,
        )
        self._subscribers.add(sub)
        return sub

    async def publish(self, channel: str, message: str) -> int:
        await super().publish(channel, message)
        delivered = 0
        for sub in list(self._subscribers):
            if channel in sub.channels:
                await sub.queue.put({"type": "message", "channel": channel, "data": str(message)})
                delivered += 1
        return delivered


def _make_ws_jwt(
    *,
    tenant_id: UUID,
    role: str = "waiter",
    jti: str | None = None,
    token_type: str = "access",
    expires_delta: timedelta = timedelta(minutes=15),
    secret: str = TEST_JWT_SECRET,
) -> str:
    now = datetime.now(UTC)
    payload = {
        "sub": str(uuid4()),
        "tenant_id": str(tenant_id),
        "role": role,
        "type": token_type,
        "jti": jti or str(uuid4()),
        "iat": int(now.timestamp()),
        "exp": int((now + expires_delta).timestamp()),
    }
    return jwt.encode(payload, secret, algorithm="HS256")


def test_realtime_gateway_ws_handshake_tenant_binding_auth_and_isolation() -> None:
    cfg_cls, create_ws_app = load_service_modules("realtime-gateway", "RealtimeGatewaySettings")
    settings = cfg_cls(jwt_secret_key=TEST_JWT_SECRET, ws_idle_timeout_seconds=5)
    redis = PubSubFakeRedis(healthy=True)
    redis.store[revoked_jti_key("revoked-jti-1")] = "1"
    app = create_ws_app(settings, redis_client=redis)

    tenant_a = uuid4()
    tenant_b = uuid4()

    token_a_waiter = _make_ws_jwt(tenant_id=tenant_a, role="waiter")
    token_b_waiter = _make_ws_jwt(tenant_id=tenant_b, role="waiter")
    token_a_chef = _make_ws_jwt(tenant_id=tenant_a, role="chef")
    token_revoked = _make_ws_jwt(tenant_id=tenant_a, role="waiter", jti="revoked-jti-1")
    token_expired = _make_ws_jwt(
        tenant_id=tenant_a,
        role="waiter",
        expires_delta=timedelta(minutes=-5),
    )
    token_refresh = _make_ws_jwt(tenant_id=tenant_a, role="waiter", token_type="refresh")
    token_forged = _make_ws_jwt(
        tenant_id=tenant_a,
        role="waiter",
        secret="wrong-unit-test-secret-key-32-bytes",
    )

    with TestClient(app) as client:
        # 1. Missing, forged, expired, refresh-type, and revoked tokens are rejected (4401).
        for bad_url in (
            "/ws",
            f"/ws?token={token_forged}",
            f"/ws?token={token_expired}",
            f"/ws?token={token_refresh}",
            f"/ws?token={token_revoked}",
        ):
            with pytest.raises(WebSocketDisconnect) as exc_auth:
                with client.websocket_connect(bad_url) as ws:
                    ws.receive_json()
            assert exc_auth.value.code == 4401

        # 2. Chef requesting `tables` channel is rejected with 4403.
        with pytest.raises(WebSocketDisconnect) as exc_rbac:
            with client.websocket_connect(f"/ws?token={token_a_chef}&channels=tables") as ws:
                ws.receive_json()
        assert exc_rbac.value.code == 4403

        # 3. Spoofed ?tenant_id query parameter is ignored; JWT tenant_id strictly binds room.
        with client.websocket_connect(
            f"/ws?token={token_a_waiter}&channels=kds,tables&tenant_id={tenant_b}"
        ) as ws_a, client.websocket_connect(
            f"/ws?token={token_b_waiter}&channels=kds,tables&tenant_id={tenant_a}"
        ) as ws_b:
            hello_a = ws_a.receive_json()
            hello_b = ws_b.receive_json()
            assert hello_a == {
                "type": "connected",
                "tenant_id": str(tenant_a),
                "channels": ["kds", "tables"],
            }
            assert hello_b == {
                "type": "connected",
                "tenant_id": str(tenant_b),
                "channels": ["kds", "tables"],
            }

            ws_a.send_json({"type": "ping"})
            ws_b.send_json({"type": "ping"})
            assert ws_a.receive_json()["type"] == "pong"
            assert ws_b.receive_json()["type"] == "pong"

        # 4. Authorization: Bearer header auth works cleanly for chef on `kds`.
        with client.websocket_connect(
            "/ws?channels=kds",
            headers={"Authorization": f"Bearer {token_a_chef}"},
        ) as ws_chef:
            hello_chef = ws_chef.receive_json()
            assert hello_chef == {
                "type": "connected",
                "tenant_id": str(tenant_a),
                "channels": ["kds"],
            }


def test_canonical_event_builders_and_tenant_redis_channels_are_disjoint() -> None:
    tenant_a = uuid4()
    tenant_b = uuid4()

    channels_a = tenant_redis_channels(tenant_a, ["kds", "tables", "kds"])
    channels_b = tenant_redis_channels(tenant_b, ["kds", "tables"])
    assert channels_a == [f"tenant:{tenant_a}:kds", f"tenant:{tenant_a}:tables"]
    assert channels_b == [f"tenant:{tenant_b}:kds", f"tenant:{tenant_b}:tables"]
    assert set(channels_a).isdisjoint(set(channels_b))

    with pytest.raises(ValueError, match="Unsupported WebSocket channel"):
        tenant_redis_channels(tenant_a, ["billing"])

    for event_name in CANONICAL_EVENT_CHANNELS:
        ev_a = build_canonical_event(event_name, tenant_a)
        ev_b = build_canonical_event(event_name, tenant_b)
        assert ev_a["event"] == event_name
        assert ev_a["tenant_id"] == str(tenant_a)
        assert ev_b["tenant_id"] == str(tenant_b)

    sold_out_ev = build_canonical_event("stock_updated", tenant_a, stock_qty=0)
    assert sold_out_ev["is_sold_out"] is True
    in_stock_ev = build_canonical_event("stock_updated", tenant_a, stock_qty=4)
    assert in_stock_ev["is_sold_out"] is False

    with pytest.raises(ValueError, match="Unsupported canonical WebSocket event"):
        build_canonical_event("unknown_event", tenant_a)


def test_is_event_permitted_for_socket_exhaustive_tenant_and_rbac_matrix() -> None:
    tenant_a = uuid4()
    tenant_b = uuid4()

    for role, allowed_channels in ROLE_ALLOWED_CHANNELS.items():
        subscribed = sorted(allowed_channels)
        for event_name, channel_group in CANONICAL_EVENT_CHANNELS.items():
            same_tenant_redis_ch = (
                kds_channel(tenant_a) if channel_group == "kds" else tables_channel(tenant_a)
            )
            other_tenant_redis_ch = (
                kds_channel(tenant_b) if channel_group == "kds" else tables_channel(tenant_b)
            )

            valid_payload = build_canonical_event(event_name, tenant_a)
            expected_allowed = (
                channel_group in allowed_channels and event_name in ROLE_ALLOWED_EVENTS[role]
            )
            assert (
                is_event_permitted_for_socket(
                    tenant_a,
                    role,
                    subscribed,
                    same_tenant_redis_ch,
                    valid_payload,
                )
                is expected_allowed
            )

            # Cross-tenant Redis channel must ALWAYS be denied regardless of payload.
            assert not is_event_permitted_for_socket(
                tenant_a,
                role,
                subscribed,
                other_tenant_redis_ch,
                valid_payload,
            )

            # Payload belonging to Tenant B on Tenant A's channel must ALWAYS be denied.
            spoofed_payload = build_canonical_event(event_name, tenant_b)
            assert not is_event_permitted_for_socket(
                tenant_a,
                role,
                subscribed,
                same_tenant_redis_ch,
                spoofed_payload,
            )

    # Unsubscribed channel on same tenant must be denied even for manager.
    assert not is_event_permitted_for_socket(
        tenant_a,
        "manager",
        ["kds"],
        tables_channel(tenant_a),
        build_canonical_event("table_status_changed", tenant_a),
    )
    # Unknown role / unknown event must fail closed.
    assert not is_event_permitted_for_socket(
        tenant_a,
        "guest",
        ["kds"],
        kds_channel(tenant_a),
        build_canonical_event("new_order", tenant_a),
    )
    assert not is_event_permitted_for_socket(
        tenant_a,
        "manager",
        ["kds"],
        kds_channel(tenant_a),
        {"event": "rogue_event", "tenant_id": str(tenant_a)},
    )


@pytest.mark.asyncio
async def test_multitenant_pubsub_fanout_burst_has_zero_cross_tenant_leaks() -> None:
    redis = PubSubFakeRedis(healthy=True)
    tenant_a = uuid4()
    tenant_b = uuid4()

    sockets: list[tuple[UUID, str, list[str], Any, list[dict[str, Any]]]] = []
    for tenant_id in (tenant_a, tenant_b):
        for role, allowed in ROLE_ALLOWED_CHANNELS.items():
            subscribed = sorted(allowed)
            sub = redis.pubsub(ignore_subscribe_messages=True)
            await sub.subscribe(*tenant_redis_channels(tenant_id, subscribed))
            sockets.append((tenant_id, role, subscribed, sub, []))

    async def _pump_socket(
        socket_tenant_id: UUID,
        role: str,
        subscribed: list[str],
        sub: Any,
        inbox: list[dict[str, Any]],
    ) -> None:
        while True:
            msg = await sub.get_message(wait_seconds=0.05)
            if msg is None:
                return
            payload = json.loads(str(msg["data"]))
            if is_event_permitted_for_socket(
                socket_tenant_id,
                role,
                subscribed,
                str(msg["channel"]),
                payload,
            ):
                inbox.append(payload)

    event_cycle = (
        "new_order",
        "order_ready",
        "order_cancelled",
        "table_status_changed",
        "stock_updated",
    )

    async def _publish_burst(tenant_id: UUID, count: int) -> None:
        for idx in range(count):
            event_name = event_cycle[idx % len(event_cycle)]
            ch_group = CANONICAL_EVENT_CHANNELS[event_name]
            redis_ch = tenant_redis_channels(tenant_id, [ch_group])[0]
            payload = build_canonical_event(event_name, tenant_id, stock_qty=idx % 3)
            await publish_event(redis, redis_ch, payload)

    await asyncio.gather(_publish_burst(tenant_a, 20), _publish_burst(tenant_b, 20))
    await asyncio.gather(
        *[_pump_socket(tid, role, subs, sub, inbox) for tid, role, subs, sub, inbox in sockets]
    )

    expected_per_role = {
        "manager": 20,  # 4 cycles * 5 events
        "waiter": 16,   # 4 cycles * 4 waiter-allowed events
        "chef": 12,     # 4 cycles * 3 KDS events
        "cashier": 8,   # 4 cycles * 2 cashier events
    }

    for tid, role, _, sub, inbox in sockets:
        assert len(inbox) == expected_per_role[role]
        assert all(ev["tenant_id"] == str(tid) for ev in inbox)
        assert all(ev["event"] in ROLE_ALLOWED_EVENTS[role] for ev in inbox)
        await sub.aclose()

    await redis.aclose()
