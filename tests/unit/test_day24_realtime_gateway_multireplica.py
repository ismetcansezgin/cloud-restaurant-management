"""Day 24 unit tests: horizontal multi-pod realtime-gateway scaling without split-brain."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import uuid4

import pytest
import yaml
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from tests.conftest import TEST_JWT_SECRET

from shared.config import BaseServiceSettings
from shared.models import UserRole
from shared.redis_client import claim_jti_revocation, kds_channel, tables_channel
from shared.security import create_access_token, decode_jwt_token

ROOT_DIR = Path(__file__).resolve().parents[2]
OVERLAY_DIR = ROOT_DIR / "k8s" / "overlays" / "local"
BASE_REALTIME_YAML = ROOT_DIR / "k8s" / "base" / "realtime-gateway.yaml"


def _load_realtime_gateway() -> tuple[ModuleType, ModuleType, ModuleType]:
    service_path = str(ROOT_DIR / "services" / "realtime-gateway")
    for name in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
        sys.modules.pop(name, None)
    sys.path.insert(0, service_path)
    try:
        config_mod = importlib.import_module("app.config")
        hub_mod = importlib.import_module("app.hub")
        main_mod = importlib.import_module("app.main")
        return config_mod, hub_mod, main_mod
    finally:
        if sys.path and sys.path[0] == service_path:
            sys.path.pop(0)


class _BrokerPubSub:
    """In-memory pubsub subscription mimicking redis.asyncio.client.PubSub."""

    def __init__(self, broker: _InMemoryPubSubBroker) -> None:
        self._broker = broker
        self._channels: set[str] = set()
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def subscribe(self, *channels: str) -> None:
        for ch in channels:
            self._channels.add(ch)
            self._broker.subscribe(ch, self)

    async def unsubscribe(self, *channels: str) -> None:
        for ch in channels:
            self._channels.discard(ch)
            self._broker.unsubscribe(ch, self)

    async def get_message(
        self,
        ignore_subscribe_messages: bool = True,
        timeout: float = 0.02,  # noqa: ASYNC109
    ) -> dict[str, Any] | None:
        del ignore_subscribe_messages
        try:
            return await asyncio.wait_for(self._queue.get(), timeout=timeout)
        except TimeoutError:
            return None

    async def aclose(self) -> None:
        for ch in list(self._channels):
            self._broker.unsubscribe(ch, self)
        self._channels.clear()

    def push(self, channel: str, data: str) -> None:
        self._queue.put_nowait({"type": "message", "channel": channel, "data": data})


class _InMemoryPubSubBroker:
    """Shared Redis Pub/Sub + key/value broker modeling a single Redis cluster for N pods."""

    def __init__(self) -> None:
        self._subscribers: dict[str, set[_BrokerPubSub]] = {}
        self.kv: dict[str, str] = {}

    def subscribe(self, channel: str, sub: _BrokerPubSub) -> None:
        self._subscribers.setdefault(channel, set()).add(sub)

    def unsubscribe(self, channel: str, sub: _BrokerPubSub) -> None:
        subs = self._subscribers.get(channel)
        if subs is not None:
            subs.discard(sub)
            if not subs:
                del self._subscribers[channel]

    def publish(self, channel: str, message: str) -> int:
        subs = list(self._subscribers.get(channel, ()))
        for sub in subs:
            sub.push(channel, message)
        return len(subs)

    def subscriber_count(self, channel: str) -> int:
        return len(self._subscribers.get(channel, ()))


class _BrokerRedisClient:
    """Independent per-pod Redis client sharing one `_InMemoryPubSubBroker`."""

    def __init__(self, broker: _InMemoryPubSubBroker) -> None:
        self._broker = broker

    def pubsub(self, ignore_subscribe_messages: bool = True) -> _BrokerPubSub:
        del ignore_subscribe_messages
        return _BrokerPubSub(self._broker)

    async def ping(self) -> bool:
        return True

    async def publish(self, channel: str, message: str) -> int:
        return self._broker.publish(channel, message)

    async def get(self, key: str) -> str | None:
        return self._broker.kv.get(key)

    async def set(
        self,
        key: str,
        value: str,
        ex: int | None = None,
        nx: bool = False,
    ) -> bool:
        del ex
        if nx and key in self._broker.kv:
            return False
        self._broker.kv[key] = str(value)
        return True

    async def exists(self, *keys: str) -> int:
        return sum(1 for key in keys if key in self._broker.kv)

    async def aclose(self) -> None:
        return None


class _RecordingWebSocket:
    """Async WebSocket double recording inbound JSON text frames and close calls."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.close_calls: list[tuple[int, str]] = []
        self._event_ready = asyncio.Event()

    async def send_text(self, text_frame: str) -> None:
        self.events.append(json.loads(text_frame))
        self._event_ready.set()

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.close_calls.append((code, reason))

    async def wait_for_event_count(
        self,
        expected: int,
        *,
        timeout: float = 1.5,  # noqa: ASYNC109
    ) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while len(self.events) < expected:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise AssertionError(
                    f"Timed out waiting for {expected} events; got {len(self.events)}: "
                    f"{self.events}"
                )
            self._event_ready.clear()
            try:
                await asyncio.wait_for(self._event_ready.wait(), timeout=remaining)
            except TimeoutError:
                pass


