"""Unit tests for Day 17 WebSocket payload optimization, single-pass fan-out, and KDS latency."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import jwt
import pytest
from fastapi.testclient import TestClient
from tests.conftest import TEST_JWT_SECRET
from tests.unit.test_realtime_gateway_day09 import FakePubSubRedis

from shared.redis_client import _dumps, kds_channel, publish_event

ROOT_DIR = Path(__file__).resolve().parents[2]


def _load_realtime_gateway() -> tuple[Any, Any, Any]:
    service_path = ROOT_DIR / "services" / "realtime-gateway"
    for name in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
        sys.modules.pop(name, None)
    sys.path.insert(0, str(service_path))
    try:
        config_mod = importlib.import_module("app.config")
        hub_mod = importlib.import_module("app.hub")
        main_mod = importlib.import_module("app.main")
        return config_mod, hub_mod, main_mod
    finally:
        if sys.path and sys.path[0] == str(service_path):
            sys.path.pop(0)


def _make_jwt(*, tenant_id: UUID, role: str = "chef") -> str:
    now = datetime.now(UTC)
    payload = {
        "sub": str(uuid4()),
        "tenant_id": str(tenant_id),
        "role": role,
        "type": "access",
        "jti": str(uuid4()),
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=15)).timestamp()),
    }
    return jwt.encode(payload, TEST_JWT_SECRET, algorithm="HS256")


def test_compact_ws_payload_and_json_dumps_shrink_turkish_new_order_frames() -> None:
    _, hub_mod, _ = _load_realtime_gateway()
    tenant_id = str(uuid4())
    order_id = str(uuid4())
    table_id = str(uuid4())

    sample_3_items = {
        "event": "new_order",
        "tenant_id": tenant_id,
        "order_id": order_id,
        "table_id": table_id,
        "table_number": 5,
        "table_name": "Table 5",
        "source": "waiter",
        "status": "pending",
        "items": [
            {
                "menu_item_id": str(uuid4()),
                "name": "Mercimek Çorbası",
                "quantity": 2,
                "notes": None,
            },
            {
                "menu_item_id": str(uuid4()),
                "name": "Fıstıklı Künefe",
                "quantity": 1,
                "notes": "   ",
            },
            {
                "menu_item_id": str(uuid4()),
                "name": "Adana Kebap",
                "quantity": 2,
                "notes": "Az acılı, soğansız",
            },
        ],
        "created_at": "2026-12-19T18:00:00Z",
    }

    baseline_bytes = len(json.dumps(sample_3_items).encode("utf-8"))
    compacted_payload = hub_mod.compact_ws_payload(sample_3_items)
    compact_text = hub_mod.compact_json_dumps(compacted_payload)
    compact_bytes = len(compact_text.encode("utf-8"))

    # Optional null / whitespace-only notes are stripped; real Turkish note is preserved verbatim.
    assert "notes" not in compacted_payload["items"][0]
    assert "notes" not in compacted_payload["items"][1]
    assert compacted_payload["items"][2]["notes"] == "Az acılı, soğansız"
    assert "\\u" not in compact_text
    assert "Az acılı, soğansız" in compact_text
    assert "Mercimek Çorbası" in compact_text
    assert '"notes":null' not in compact_text

    # Meaningful >= 15% wire-byte reduction over default json.dumps
    savings_ratio = (baseline_bytes - compact_bytes) / baseline_bytes
    assert savings_ratio >= 0.15, (
        f"Expected >=15% savings, got {savings_ratio:.1%} ({baseline_bytes} -> {compact_bytes})"
    )

    # Strict byte budgets for canonical realtime event payloads
    one_item = {**sample_3_items, "items": [sample_3_items["items"][0]]}
    one_item_bytes = len(
        hub_mod.compact_json_dumps(hub_mod.compact_ws_payload(one_item)).encode("utf-8")
    )
    five_items = {
        **sample_3_items,
        "items": [
            {
                "menu_item_id": str(uuid4()),
                "name": f"Ürün {i}",
                "quantity": 1,
                "notes": None,
            }
            for i in range(5)
        ],
    }
    five_items_bytes = len(
        hub_mod.compact_json_dumps(hub_mod.compact_ws_payload(five_items)).encode("utf-8")
    )
    order_ready = {
        "event": "order_ready",
        "tenant_id": tenant_id,
        "order_id": order_id,
        "table_id": table_id,
        "table_number": 5,
        "table_name": "Table 5",
        "status": "ready",
        "timestamp": "2026-12-19T18:01:00Z",
    }
    order_ready_bytes = len(hub_mod.compact_json_dumps(order_ready).encode("utf-8"))
    table_changed = {
        "event": "table_status_changed",
        "tenant_id": tenant_id,
        "table_id": table_id,
        "table_number": 5,
        "status": "awaiting_order",
        "timestamp": "2026-12-19T18:00:01Z",
    }
    table_changed_bytes = len(hub_mod.compact_json_dumps(table_changed).encode("utf-8"))

    assert one_item_bytes < 400
    assert five_items_bytes < 850
    assert order_ready_bytes < 280
    assert table_changed_bytes < 220

    # Redis Pub/Sub shared serializer also omits whitespace and preserves raw UTF-8 Turkish text
    redis_text = _dumps({"name": "Şalgam", "note": "Soğuk"})
    assert redis_text == '{"name":"Şalgam","note":"Soğuk"}'


def test_hub_broadcast_serializes_once_and_emits_compact_raw_ws_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_mod, hub_mod, main_mod = _load_realtime_gateway()
    settings = config_mod.RealtimeGatewaySettings(
        jwt_secret_key=TEST_JWT_SECRET,
        ws_pubsub_poll_timeout_seconds=0.01,
    )
    redis = FakePubSubRedis()
    app = main_mod.create_app(settings, redis_client=redis)

    serialize_calls = 0
    real_dumps = hub_mod.compact_json_dumps

    def _counting_dumps(payload: dict[str, Any]) -> str:
        nonlocal serialize_calls
        if payload.get("event") == "new_order":
            serialize_calls += 1
        return real_dumps(payload)

    monkeypatch.setattr(hub_mod, "compact_json_dumps", _counting_dumps)

    tenant_a = uuid4()
    chef_tok = _make_jwt(tenant_id=tenant_a, role="chef")
    mgr_tok = _make_jwt(tenant_id=tenant_a, role="manager")

    new_order_event = {
        "event": "new_order",
        "tenant_id": str(tenant_a),
        "order_id": str(uuid4()),
        "table_id": str(uuid4()),
        "table_number": 3,
        "table_name": "Table 3",
        "source": "qr",
        "status": "pending",
        "items": [
            {"menu_item_id": str(uuid4()), "name": "Ayran", "quantity": 1, "notes": None},
            {"menu_item_id": str(uuid4()), "name": "Künefe", "quantity": 1, "notes": "Sıcak"},
        ],
        "created_at": "2026-12-19T18:10:00Z",
    }

    with TestClient(app) as client:
        with (
            client.websocket_connect(f"/ws?token={chef_tok}&channels=kds") as ws_chef1,
            client.websocket_connect(f"/ws?token={chef_tok}&channels=kds") as ws_chef2,
            client.websocket_connect(f"/ws?token={mgr_tok}&channels=kds") as ws_mgr,
        ):
            for sock in (ws_chef1, ws_chef2, ws_mgr):
                assert sock.receive_json()["type"] == "connected"

            async def _publish() -> None:
                await publish_event(redis, kds_channel(tenant_a), new_order_event)
                await asyncio.sleep(0.05)

            assert client.portal is not None
            client.portal.call(_publish)

            for sock in (ws_chef1, ws_chef2, ws_mgr):
                raw_frame = sock.receive_text()
                assert '"event":"new_order"' in raw_frame
                assert '"notes":null' not in raw_frame
                assert '"notes":"Sıcak"' in raw_frame
                assert "\\u" not in raw_frame
                parsed = json.loads(raw_frame)
                assert "notes" not in parsed["items"][0]
                assert parsed["items"][1]["notes"] == "Sıcak"

    # Exactly 1 JSON serialization shared across all 3 recipients!
    assert serialize_calls == 1


def test_frontend_kds_latency_and_fifo_contracts_present() -> None:
    kds_hook = (ROOT_DIR / "frontend" / "src" / "hooks" / "useKdsQueue.ts").read_text(
        encoding="utf-8"
    )
    kds_lib = (ROOT_DIR / "frontend" / "src" / "lib" / "kdsTicket.ts").read_text(encoding="utf-8")
    route_views = (ROOT_DIR / "frontend" / "src" / "pages" / "RouteViews.tsx").read_text(
        encoding="utf-8"
    )

    assert "computeKdsDeliveryLatencyMs" in kds_lib
    assert "lastDeliveryLatencyMs" in kds_hook
    assert "Last Alert:" in route_views
    assert "animate-pulse" in route_views or "pulsingOrderIds" in route_views
