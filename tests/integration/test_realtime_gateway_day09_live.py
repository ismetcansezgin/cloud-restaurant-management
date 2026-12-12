"""Opt-in live integration tests for Day 09 realtime-gateway WSS & Redis Pub/Sub fan-out.

Requires a running Docker Compose stack (`LIVE_TLS_BASE_URL=https://localhost`) and
reachable Redis (`REDIS_URL=redis://127.0.0.1:6379/0`). Skips cleanly otherwise.
"""

from __future__ import annotations

import asyncio
import json
import os
import ssl
import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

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
    tables_channel,
)


def _strict_tls13_context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    return ctx


def _to_wss_base_url(live_tls_base_url: str) -> str:
    parsed = urlparse(live_tls_base_url)
    if parsed.scheme != "https" or not parsed.netloc:
        pytest.skip(f"LIVE_TLS_BASE_URL must be HTTPS, got {live_tls_base_url!r}")
    return f"wss://{parsed.netloc}"


async def _connect_live_redis() -> Any:
    redis_url = os.getenv("REDIS_URL", "").strip()
    if not redis_url:
        pytest.skip("Set REDIS_URL (e.g. redis://127.0.0.1:6379/0) for live WS fan-out tests.")
    client = create_redis_client(redis_url)
    if not await ping_redis(client):
        await close_redis(client)
        pytest.skip(f"Redis unreachable at {redis_url!r}.")
    return client


async def _login_staff(
    client: httpx.AsyncClient,
    base_url: str,
    *,
    tenant_slug: str,
    email: str,
) -> tuple[str, str]:
    password = os.getenv("SEED_DEFAULT_PASSWORD", "DemoPass123!")
    resp = await client.post(
        f"{base_url}/api/v1/auth/login",
        json={"tenant_slug": tenant_slug, "email": email, "password": password},
    )
    assert resp.status_code == 200, f"Login failed for {email}: {resp.status_code} {resp.text}"
    body = resp.json()
    return str(body["access_token"]), str(body["user"]["tenant_id"])


async def _open_ws(
    wss_base: str,
    *,
    token: str,
    channels: str,
    ssl_ctx: ssl.SSLContext,
    expected_tenant_id: str,
) -> Any:
    ws = await websockets.connect(
        f"{wss_base}/ws?token={token}&channels={channels}",
        ssl=ssl_ctx,
        open_timeout=10,
        ping_interval=None,
    )
    hello = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
    assert hello["type"] == "connected"
    assert hello["tenant_id"] == expected_tenant_id
    return ws


async def _collect_until_count(
    ws: Any,
    *,
    expected_count: int,
    wait_seconds: float = 1.0,
) -> list[dict[str, Any]]:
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


async def _assert_no_events_with_ping(ws: Any, *, silence_window: float = 0.25) -> None:
    unexpected = await _collect_until_count(ws, expected_count=1, wait_seconds=silence_window)
    assert unexpected == [], f"Unexpected WebSocket event received: {unexpected}"
    await ws.send(json.dumps({"type": "ping"}))
    pong = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
    assert pong["type"] == "pong"


def _canonical_event_batch(tenant_id: str) -> list[tuple[str, dict[str, Any]]]:
    ts = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    return [
        (
            kds_channel(tenant_id),
            {
                "event": "new_order",
                "tenant_id": tenant_id,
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
                        "quantity": 1,
                        "notes": None,
                    }
                ],
                "created_at": ts,
            },
        ),
        (
            kds_channel(tenant_id),
            {
                "event": "order_ready",
                "tenant_id": tenant_id,
                "order_id": str(uuid4()),
                "table_id": str(uuid4()),
                "table_number": 5,
                "table_name": "Table 5",
                "status": "ready",
                "timestamp": ts,
            },
        ),
        (
            kds_channel(tenant_id),
            {
                "event": "order_cancelled",
                "tenant_id": tenant_id,
                "order_id": str(uuid4()),
                "table_id": str(uuid4()),
                "table_number": 5,
                "reason": "Day 09 live test",
                "timestamp": ts,
            },
        ),
        (
            tables_channel(tenant_id),
            {
                "event": "table_status_changed",
                "tenant_id": tenant_id,
                "table_id": str(uuid4()),
                "table_number": 5,
                "status": "awaiting_order",
                "timestamp": ts,
            },
        ),
        (
            tables_channel(tenant_id),
            {
                "event": "stock_updated",
                "tenant_id": tenant_id,
                "menu_item_id": str(uuid4()),
                "stock_qty": 0,
                "is_sold_out": True,
                "timestamp": ts,
            },
        ),
    ]