@pytest.mark.asyncio
async def test_three_realtime_gateway_pods_fan_out_events_without_split_brain() -> None:
    _, hub_mod, _ = _load_realtime_gateway()
    broker = _InMemoryPubSubBroker()

    hub_1 = hub_mod.TenantRoomHub(_BrokerRedisClient(broker), poll_timeout=0.01)
    hub_2 = hub_mod.TenantRoomHub(_BrokerRedisClient(broker), poll_timeout=0.01)
    hub_3 = hub_mod.TenantRoomHub(_BrokerRedisClient(broker), poll_timeout=0.01)
    pub_redis = _BrokerRedisClient(broker)

    bistro = str(uuid4())
    aegean = str(uuid4())

    pod1_bistro_chef = _RecordingWebSocket()
    pod2_bistro_waiter = _RecordingWebSocket()
    pod3_bistro_cashier = _RecordingWebSocket()
    pod2_aegean_waiter = _RecordingWebSocket()
    pod3_aegean_chef = _RecordingWebSocket()

    await asyncio.gather(hub_1.start(), hub_2.start(), hub_3.start())
    try:
        await hub_1.register(
            hub_mod.ClientConnection(
                websocket=pod1_bistro_chef,
                tenant_id=bistro,
                user_id="b-chef",
                role="chef",
                channels=frozenset({"kds"}),
            )
        )
        await hub_2.register(
            hub_mod.ClientConnection(
                websocket=pod2_bistro_waiter,
                tenant_id=bistro,
                user_id="b-waiter",
                role="waiter",
                channels=frozenset({"tables", "kds"}),
            )
        )
        await hub_3.register(
            hub_mod.ClientConnection(
                websocket=pod3_bistro_cashier,
                tenant_id=bistro,
                user_id="b-cashier",
                role="cashier",
                channels=frozenset({"tables", "kds"}),
            )
        )
        await hub_2.register(
            hub_mod.ClientConnection(
                websocket=pod2_aegean_waiter,
                tenant_id=aegean,
                user_id="a-waiter",
                role="waiter",
                channels=frozenset({"tables", "kds"}),
            )
        )
        await hub_3.register(
            hub_mod.ClientConnection(
                websocket=pod3_aegean_chef,
                tenant_id=aegean,
                user_id="a-chef",
                role="chef",
                channels=frozenset({"kds"}),
            )
        )

        assert broker.subscriber_count(kds_channel(bistro)) == 3
        assert broker.subscriber_count(tables_channel(bistro)) == 2

        new_order_payload = {
            "event": "new_order",
            "tenant_id": bistro,
            "order_id": str(uuid4()),
            "table_number": 5,
            "items": [{"name": "Adana Kebap", "quantity": 1}],
        }
        assert await pub_redis.publish(kds_channel(bistro), json.dumps(new_order_payload)) == 3

        await pod1_bistro_chef.wait_for_event_count(1)
        assert pod1_bistro_chef.events[0]["event"] == "new_order"

        # order_ready on `kds` reaches chef (Pod 1), waiter (Pod 2), and cashier (Pod 3).
        order_ready_payload = {"event": "order_ready", "tenant_id": bistro, "table_number": 5}
        assert await pub_redis.publish(kds_channel(bistro), json.dumps(order_ready_payload)) == 3

        table_events = (
            {"event": "table_status_changed", "tenant_id": bistro, "table_number": 5},
            {"event": "stock_updated", "tenant_id": bistro, "stock_qty": 3},
        )
        for evt in table_events:
            assert await pub_redis.publish(tables_channel(bistro), json.dumps(evt)) == 2

        await asyncio.gather(
            pod1_bistro_chef.wait_for_event_count(2),
            pod2_bistro_waiter.wait_for_event_count(3),
            pod3_bistro_cashier.wait_for_event_count(2),
        )
        assert [e["event"] for e in pod1_bistro_chef.events] == ["new_order", "order_ready"]
        assert [e["event"] for e in pod2_bistro_waiter.events] == [
            "order_ready",
            "table_status_changed",
            "stock_updated",
        ]
        # Cashier receives order_ready + table_status_changed, never stock_updated.
        assert [e["event"] for e in pod3_bistro_cashier.events] == [
            "order_ready",
            "table_status_changed",
        ]
        # Aegean pods never receive Bistro events.
        assert pod2_aegean_waiter.events == []
        assert pod3_aegean_chef.events == []
    finally:
        await asyncio.gather(hub_1.stop(), hub_2.stop(), hub_3.stop())


