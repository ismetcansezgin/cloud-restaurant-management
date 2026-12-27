"""Day 24 live Redis 7 + Kustomize integration tests for multi-pod realtime-gateway."""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import uuid4

import pytest
import yaml
from httpx import ASGITransport, AsyncClient
from tests.conftest import TEST_JWT_SECRET

from shared.redis_client import (
    claim_jti_revocation,
    close_redis,
    create_redis_client,
    is_jti_revoked,
    kds_channel,
    publish_event,
    revoked_jti_key,
    tables_channel,
)

ROOT_DIR = Path(__file__).resolve().parents[2]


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


def _run_kubectl_kustomize_overlay() -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["kubectl", "kustomize", str(ROOT_DIR / "k8s" / "overlays" / "local")],
        capture_output=True,
        text=True,
        check=False,
    )


class _LiveRecordingWebSocket:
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
        timeout: float = 1.0,  # noqa: ASYNC109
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
async def test_live_redis_three_pod_pubsub_fanout_and_failover_under_1s() -> None:
    redis_url = os.getenv("REDIS_URL", "").strip()
    if not redis_url:
        pytest.skip("Set REDIS_URL to run live multi-pod Redis Pub/Sub tests.")

    _, hub_mod, main_mod = _load_realtime_gateway()
    pod1_redis = create_redis_client(redis_url)
    pod2_redis = create_redis_client(redis_url)
    pod3_redis = create_redis_client(redis_url)
    pub_redis = create_redis_client(redis_url)
    try:
        await pod1_redis.ping()
    except Exception as exc:
        await asyncio.gather(
            close_redis(pod1_redis),
            close_redis(pod2_redis),
            close_redis(pod3_redis),
            close_redis(pub_redis),
        )
        pytest.skip(f"Redis unreachable at {redis_url}: {exc}")

    hub_1 = hub_mod.TenantRoomHub(pod1_redis, poll_timeout=0.02)
    hub_2 = hub_mod.TenantRoomHub(pod2_redis, poll_timeout=0.02)
    hub_3 = hub_mod.TenantRoomHub(pod3_redis, poll_timeout=0.02)

    tenant_a = str(uuid4())
    tenant_b = str(uuid4())
    ws_pod1_a_chef = _LiveRecordingWebSocket()
    ws_pod2_a_waiter = _LiveRecordingWebSocket()
    ws_pod3_a_cashier = _LiveRecordingWebSocket()
    ws_pod2_b_waiter = _LiveRecordingWebSocket()
    ws_pod3_b_chef = _LiveRecordingWebSocket()

    await asyncio.gather(hub_1.start(), hub_2.start(), hub_3.start())
    try:
        await hub_1.register(
            hub_mod.ClientConnection(
                websocket=ws_pod1_a_chef,
                tenant_id=tenant_a,
                user_id="a-chef",
                role="chef",
                channels=frozenset({"kds"}),
            )
        )
        await hub_2.register(
            hub_mod.ClientConnection(
                websocket=ws_pod2_a_waiter,
                tenant_id=tenant_a,
                user_id="a-waiter",
                role="waiter",
                channels=frozenset({"tables", "kds"}),
            )
        )
        await hub_3.register(
            hub_mod.ClientConnection(
                websocket=ws_pod3_a_cashier,
                tenant_id=tenant_a,
                user_id="a-cashier",
                role="cashier",
                channels=frozenset({"tables"}),
            )
        )
        await hub_2.register(
            hub_mod.ClientConnection(
                websocket=ws_pod2_b_waiter,
                tenant_id=tenant_b,
                user_id="b-waiter",
                role="waiter",
                channels=frozenset({"tables", "kds"}),
            )
        )
        await hub_3.register(
            hub_mod.ClientConnection(
                websocket=ws_pod3_b_chef,
                tenant_id=tenant_b,
                user_id="b-chef",
                role="chef",
                channels=frozenset({"kds"}),
            )
        )

        t0 = time.monotonic()
        await publish_event(
            pub_redis,
            kds_channel(tenant_a),
            {
                "event": "order_ready",
                "tenant_id": tenant_a,
                "order_id": str(uuid4()),
                "table_number": 3,
            },
        )
        await asyncio.gather(
            ws_pod1_a_chef.wait_for_event_count(1, timeout=1.0),
            ws_pod2_a_waiter.wait_for_event_count(1, timeout=1.0),
        )
        assert (time.monotonic() - t0) < 1.0

        t1 = time.monotonic()
        await publish_event(
            pub_redis,
            tables_channel(tenant_a),
            {
                "event": "table_status_changed",
                "tenant_id": tenant_a,
                "table_number": 3,
            },
        )
        await asyncio.gather(
            ws_pod2_a_waiter.wait_for_event_count(2, timeout=1.0),
            ws_pod3_a_cashier.wait_for_event_count(1, timeout=1.0),
        )
        assert (time.monotonic() - t1) < 1.0
        assert ws_pod2_b_waiter.events == []
        assert ws_pod3_b_chef.events == []

        # Stop Pod 1 gracefully; sibling Pods 2 & 3 continue receiving events without split-brain.
        closed = await hub_1.stop(close_timeout=1.0, drain_timeout=2.0)
        assert closed == 1
        assert ws_pod1_a_chef.close_calls == [
            (main_mod.WS_CLOSE_GOING_AWAY, "Server shutting down")
        ]

        t2 = time.monotonic()
        await publish_event(
            pub_redis,
            tables_channel(tenant_a),
            {
                "event": "table_status_changed",
                "tenant_id": tenant_a,
                "table_number": 4,
            },
        )
        await asyncio.gather(
            ws_pod2_a_waiter.wait_for_event_count(3, timeout=1.0),
            ws_pod3_a_cashier.wait_for_event_count(2, timeout=1.0),
        )
        assert (time.monotonic() - t2) < 1.0
        assert ws_pod2_a_waiter.events[2]["event"] == "table_status_changed"
        assert ws_pod3_a_cashier.events[1]["event"] == "table_status_changed"
        assert ws_pod2_b_waiter.events == []
        assert ws_pod3_b_chef.events == []
    finally:
        await asyncio.gather(hub_1.stop(), hub_2.stop(), hub_3.stop())
        await asyncio.gather(
            close_redis(pod1_redis),
            close_redis(pod2_redis),
            close_redis(pod3_redis),
            close_redis(pub_redis),
        )