@pytest.mark.asyncio
async def test_live_ws_multitenant_role_fanout_under_1s(
    live_tls_base_url: str,
) -> None:
    wss_base = _to_wss_base_url(live_tls_base_url)
    ssl_ctx = _strict_tls13_context()
    redis_client = await _connect_live_redis()

    try:
        async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
            try:
                health = await client.get(f"{live_tls_base_url}/ws/healthz")
            except httpx.HTTPError as exc:
                pytest.skip(f"Live gateway unreachable at {live_tls_base_url}: {exc}")
            assert health.status_code == 200

            a_mgr_tok, tenant_a_id = await _login_staff(
                client,
                live_tls_base_url,
                tenant_slug="bistro-istanbul",
                email="manager@bistro.local",
            )
            a_waiter_tok, _ = await _login_staff(
                client,
                live_tls_base_url,
                tenant_slug="bistro-istanbul",
                email="waiter@bistro.local",
            )
            a_chef_tok, _ = await _login_staff(
                client,
                live_tls_base_url,
                tenant_slug="bistro-istanbul",
                email="chef@bistro.local",
            )
            a_cashier_tok, _ = await _login_staff(
                client,
                live_tls_base_url,
                tenant_slug="bistro-istanbul",
                email="cashier@bistro.local",
            )
            b_mgr_tok, tenant_b_id = await _login_staff(
                client,
                live_tls_base_url,
                tenant_slug="aegean-kitchen",
                email="manager@aegean.local",
            )
            b_chef_tok, _ = await _login_staff(
                client,
                live_tls_base_url,
                tenant_slug="aegean-kitchen",
                email="chef@aegean.local",
            )

        assert tenant_a_id != tenant_b_id

        ws_a_mgr = await _open_ws(
            wss_base,
            token=a_mgr_tok,
            channels="kds,tables",
            ssl_ctx=ssl_ctx,
            expected_tenant_id=tenant_a_id,
        )
        ws_a_waiter = await _open_ws(
            wss_base,
            token=a_waiter_tok,
            channels="kds,tables",
            ssl_ctx=ssl_ctx,
            expected_tenant_id=tenant_a_id,
        )
        ws_a_chef = await _open_ws(
            wss_base,
            token=a_chef_tok,
            channels="kds",
            ssl_ctx=ssl_ctx,
            expected_tenant_id=tenant_a_id,
        )
        ws_a_cashier = await _open_ws(
            wss_base,
            token=a_cashier_tok,
            channels="kds,tables",
            ssl_ctx=ssl_ctx,
            expected_tenant_id=tenant_a_id,
        )
        ws_b_mgr = await _open_ws(
            wss_base,
            token=b_mgr_tok,
            channels="kds,tables",
            ssl_ctx=ssl_ctx,
            expected_tenant_id=tenant_b_id,
        )
        ws_b_chef = await _open_ws(
            wss_base,
            token=b_chef_tok,
            channels="kds",
            ssl_ctx=ssl_ctx,
            expected_tenant_id=tenant_b_id,
        )

        sockets = (ws_a_mgr, ws_a_waiter, ws_a_chef, ws_a_cashier, ws_b_mgr, ws_b_chef)
        try:
            started = time.perf_counter()
            for channel, payload in _canonical_event_batch(tenant_a_id):
                await publish_event(redis_client, channel, payload)

            mgr_evs, waiter_evs, chef_evs, cashier_evs = await asyncio.gather(
                _collect_until_count(ws_a_mgr, expected_count=5, wait_seconds=1.0),
                _collect_until_count(ws_a_waiter, expected_count=4, wait_seconds=1.0),
                _collect_until_count(ws_a_chef, expected_count=3, wait_seconds=1.0),
                _collect_until_count(ws_a_cashier, expected_count=2, wait_seconds=1.0),
            )
            elapsed = time.perf_counter() - started
            assert elapsed < 1.0, f"Tenant A WS fan-out exceeded 1s NFR-1 budget: {elapsed:.3f}s"

            assert {ev["event"] for ev in mgr_evs} == {
                "new_order",
                "order_ready",
                "order_cancelled",
                "table_status_changed",
                "stock_updated",
            }
            assert {ev["event"] for ev in waiter_evs} == {
                "table_status_changed",
                "stock_updated",
                "order_ready",
                "order_cancelled",
            }
            assert {ev["event"] for ev in chef_evs} == {
                "new_order",
                "order_ready",
                "order_cancelled",
            }
            assert {ev["event"] for ev in cashier_evs} == {
                "table_status_changed",
                "order_ready",
            }

            await asyncio.gather(
                _assert_no_events_with_ping(ws_b_mgr),
                _assert_no_events_with_ping(ws_b_chef),
            )

            # Reverse isolation check: Tenant B event reaches only Tenant B sockets
            started_b = time.perf_counter()
            b_channel, b_payload = _canonical_event_batch(tenant_b_id)[0]
            await publish_event(redis_client, b_channel, b_payload)
            b_mgr_evs, b_chef_evs = await asyncio.gather(
                _collect_until_count(ws_b_mgr, expected_count=1, wait_seconds=1.0),
                _collect_until_count(ws_b_chef, expected_count=1, wait_seconds=1.0),
            )
            assert (time.perf_counter() - started_b) < 1.0
            assert [ev["order_id"] for ev in b_mgr_evs] == [b_payload["order_id"]]
            assert [ev["order_id"] for ev in b_chef_evs] == [b_payload["order_id"]]

            await asyncio.gather(
                _assert_no_events_with_ping(ws_a_mgr),
                _assert_no_events_with_ping(ws_a_waiter),
                _assert_no_events_with_ping(ws_a_chef),
                _assert_no_events_with_ping(ws_a_cashier),
            )
        finally:
            await asyncio.gather(*(ws.close() for ws in sockets))
    finally:
        await close_redis(redis_client)