@pytest.mark.asyncio
async def test_draining_one_pod_preserves_pubsub_delivery_on_sibling_pods_and_reconnect() -> None:
    _, hub_mod, main_mod = _load_realtime_gateway()
    broker = _InMemoryPubSubBroker()

    hub_1 = hub_mod.TenantRoomHub(_BrokerRedisClient(broker), poll_timeout=0.01)
    hub_2 = hub_mod.TenantRoomHub(_BrokerRedisClient(broker), poll_timeout=0.01)
    pub_redis = _BrokerRedisClient(broker)
    bistro = str(uuid4())

    ws_pod1 = _RecordingWebSocket()
    ws_pod2 = _RecordingWebSocket()
    ws_reconnected = _RecordingWebSocket()

    await asyncio.gather(hub_1.start(), hub_2.start())
    try:
        await hub_1.register(
            hub_mod.ClientConnection(
                websocket=ws_pod1,
                tenant_id=bistro,
                user_id="waiter-1",
                role="waiter",
                channels=frozenset({"tables"}),
            )
        )
        await hub_2.register(
            hub_mod.ClientConnection(
                websocket=ws_pod2,
                tenant_id=bistro,
                user_id="waiter-2",
                role="waiter",
                channels=frozenset({"tables"}),
            )
        )
        assert broker.subscriber_count(tables_channel(bistro)) == 2

        closed = await hub_1.stop(close_timeout=0.5, drain_timeout=1.0)
        assert closed == 1
        assert ws_pod1.close_calls == [(main_mod.WS_CLOSE_GOING_AWAY, "Server shutting down")]
        assert ws_pod1.events[0]["type"] == "server_shutdown"
        assert broker.subscriber_count(tables_channel(bistro)) == 1

        # Sibling pod 2 continues receiving events with zero interruption.
        assert (
            await pub_redis.publish(
                tables_channel(bistro),
                json.dumps({"event": "table_status_changed", "tenant_id": bistro}),
            )
            == 1
        )
        await ws_pod2.wait_for_event_count(1)
        assert ws_pod2.events[0]["event"] == "table_status_changed"

        # Displaced client reconnects onto Pod 2; both receive subsequent events.
        await hub_2.register(
            hub_mod.ClientConnection(
                websocket=ws_reconnected,
                tenant_id=bistro,
                user_id="waiter-1",
                role="waiter",
                channels=frozenset({"tables"}),
            )
        )
        assert (
            await pub_redis.publish(
                tables_channel(bistro),
                json.dumps({"event": "stock_updated", "tenant_id": bistro, "stock_qty": 4}),
            )
            == 1
        )
        await asyncio.gather(
            ws_pod2.wait_for_event_count(2),
            ws_reconnected.wait_for_event_count(1),
        )
        assert ws_pod2.events[1]["event"] == "stock_updated"
        assert ws_reconnected.events[0]["event"] == "stock_updated"
    finally:
        await hub_1.stop()
        await hub_2.stop()