@pytest.mark.asyncio
async def test_live_redis_cross_pod_jti_revocation_and_kustomize_local_overlay() -> None:
    redis_url = os.getenv("REDIS_URL", "").strip()
    if not redis_url:
        pytest.skip("Set REDIS_URL to run live cross-pod JTI revocation test.")

    config_mod, _, main_mod = _load_realtime_gateway()
    r1 = create_redis_client(redis_url)
    r2 = create_redis_client(redis_url)
    try:
        await r1.ping()
    except Exception as exc:
        await asyncio.gather(close_redis(r1), close_redis(r2))
        pytest.skip(f"Redis unreachable at {redis_url}: {exc}")

    jti = f"day24-jti-{uuid4().hex}"
    settings = config_mod.RealtimeGatewaySettings(
        _env_file=None,
        jwt_secret_key=TEST_JWT_SECRET,
    )
    app_1 = main_mod.create_app(settings, redis_client=r1)
    app_2 = main_mod.create_app(settings, redis_client=r2)
    try:
        async with (
            AsyncClient(transport=ASGITransport(app=app_1), base_url="http://ws-1") as c1,
            AsyncClient(transport=ASGITransport(app=app_2), base_url="http://ws-2") as c2,
        ):
            assert (await c1.get("/ws/readyz")).status_code == 200
            assert (await c2.get("/ws/readyz")).status_code == 200

        assert await is_jti_revoked(r2, jti) is False
        assert await claim_jti_revocation(r1, jti, 60) is True
        assert await is_jti_revoked(r2, jti) is True
    finally:
        await r1.delete(revoked_jti_key(jti))
        await asyncio.gather(close_redis(r1), close_redis(r2))

    if shutil.which("kubectl") is None:
        return

    proc = await asyncio.to_thread(_run_kubectl_kustomize_overlay)
    assert proc.returncode == 0, f"kubectl kustomize overlay failed: {proc.stderr}"
    docs = [doc for doc in yaml.safe_load_all(proc.stdout) if doc]
    by_kind_name = {(d["kind"], d["metadata"]["name"]): d for d in docs}

    dep = by_kind_name[("Deployment", "realtime-gateway")]
    assert dep["spec"]["replicas"] == 2
    assert dep["spec"]["strategy"]["rollingUpdate"]["maxUnavailable"] == 0
    assert dep["spec"]["template"]["spec"]["terminationGracePeriodSeconds"] == 45
    assert dep["spec"]["template"]["spec"]["containers"][0]["lifecycle"]["preStop"]["exec"][
        "command"
    ] == ["/bin/sh", "-c", "sleep 5"]

    hpa = by_kind_name[("HorizontalPodAutoscaler", "realtime-gateway-hpa")]
    assert hpa["spec"]["minReplicas"] == 2
    assert hpa["spec"]["maxReplicas"] == 10

    pdb = by_kind_name[("PodDisruptionBudget", "realtime-gateway-pdb")]
    assert pdb["spec"]["minAvailable"] == 1

    ing = by_kind_name[("Ingress", "restaurant-ws-ingress")]
    assert ing["metadata"]["annotations"]["nginx.ingress.kubernetes.io/ssl-protocols"] == "TLSv1.3"