@pytest.mark.asyncio
async def test_live_ws_logout_revokes_jti_without_affecting_other_tenant(
    live_tls_base_url: str,
) -> None:
    wss_base = _to_wss_base_url(live_tls_base_url)
    ssl_ctx = _strict_tls13_context()

    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        try:
            health = await client.get(f"{live_tls_base_url}/ws/healthz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live gateway unreachable at {live_tls_base_url}: {exc}")
        assert health.status_code == 200

        a_waiter_tok, tenant_a_id = await _login_staff(
            client,
            live_tls_base_url,
            tenant_slug="bistro-istanbul",
            email="waiter@bistro.local",
        )
        b_waiter_tok, tenant_b_id = await _login_staff(
            client,
            live_tls_base_url,
            tenant_slug="aegean-kitchen",
            email="waiter@aegean.local",
        )

        ws_a = await _open_ws(
            wss_base,
            token=a_waiter_tok,
            channels="tables",
            ssl_ctx=ssl_ctx,
            expected_tenant_id=tenant_a_id,
        )
        ws_b = await _open_ws(
            wss_base,
            token=b_waiter_tok,
            channels="tables",
            ssl_ctx=ssl_ctx,
            expected_tenant_id=tenant_b_id,
        )

        try:
            await ws_a.close()
            logout_res = await client.post(
                f"{live_tls_base_url}/api/v1/auth/logout",
                headers={"Authorization": f"Bearer {a_waiter_tok}"},
            )
            assert logout_res.status_code == 204

            with pytest.raises((InvalidStatus, ConnectionClosed)) as revoked_exc:
                async with websockets.connect(
                    f"{wss_base}/ws?token={a_waiter_tok}&channels=tables",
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

            await _assert_no_events_with_ping(ws_b, silence_window=0.1)
        finally:
            await ws_b.close()
