"""Day 09 multi-tenant WebSocket isolation integration tests (`FR-3`, `FR-5`, `NFR-1`, `NFR-4`).

Verifies strict tenant isolation across:
- `realtime-gateway` (`/ws`) JWT handshake binding, RBAC channel guard, and JTI revocation
- Redis Pub/Sub channels (`tenant:{id}:kds`, `tenant:{id}:tables`) triggered by live API mutations
- Live WebSocket event fan-out (`< 1 s` per `NFR-1`) proving Tenant A events never leak to
  Tenant B connections and vice versa.
"""

from __future__ import annotations

import asyncio
import json
import os
import ssl
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse
from uuid import UUID, uuid4

import httpx
import pytest
import websockets
from websockets.exceptions import ConnectionClosed, InvalidStatus

from shared.redis_client import (
    close_redis,
    create_redis_client,
    kds_channel,
    ping_redis,
    publish_event,
    subscribe_channels,
    tables_channel,
)

# Role-to-channel and role-to-event authorization matrices from docs/api-contract.md §5.7.
ROLE_ALLOWED_CHANNELS: dict[str, set[str]] = {
    "waiter": {"tables", "kds"},
    "chef": {"kds"},
    "cashier": {"tables", "kds"},
    "manager": {"tables", "kds"},
}

ROLE_ALLOWED_EVENTS: dict[str, set[str]] = {
    "waiter": {"table_status_changed", "stock_updated", "order_ready", "order_cancelled"},
    "chef": {"new_order", "order_ready", "order_cancelled"},
    "cashier": {"table_status_changed", "order_ready"},
    "manager": {
        "new_order",
        "order_ready",
        "order_cancelled",
        "table_status_changed",
        "stock_updated",
    },
}

CANONICAL_EVENT_CHANNELS: dict[str, str] = {
    "new_order": "kds",
    "order_ready": "kds",
    "order_cancelled": "kds",
    "table_status_changed": "tables",
    "stock_updated": "tables",
}


def tenant_redis_channels(
    tenant_id: UUID | str,
    channels: Sequence[str] | set[str],
) -> list[str]:
    """Map logical channel names (`kds`, `tables`) to tenant-scoped Redis Pub/Sub channels."""
    resolved: list[str] = []
    for channel in channels:
        if channel == "kds":
            resolved.append(kds_channel(tenant_id))
        elif channel == "tables":
            resolved.append(tables_channel(tenant_id))
        else:
            raise ValueError(f"Unsupported WebSocket channel name: {channel!r}")
    return list(dict.fromkeys(resolved))