@pytest.mark.asyncio
async def test_shared_redis_jti_revocation_enforced_across_realtime_gateway_pods() -> None:
    config_mod, _, main_mod = _load_realtime_gateway()
    broker = _InMemoryPubSubBroker()
    settings = config_mod.RealtimeGatewaySettings(
        _env_file=None,
        jwt_secret_key=TEST_JWT_SECRET,
        ws_pubsub_poll_timeout_seconds=0.01,
    )
    redis_pod1 = _BrokerRedisClient(broker)
    redis_pod2 = _BrokerRedisClient(broker)
    pod_1 = main_mod.create_app(settings, redis_client=redis_pod1)
    pod_2 = main_mod.create_app(settings, redis_client=redis_pod2)

    jwt_settings = BaseServiceSettings(_env_file=None, jwt_secret_key=TEST_JWT_SECRET)
    token = create_access_token(
        user_id=uuid4(),
        tenant_id=uuid4(),
        role=UserRole.WAITER,
        settings=jwt_settings,
    )
    jti = decode_jwt_token(token, expected_type="access", settings=jwt_settings).jti

    with TestClient(pod_1) as c1, TestClient(pod_2) as c2:
        with c1.websocket_connect(f"/ws?token={token}&channels=tables") as ws1:
            hello = ws1.receive_json()
            assert hello["type"] == "connected"

            # Revoke via Pod 2's Redis client (simulating auth-service logout on another replica).
            assert await claim_jti_revocation(redis_pod2, jti, 300) is True

            # New connection to Pod 2 with the revoked token is rejected immediately with 4401.
            with pytest.raises(WebSocketDisconnect) as exc_new:
                with c2.websocket_connect(f"/ws?token={token}&channels=tables") as ws2:
                    ws2.receive_json()
            assert exc_new.value.code == 4401

            # Active connection on Pod 1 is closed with 4401 upon session revalidation ping.
            ws1.send_json({"type": "ping"})
            with pytest.raises(WebSocketDisconnect) as exc_active:
                ws1.receive_json()
            assert exc_active.value.code == 4401


def test_k8s_local_overlay_configures_stateless_multireplica_realtime_gateway() -> None:
    patch_docs = [
        doc
        for doc in yaml.safe_load_all(
            (OVERLAY_DIR / "patches" / "rolling-update-and-replicas.yaml").read_text(
                encoding="utf-8"
            )
        )
        if doc
    ]
    rt_patch = next(d for d in patch_docs if d["metadata"]["name"] == "realtime-gateway")
    assert rt_patch["spec"]["replicas"] >= 2
    assert rt_patch["spec"]["strategy"]["type"] == "RollingUpdate"
    assert rt_patch["spec"]["strategy"]["rollingUpdate"]["maxUnavailable"] == 0
    assert rt_patch["spec"]["strategy"]["rollingUpdate"]["maxSurge"] == 1

    hpa_docs = [
        doc
        for doc in yaml.safe_load_all((OVERLAY_DIR / "hpa.yaml").read_text(encoding="utf-8"))
        if doc
    ]
    rt_hpa = next(d for d in hpa_docs if d["metadata"]["name"] == "realtime-gateway-hpa")
    assert rt_hpa["spec"]["minReplicas"] == 2
    assert rt_hpa["spec"]["maxReplicas"] == 10
    assert rt_hpa["spec"]["metrics"][0]["resource"]["target"]["averageUtilization"] == 70

    pdb_docs = [
        doc
        for doc in yaml.safe_load_all((OVERLAY_DIR / "pdb.yaml").read_text(encoding="utf-8"))
        if doc
    ]
    rt_pdb = next(d for d in pdb_docs if d["metadata"]["name"] == "realtime-gateway-pdb")
    assert rt_pdb["spec"]["minAvailable"] == 1

    ingress_docs = [
        doc
        for doc in yaml.safe_load_all((OVERLAY_DIR / "ingress.yaml").read_text(encoding="utf-8"))
        if doc
    ]
    ws_ing = next(d for d in ingress_docs if d["metadata"]["name"] == "restaurant-ws-ingress")
    annotations = ws_ing["metadata"]["annotations"]
    assert annotations["nginx.ingress.kubernetes.io/ssl-protocols"] == "TLSv1.3"
    assert annotations["nginx.ingress.kubernetes.io/proxy-buffering"] == "off"
    assert not any("affinity" in key.lower() for key in annotations)

    base_docs = [
        doc
        for doc in yaml.safe_load_all(BASE_REALTIME_YAML.read_text(encoding="utf-8"))
        if doc
    ]
    base_dep = next(d for d in base_docs if d.get("kind") == "Deployment")
    env_names = {entry["name"] for entry in base_dep["spec"]["template"]["spec"]["containers"][0]["env"]}  # noqa: E501
    assert "DATABASE_URL" not in env_names
    assert "DATABASE_ADMIN_URL" not in env_names