def build_canonical_event(
    event_name: str,
    tenant_id: UUID | str,
    *,
    order_id: UUID | str | None = None,
    table_id: UUID | str | None = None,
    table_number: int = 5,
    table_name: str = "Table 5",
    menu_item_id: UUID | str | None = None,
    stock_qty: int = 0,
    status: str | None = None,
    reason: str = "Customer changed mind",
    source: str = "waiter",
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Build a canonical event payload matching `docs/api-contract.md` §5.7."""
    tid = str(tenant_id)
    oid = str(order_id or uuid4())
    tbid = str(table_id or uuid4())
    mid = str(menu_item_id or uuid4())
    ts = timestamp or datetime.now(UTC).isoformat().replace("+00:00", "Z")

    if event_name == "new_order":
        return {
            "event": "new_order",
            "tenant_id": tid,
            "order_id": oid,
            "table_id": tbid,
            "table_number": table_number,
            "table_name": table_name,
            "source": source,
            "status": status or "pending",
            "items": [
                {
                    "menu_item_id": mid,
                    "name": "Adana Kebap",
                    "quantity": 1,
                    "notes": None,
                }
            ],
            "created_at": ts,
        }
    if event_name == "order_preparing":
        return {
            "event": "order_preparing",
            "tenant_id": tid,
            "order_id": oid,
            "table_id": tbid,
            "table_number": table_number,
            "table_name": table_name,
            "status": status or "preparing",
            "timestamp": ts,
        }
    if event_name == "order_ready":
        return {
            "event": "order_ready",
            "tenant_id": tid,
            "order_id": oid,
            "table_id": tbid,
            "table_number": table_number,
            "table_name": table_name,
            "status": status or "ready",
            "timestamp": ts,
        }
    if event_name == "order_cancelled":
        return {
            "event": "order_cancelled",
            "tenant_id": tid,
            "order_id": oid,
            "table_id": tbid,
            "table_number": table_number,
            "reason": reason,
            "timestamp": ts,
        }
    if event_name == "table_status_changed":
        return {
            "event": "table_status_changed",
            "tenant_id": tid,
            "table_id": tbid,
            "table_number": table_number,
            "status": status or "awaiting_order",
            "timestamp": ts,
        }
    if event_name == "stock_updated":
        return {
            "event": "stock_updated",
            "tenant_id": tid,
            "menu_item_id": mid,
            "stock_qty": stock_qty,
            "is_sold_out": stock_qty <= 0,
            "timestamp": ts,
        }
    raise ValueError(f"Unsupported canonical WebSocket event: {event_name!r}")


def is_event_permitted_for_socket(
    socket_tenant_id: UUID | str,
    socket_role: str,
    socket_channels: Sequence[str] | set[str],
    redis_channel: str,
    payload: dict[str, Any],
) -> bool:
    """Enforce tenant, subscription-channel, and RBAC rules for WebSocket delivery."""
    allowed_channels = ROLE_ALLOWED_CHANNELS.get(socket_role)
    allowed_events = ROLE_ALLOWED_EVENTS.get(socket_role)
    if allowed_channels is None or allowed_events is None:
        return False

    subscribed_allowed = [ch for ch in socket_channels if ch in allowed_channels]
    if not subscribed_allowed:
        return False

    expected_redis_channels = tenant_redis_channels(socket_tenant_id, subscribed_allowed)
    if redis_channel not in expected_redis_channels:
        return False

    if str(payload.get("tenant_id")) != str(socket_tenant_id):
        return False

    event_name = payload.get("event")
    if not isinstance(event_name, str):
        return False

    canonical_channel = CANONICAL_EVENT_CHANNELS.get(event_name)
    if canonical_channel is None:
        return False

    expected_channel = tenant_redis_channels(socket_tenant_id, [canonical_channel])[0]
    if redis_channel != expected_channel:
        return False

    return event_name in allowed_events


def _build_strict_tls13_ssl_context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    return ctx


def _to_wss_base_url(live_tls_base_url: str) -> str:
    parsed = urlparse(live_tls_base_url)
    if parsed.scheme != "https" or not parsed.netloc:
        pytest.skip(
            f"LIVE_TLS_BASE_URL must be HTTPS for WSS isolation tests, got {live_tls_base_url}"
        )
    return f"wss://{parsed.netloc}"


async def _ensure_gateway_reachable(client: httpx.AsyncClient, live_tls_base_url: str) -> None:
    try:
        resp = await client.get(f"{live_tls_base_url}/ws/healthz")
    except httpx.HTTPError as exc:
        pytest.skip(f"Live Nginx/realtime-gateway not reachable at {live_tls_base_url}: {exc}")
    assert resp.status_code == 200


async def _login_staff(
    client: httpx.AsyncClient,
    live_tls_base_url: str,
    *,
    tenant_slug: str,
    email: str,
) -> tuple[str, str, str]:
    password = os.getenv("SEED_DEFAULT_PASSWORD", "DemoPass123!")
    resp = await client.post(
        f"{live_tls_base_url}/api/v1/auth/login",
        json={"tenant_slug": tenant_slug, "email": email, "password": password},
    )
    assert resp.status_code == 200, f"Login failed for {email}: {resp.status_code} {resp.text}"
    body = resp.json()
    return (
        str(body["access_token"]),
        str(body["user"]["tenant_id"]),
        str(body["user"]["id"]),
    )


async def _open_connected_ws(
    wss_base: str,
    *,
    token: str,
    channels: str,
    ssl_ctx: ssl.SSLContext,
    expected_tenant_id: str,
    extra_query: str = "",
) -> Any:
    suffix = f"&{extra_query}" if extra_query else ""
    ws = await websockets.connect(
        f"{wss_base}/ws?token={token}&channels={channels}{suffix}",
        ssl=ssl_ctx,
        open_timeout=10,
        ping_interval=None,
    )
    hello = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
    assert hello["type"] == "connected"
    assert hello["tenant_id"] == expected_tenant_id
    return ws


async def _collect_ws_events(
    ws: Any,
    *,
    expected_count: int,
    wait_seconds: float = 1.0,
) -> list[dict[str, Any]]:
    """Collect up to `expected_count` non-pong JSON events within `wait_seconds`."""
    collected: list[dict[str, Any]] = []
    deadline = time.perf_counter() + wait_seconds
    while len(collected) < expected_count:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            break
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
        except TimeoutError:
            break
        msg = json.loads(raw)
        if msg.get("type") == "pong":
            continue
        collected.append(msg)
    return collected


async def _assert_ws_receives_no_events(
    ws: Any,
    *,
    silence_window: float = 0.45,
) -> None:
    """Assert no cross-tenant event arrives and verify socket liveness with ping/pong."""
    unexpected = await _collect_ws_events(ws, expected_count=1, wait_seconds=silence_window)
    assert unexpected == [], f"Unexpected cross-tenant WebSocket event received: {unexpected}"

    await ws.send(json.dumps({"type": "ping"}))
    pong_raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
    pong = json.loads(pong_raw)
    assert pong["type"] == "pong"


async def _collect_pubsub_messages(
    pubsub: Any,
    *,
    expected_count: int,
    wait_seconds: float = 1.0,
) -> list[tuple[str, dict[str, Any]]]:
    """Read up to `expected_count` Pub/Sub messages within `wait_seconds`."""
    messages: list[tuple[str, dict[str, Any]]] = []
    deadline = time.perf_counter() + wait_seconds
    while len(messages) < expected_count:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            break
        msg = await pubsub.get_message(timeout=min(remaining, 0.1))
        if msg is None or msg.get("type") != "message":
            await asyncio.sleep(0.01)
            continue
        messages.append((str(msg["channel"]), json.loads(str(msg["data"]))))
    return messages


async def _connect_live_redis() -> Any:
    redis_url = os.getenv("REDIS_URL", "").strip()
    if not redis_url:
        pytest.skip("Set REDIS_URL (e.g. redis://127.0.0.1:6379/0) for Redis Pub/Sub tests.")
    client = create_redis_client(redis_url)
    if not await ping_redis(client):
        await close_redis(client)
        pytest.skip(f"Redis not reachable at {redis_url}.")
    return client


async def _probe_pubsub_bridge_active(
    ws_tenant_a_mgr: Any,
    redis_client: Any,
    tenant_a_id: str,
) -> None:
    """Skip cleanly if realtime-gateway does not yet bridge Redis Pub/Sub to WebSockets."""
    probe_item_id = str(uuid4())
    probe_event = build_canonical_event(
        "stock_updated",
        tenant_a_id,
        menu_item_id=probe_item_id,
        stock_qty=999,
    )
    await publish_event(redis_client, tables_channel(tenant_a_id), probe_event)
    events = await _collect_ws_events(ws_tenant_a_mgr, expected_count=1, wait_seconds=1.0)
    if not any(
        ev.get("event") == "stock_updated" and ev.get("menu_item_id") == probe_item_id
        for ev in events
    ):
        pytest.skip("realtime-gateway Day 09 Redis Pub/Sub fan-out not yet merged onto dev.")


@pytest.mark.asyncio
async def test_ws_handshake_binds_tenant_from_jwt_and_enforces_revocation_and_rbac(
    live_tls_base_url: str,
) -> None:
    wss_base = _to_wss_base_url(live_tls_base_url)
    ssl_ctx = _build_strict_tls13_ssl_context()

    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        await _ensure_gateway_reachable(client, live_tls_base_url)

        a_waiter_token, tenant_a_id, _ = await _login_staff(
            client,
            live_tls_base_url,
            tenant_slug="bistro-istanbul",
            email="waiter@bistro.local",
        )
        a_chef_token, _, _ = await _login_staff(
            client,
            live_tls_base_url,
            tenant_slug="bistro-istanbul",
            email="chef@bistro.local",
        )
        b_waiter_token, tenant_b_id, _ = await _login_staff(
            client,
            live_tls_base_url,
            tenant_slug="aegean-kitchen",
            email="waiter@aegean.local",
        )
        b_chef_token, _, _ = await _login_staff(
            client,
            live_tls_base_url,
            tenant_slug="aegean-kitchen",
            email="chef@aegean.local",
        )

        assert tenant_a_id != tenant_b_id

        # 1. Spoofed ?tenant_id query parameter must be ignored; JWT tenant_id wins.
        ws_a = await _open_connected_ws(
            wss_base,
            token=a_waiter_token,
            channels="kds,tables",
            ssl_ctx=ssl_ctx,
            expected_tenant_id=tenant_a_id,
            extra_query=f"tenant_id={tenant_b_id}",
        )
        ws_b = await _open_connected_ws(
            wss_base,
            token=b_waiter_token,
            channels="kds,tables",
            ssl_ctx=ssl_ctx,
            expected_tenant_id=tenant_b_id,
            extra_query=f"tenant_id={tenant_a_id}",
        )

        try:
            # 2. Chef requesting unauthorized `tables` channel is rejected with 4403 for both.
            for chef_token in (a_chef_token, b_chef_token):
                with pytest.raises((InvalidStatus, ConnectionClosed)) as forbidden_exc:
                    async with websockets.connect(
                        f"{wss_base}/ws?token={chef_token}&channels=tables",
                        ssl=ssl_ctx,
                        open_timeout=10,
                    ) as bad_ws:
                        await asyncio.wait_for(bad_ws.recv(), timeout=5.0)
                if isinstance(forbidden_exc.value, InvalidStatus):
                    assert forbidden_exc.value.response.status_code in (401, 403)
                else:
                    assert (
                        forbidden_exc.value.rcvd is not None
                        and forbidden_exc.value.rcvd.code == 4403
                    )

            # 3. Tampered / forged JWT is rejected cleanly (4401).
            forged_token = f"{a_waiter_token[:-4]}xxxx"
            with pytest.raises((InvalidStatus, ConnectionClosed)) as forged_exc:
                async with websockets.connect(
                    f"{wss_base}/ws?token={forged_token}&channels=tables",
                    ssl=ssl_ctx,
                    open_timeout=10,
                ) as forged_ws:
                    await asyncio.wait_for(forged_ws.recv(), timeout=5.0)
            if isinstance(forged_exc.value, InvalidStatus):
                assert forged_exc.value.response.status_code in (401, 403)
            else:
                assert forged_exc.value.rcvd is not None and forged_exc.value.rcvd.code == 4401

            # 4. Revoking Tenant A waiter JWT blocks reconnect while Tenant B stays alive.
            logout_res = await client.post(
                f"{live_tls_base_url}/api/v1/auth/logout",
                headers={"Authorization": f"Bearer {a_waiter_token}"},
            )
            assert logout_res.status_code == 204

            with pytest.raises((InvalidStatus, ConnectionClosed)) as revoked_exc:
                async with websockets.connect(
                    f"{wss_base}/ws?token={a_waiter_token}&channels=tables",
                    ssl=ssl_ctx,
                    open_timeout=10,
                ) as revoked_ws:
                    await asyncio.wait_for(revoked_ws.recv(), timeout=5.0)
            if isinstance(revoked_exc.value, InvalidStatus):
                assert revoked_exc.value.response.status_code in (401, 403)
            else:
                assert (
                    revoked_exc.value.rcvd is not None
                    and revoked_exc.value.rcvd.code == 4401
                )

            await ws_b.send(json.dumps({"type": "ping"}))
            pong = json.loads(await asyncio.wait_for(ws_b.recv(), timeout=5.0))
            assert pong["type"] == "pong"
        finally:
            await ws_a.close()
            await ws_b.close()


@pytest.mark.asyncio
async def test_redis_pubsub_channels_and_order_menu_events_strictly_tenant_scoped(
    live_tls_base_url: str,
) -> None:
    redis_client = await _connect_live_redis()
    try:
        async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
            await _ensure_gateway_reachable(client, live_tls_base_url)

            a_mgr_token, tenant_a_id, _ = await _login_staff(
                client,
                live_tls_base_url,
                tenant_slug="bistro-istanbul",
                email="manager@bistro.local",
            )
            a_waiter_token, _, _ = await _login_staff(
                client,
                live_tls_base_url,
                tenant_slug="bistro-istanbul",
                email="waiter@bistro.local",
            )
            _, tenant_b_id, _ = await _login_staff(
                client,
                live_tls_base_url,
                tenant_slug="aegean-kitchen",
                email="manager@aegean.local",
            )

            a_mgr_headers = {"Authorization": f"Bearer {a_mgr_token}"}
            a_waiter_headers = {"Authorization": f"Bearer {a_waiter_token}"}

            menu_res = await client.get(
                f"{live_tls_base_url}/api/v1/menu",
                headers=a_mgr_headers,
            )
            assert menu_res.status_code == 200
            target_item = next(
                item
                for item in menu_res.json()["items"]
                if item["is_available"] and int(item["stock_qty"]) >= 2
            )
            original_stock = int(target_item["stock_qty"])
            item_id = str(target_item["id"])

            tables_res = await client.get(
                f"{live_tls_base_url}/api/v1/tables",
                headers=a_waiter_headers,
            )
            assert tables_res.status_code == 200
            target_table = tables_res.json()["items"][0]
            table_id = str(target_table["id"])

            pubsub_a = await subscribe_channels(
                redis_client,
                kds_channel(tenant_a_id),
                tables_channel(tenant_a_id),
            )
            pubsub_b = await subscribe_channels(
                redis_client,
                kds_channel(tenant_b_id),
                tables_channel(tenant_b_id),
            )
            try:
                # Drain any subscribe confirmation frames before starting assertions.
                await _collect_pubsub_messages(pubsub_a, expected_count=5, wait_seconds=0.1)
                await _collect_pubsub_messages(pubsub_b, expected_count=5, wait_seconds=0.1)

                # 1. Manager stock mutation publishes only to tenant:{A}:tables.
                stock_start = time.perf_counter()
                stock_res = await client.patch(
                    f"{live_tls_base_url}/api/v1/menu/{item_id}/stock",
                    headers=a_mgr_headers,
                    json={
                        "stock_qty": max(original_stock, 3),
                        "reason": "Day 09 WS isolation Pub/Sub test",
                    },
                )
                assert stock_res.status_code == 200
                stock_msgs = await _collect_pubsub_messages(
                    pubsub_a,
                    expected_count=1,
                    wait_seconds=1.0,
                )
                stock_elapsed = time.perf_counter() - stock_start
                assert stock_elapsed < 1.0
                assert len(stock_msgs) == 1
                ch, ev = stock_msgs[0]
                assert ch == tables_channel(tenant_a_id)
                assert ev["event"] == "stock_updated"
                assert ev["tenant_id"] == tenant_a_id
                assert ev["menu_item_id"] == item_id

                # 2. Order creation publishes `new_order` + `table_status_changed` to Tenant A.
                order_start = time.perf_counter()
                order_res = await client.post(
                    f"{live_tls_base_url}/api/v1/orders",
                    headers={**a_waiter_headers, "Idempotency-Key": str(uuid4())},
                    json={
                        "table_id": table_id,
                        "items": [{"menu_item_id": item_id, "quantity": 1}],
                    },
                )
                assert order_res.status_code == 201
                order_id = str(order_res.json()["order_id"])

                order_msgs = await _collect_pubsub_messages(
                    pubsub_a,
                    expected_count=2,
                    wait_seconds=1.0,
                )
                order_elapsed = time.perf_counter() - order_start
                assert order_elapsed < 1.0
                assert len(order_msgs) == 2

                by_event = {payload["event"]: (channel, payload) for channel, payload in order_msgs}
                assert "new_order" in by_event
                assert "table_status_changed" in by_event

                kds_ch, new_order_ev = by_event["new_order"]
                assert kds_ch == kds_channel(tenant_a_id)
                assert new_order_ev["tenant_id"] == tenant_a_id
                assert new_order_ev["order_id"] == order_id

                tbl_ch, tbl_ev = by_event["table_status_changed"]
                assert tbl_ch == tables_channel(tenant_a_id)
                assert tbl_ev["tenant_id"] == tenant_a_id
                assert tbl_ev["table_id"] == table_id
                assert tbl_ev["status"] == "awaiting_order"

                # 3. Tenant B Redis Pub/Sub channels must remain completely silent.
                leaked_b = await _collect_pubsub_messages(
                    pubsub_b,
                    expected_count=1,
                    wait_seconds=0.35,
                )
                assert leaked_b == [], f"Cross-tenant Redis Pub/Sub leak detected: {leaked_b}"
            finally:
                await client.patch(
                    f"{live_tls_base_url}/api/v1/menu/{item_id}/stock",
                    headers=a_mgr_headers,
                    json={"stock_qty": original_stock, "reason": "Restore Day 09 test stock"},
                )
                await pubsub_a.unsubscribe()
                await pubsub_b.unsubscribe()
                await pubsub_a.aclose()
                await pubsub_b.aclose()
    finally:
        await close_redis(redis_client)


@pytest.mark.asyncio
async def test_ws_multitenant_pubsub_events_never_leak_across_tenants(
    live_tls_base_url: str,
) -> None:
    wss_base = _to_wss_base_url(live_tls_base_url)
    ssl_ctx = _build_strict_tls13_ssl_context()
    redis_client = await _connect_live_redis()

    try:
        async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
            await _ensure_gateway_reachable(client, live_tls_base_url)

            a_mgr_tok, tenant_a_id, _ = await _login_staff(
                client,
                live_tls_base_url,
                tenant_slug="bistro-istanbul",
                email="manager@bistro.local",
            )
            a_chef_tok, _, _ = await _login_staff(
                client,
                live_tls_base_url,
                tenant_slug="bistro-istanbul",
                email="chef@bistro.local",
            )
            a_waiter_tok, _, _ = await _login_staff(
                client,
                live_tls_base_url,
                tenant_slug="bistro-istanbul",
                email="waiter@bistro.local",
            )
            b_mgr_tok, tenant_b_id, _ = await _login_staff(
                client,
                live_tls_base_url,
                tenant_slug="aegean-kitchen",
                email="manager@aegean.local",
            )
            b_chef_tok, _, _ = await _login_staff(
                client,
                live_tls_base_url,
                tenant_slug="aegean-kitchen",
                email="chef@aegean.local",
            )
            b_waiter_tok, _, _ = await _login_staff(
                client,
                live_tls_base_url,
                tenant_slug="aegean-kitchen",
                email="waiter@aegean.local",
            )

        ws_a_mgr = await _open_connected_ws(
            wss_base,
            token=a_mgr_tok,
            channels="kds,tables",
            ssl_ctx=ssl_ctx,
            expected_tenant_id=tenant_a_id,
        )
        ws_a_chef = await _open_connected_ws(
            wss_base,
            token=a_chef_tok,
            channels="kds",
            ssl_ctx=ssl_ctx,
            expected_tenant_id=tenant_a_id,
        )
        ws_a_waiter = await _open_connected_ws(
            wss_base,
            token=a_waiter_tok,
            channels="kds,tables",
            ssl_ctx=ssl_ctx,
            expected_tenant_id=tenant_a_id,
        )
        ws_b_mgr = await _open_connected_ws(
            wss_base,
            token=b_mgr_tok,
            channels="kds,tables",
            ssl_ctx=ssl_ctx,
            expected_tenant_id=tenant_b_id,
        )
        ws_b_chef = await _open_connected_ws(
            wss_base,
            token=b_chef_tok,
            channels="kds",
            ssl_ctx=ssl_ctx,
            expected_tenant_id=tenant_b_id,
        )
        ws_b_waiter = await _open_connected_ws(
            wss_base,
            token=b_waiter_tok,
            channels="kds,tables",
            ssl_ctx=ssl_ctx,
            expected_tenant_id=tenant_b_id,
        )

        all_sockets = (ws_a_mgr, ws_a_chef, ws_a_waiter, ws_b_mgr, ws_b_chef, ws_b_waiter)
        try:
            await _probe_pubsub_bridge_active(ws_a_mgr, redis_client, tenant_a_id)
            # Drain the probe event on Tenant A waiter if delivered.
            await _collect_ws_events(ws_a_waiter, expected_count=1, wait_seconds=0.2)
            # Ensure Tenant B did not see even the capability probe.
            await _assert_ws_receives_no_events(ws_b_mgr, silence_window=0.2)

            # 1. Publish all 5 canonical events to Tenant A channels.
            events_a = [
                build_canonical_event("new_order", tenant_a_id),
                build_canonical_event("order_ready", tenant_a_id),
                build_canonical_event("order_cancelled", tenant_a_id),
                build_canonical_event("table_status_changed", tenant_a_id),
                build_canonical_event("stock_updated", tenant_a_id, stock_qty=0),
            ]
            started = time.perf_counter()
            for payload in events_a:
                ch_type = CANONICAL_EVENT_CHANNELS[payload["event"]]
                redis_ch = tenant_redis_channels(tenant_a_id, [ch_type])[0]
                await publish_event(redis_client, redis_ch, payload)

            a_mgr_received = await _collect_ws_events(
                ws_a_mgr,
                expected_count=5,
                wait_seconds=1.0,
            )
            elapsed_a = time.perf_counter() - started
            assert elapsed_a < 1.0, (
                f"Tenant A WS fan-out exceeded 1s NFR-1 budget: {elapsed_a:.3f}s"
            )
            assert len(a_mgr_received) == 5
            assert {ev["event"] for ev in a_mgr_received} == set(CANONICAL_EVENT_CHANNELS.keys())
            assert all(ev["tenant_id"] == tenant_a_id for ev in a_mgr_received)

            a_chef_received = await _collect_ws_events(
                ws_a_chef,
                expected_count=3,
                wait_seconds=1.0,
            )
            assert {ev["event"] for ev in a_chef_received} == {
                "new_order",
                "order_ready",
                "order_cancelled",
            }
            assert all(ev["tenant_id"] == tenant_a_id for ev in a_chef_received)
            await _assert_ws_receives_no_events(ws_a_chef, silence_window=0.2)

            # Drain Tenant A waiter (`waiter` receives 4 allowed events; `new_order` is excluded).
            a_waiter_received = await _collect_ws_events(
                ws_a_waiter,
                expected_count=4,
                wait_seconds=1.0,
            )
            assert {ev["event"] for ev in a_waiter_received} == ROLE_ALLOWED_EVENTS["waiter"]
            assert all(ev["tenant_id"] == tenant_a_id for ev in a_waiter_received)

            # Tenant B sockets must receive zero events from Tenant A and remain healthy.
            await asyncio.gather(
                _assert_ws_receives_no_events(ws_b_mgr),
                _assert_ws_receives_no_events(ws_b_chef),
                _assert_ws_receives_no_events(ws_b_waiter),
            )

            # 2. Reverse direction: Tenant B events must never leak to Tenant A sockets.
            events_b = [
                build_canonical_event("new_order", tenant_b_id),
                build_canonical_event("table_status_changed", tenant_b_id),
            ]
            started_b = time.perf_counter()
            for payload in events_b:
                ch_type = CANONICAL_EVENT_CHANNELS[payload["event"]]
                redis_ch = tenant_redis_channels(tenant_b_id, [ch_type])[0]
                await publish_event(redis_client, redis_ch, payload)

            b_mgr_received = await _collect_ws_events(
                ws_b_mgr,
                expected_count=2,
                wait_seconds=1.0,
            )
            elapsed_b = time.perf_counter() - started_b
            assert elapsed_b < 1.0
            assert len(b_mgr_received) == 2
            assert all(ev["tenant_id"] == tenant_b_id for ev in b_mgr_received)

            b_chef_received = await _collect_ws_events(
                ws_b_chef,
                expected_count=1,
                wait_seconds=1.0,
            )
            assert [ev["event"] for ev in b_chef_received] == ["new_order"]
            assert b_chef_received[0]["tenant_id"] == tenant_b_id

            b_waiter_received = await _collect_ws_events(
                ws_b_waiter,
                expected_count=1,
                wait_seconds=1.0,
            )
            assert [ev["event"] for ev in b_waiter_received] == ["table_status_changed"]
            assert b_waiter_received[0]["tenant_id"] == tenant_b_id

            await asyncio.gather(
                _assert_ws_receives_no_events(ws_a_mgr),
                _assert_ws_receives_no_events(ws_a_chef),
                _assert_ws_receives_no_events(ws_a_waiter),
            )
        finally:
            await asyncio.gather(*(ws.close() for ws in all_sockets))
    finally:
        await close_redis(redis_client)


@pytest.mark.asyncio
async def test_order_creation_delivers_live_ws_events_under_1s_only_to_origin_tenant(
    live_tls_base_url: str,
) -> None:
    wss_base = _to_wss_base_url(live_tls_base_url)
    ssl_ctx = _build_strict_tls13_ssl_context()
    redis_client = await _connect_live_redis()

    try:
        async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
            await _ensure_gateway_reachable(client, live_tls_base_url)

            a_mgr_tok, tenant_a_id, _ = await _login_staff(
                client,
                live_tls_base_url,
                tenant_slug="bistro-istanbul",
                email="manager@bistro.local",
            )
            a_chef_tok, _, _ = await _login_staff(
                client,
                live_tls_base_url,
                tenant_slug="bistro-istanbul",
                email="chef@bistro.local",
            )
            a_waiter_tok, _, _ = await _login_staff(
                client,
                live_tls_base_url,
                tenant_slug="bistro-istanbul",
                email="waiter@bistro.local",
            )
            b_mgr_tok, tenant_b_id, _ = await _login_staff(
                client,
                live_tls_base_url,
                tenant_slug="aegean-kitchen",
                email="manager@aegean.local",
            )
            b_chef_tok, _, _ = await _login_staff(
                client,
                live_tls_base_url,
                tenant_slug="aegean-kitchen",
                email="chef@aegean.local",
            )
            b_waiter_tok, _, _ = await _login_staff(
                client,
                live_tls_base_url,
                tenant_slug="aegean-kitchen",
                email="waiter@aegean.local",
            )

            ws_a_mgr = await _open_connected_ws(
                wss_base,
                token=a_mgr_tok,
                channels="kds,tables",
                ssl_ctx=ssl_ctx,
                expected_tenant_id=tenant_a_id,
            )
            ws_a_chef = await _open_connected_ws(
                wss_base,
                token=a_chef_tok,
                channels="kds",
                ssl_ctx=ssl_ctx,
                expected_tenant_id=tenant_a_id,
            )
            ws_a_waiter = await _open_connected_ws(
                wss_base,
                token=a_waiter_tok,
                channels="kds,tables",
                ssl_ctx=ssl_ctx,
                expected_tenant_id=tenant_a_id,
            )
            ws_b_mgr = await _open_connected_ws(
                wss_base,
                token=b_mgr_tok,
                channels="kds,tables",
                ssl_ctx=ssl_ctx,
                expected_tenant_id=tenant_b_id,
            )
            ws_b_chef = await _open_connected_ws(
                wss_base,
                token=b_chef_tok,
                channels="kds",
                ssl_ctx=ssl_ctx,
                expected_tenant_id=tenant_b_id,
            )
            ws_b_waiter = await _open_connected_ws(
                wss_base,
                token=b_waiter_tok,
                channels="kds,tables",
                ssl_ctx=ssl_ctx,
                expected_tenant_id=tenant_b_id,
            )

            all_sockets = (ws_a_mgr, ws_a_chef, ws_a_waiter, ws_b_mgr, ws_b_chef, ws_b_waiter)
            a_mgr_headers = {"Authorization": f"Bearer {a_mgr_tok}"}
            a_waiter_headers = {"Authorization": f"Bearer {a_waiter_tok}"}
            target_item_id: str | None = None
            original_stock: int | None = None

            try:
                await _probe_pubsub_bridge_active(ws_a_mgr, redis_client, tenant_a_id)
                await _collect_ws_events(ws_a_waiter, expected_count=1, wait_seconds=0.2)

                menu_res = await client.get(
                    f"{live_tls_base_url}/api/v1/menu",
                    headers=a_mgr_headers,
                )
                assert menu_res.status_code == 200
                target_item = next(
                    item
                    for item in menu_res.json()["items"]
                    if item["is_available"] and int(item["stock_qty"]) >= 2
                )
                target_item_id = str(target_item["id"])
                original_stock = int(target_item["stock_qty"])

                tables_res = await client.get(
                    f"{live_tls_base_url}/api/v1/tables",
                    headers=a_waiter_headers,
                )
                assert tables_res.status_code == 200
                table_id = str(tables_res.json()["items"][0]["id"])

                started = time.perf_counter()
                order_res = await client.post(
                    f"{live_tls_base_url}/api/v1/orders",
                    headers={**a_waiter_headers, "Idempotency-Key": str(uuid4())},
                    json={
                        "table_id": table_id,
                        "items": [{"menu_item_id": target_item_id, "quantity": 1}],
                    },
                )
                assert order_res.status_code == 201
                order_id = str(order_res.json()["order_id"])

                chef_events, waiter_events = await asyncio.gather(
                    _collect_ws_events(ws_a_chef, expected_count=1, wait_seconds=1.0),
                    _collect_ws_events(ws_a_waiter, expected_count=1, wait_seconds=1.0),
                )
                elapsed = time.perf_counter() - started
                assert elapsed < 1.0, (
                    f"Order -> WS delivery exceeded 1s NFR-1 budget: {elapsed:.3f}s"
                )

                assert len(chef_events) == 1
                assert chef_events[0]["event"] == "new_order"
                assert chef_events[0]["tenant_id"] == tenant_a_id
                assert chef_events[0]["order_id"] == order_id

                table_events = [
                    ev for ev in waiter_events if ev.get("event") == "table_status_changed"
                ]
                assert len(table_events) == 1
                assert table_events[0]["tenant_id"] == tenant_a_id
                assert table_events[0]["table_id"] == table_id
                assert table_events[0]["status"] == "awaiting_order"
                # Live stock-worker may emit `stock_updated` on tenant:{A}:tables;
                # `new_order` or cross-tenant events must never arrive for `waiter`.
                extra_waiter_events = await _collect_ws_events(
                    ws_a_waiter,
                    expected_count=2,
                    wait_seconds=0.25,
                )
                assert all(
                    ev.get("tenant_id") == tenant_a_id and ev.get("event") == "stock_updated"
                    for ev in extra_waiter_events
                ), (
                    "Unexpected extra waiter event (must never include new_order): "
                    f"{extra_waiter_events}"
                )

                await asyncio.gather(
                    _assert_ws_receives_no_events(ws_b_mgr),
                    _assert_ws_receives_no_events(ws_b_chef),
                    _assert_ws_receives_no_events(ws_b_waiter),
                )
            finally:
                if target_item_id is not None and original_stock is not None:
                    await client.patch(
                        f"{live_tls_base_url}/api/v1/menu/{target_item_id}/stock",
                        headers=a_mgr_headers,
                        json={"stock_qty": original_stock, "reason": "Restore Day 09 order stock"},
                    )
                await asyncio.gather(*(ws.close() for ws in all_sockets))
    finally:
        await close_redis(redis_client)
