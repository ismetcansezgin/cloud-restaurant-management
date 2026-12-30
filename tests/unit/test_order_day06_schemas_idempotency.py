"""Unit tests for Day 06 order-service Pydantic schemas & Idempotency-Key middleware."""

from __future__ import annotations

import importlib
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import ValidationError

from shared.models import OrderSource, OrderStatus, TableStatus

ROOT_DIR = Path(__file__).resolve().parents[2]


class _StubRedis:
    async def ping(self) -> bool:
        return True

    async def aclose(self) -> None:
        return None


def _load_order_modules() -> tuple[ModuleType, ModuleType, ModuleType, ModuleType]:
    service_path = ROOT_DIR / "services" / "order-service"
    for name in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
        sys.modules.pop(name, None)
    sys.path.insert(0, str(service_path))
    try:
        config_mod = importlib.import_module("app.config")
        schemas_mod = importlib.import_module("app.schemas")
        idem_mod = importlib.import_module("app.idempotency")
        main_mod = importlib.import_module("app.main")
        return config_mod, schemas_mod, idem_mod, main_mod
    finally:
        if sys.path and sys.path[0] == str(service_path):
            sys.path.pop(0)


def test_order_input_schemas_validation_and_normalization() -> None:
    _, schemas_mod, _, _ = _load_order_modules()
    table_id = uuid4()
    item_id = uuid4()

    order_in = schemas_mod.OrderCreate(
        table_id=table_id,
        items=[{"menu_item_id": item_id, "quantity": 2, "notes": "  No onions  "}],
    )
    assert order_in.table_id == table_id
    assert order_in.items[0].quantity == 2
    assert order_in.items[0].notes == "No onions"

    # Blank notes collapse cleanly to None
    qr_in = schemas_mod.QrOrderCreate(
        items=[{"menu_item_id": item_id, "quantity": 1, "notes": "   "}],
    )
    assert qr_in.items[0].notes is None

    # Empty items, oversized cart (> 50), quantity < 1, or blank cancel reason fail validation
    with pytest.raises(ValidationError):
        schemas_mod.OrderCreate(table_id=table_id, items=[])

    with pytest.raises(ValidationError):
        schemas_mod.OrderCreate(
            table_id=table_id,
            items=[{"menu_item_id": item_id, "quantity": 1} for _ in range(51)],
        )

    with pytest.raises(ValidationError):
        schemas_mod.OrderItemIn(menu_item_id=item_id, quantity=0)

    with pytest.raises(ValidationError):
        schemas_mod.OrderCancelRequest(reason="   ")

    cancel_ok = schemas_mod.OrderCancelRequest(reason="  Customer changed mind  ")
    assert cancel_ok.reason == "Customer changed mind"


def test_order_output_kds_and_money_formatting_match_contract() -> None:
    config_mod, schemas_mod, _, _ = _load_order_modules()
    settings = config_mod.OrderServiceSettings(jwt_secret_key="unit-test-jwt-secret-key-32-bytes")
    assert settings.order_service_port == 8003
    assert settings.idempotency_ttl_hours == 24
    assert schemas_mod.format_money(Decimal("180")) == "180.00"
    assert schemas_mod.format_money("360.5") == "360.50"

    now = datetime.now(UTC)
    item_id = uuid4()
    order_out = schemas_mod.OrderOut(
        order_id=uuid4(),
        tenant_id=uuid4(),
        table_id=uuid4(),
        table_number=5,
        table_name="Table 5",
        source=OrderSource.WAITER,
        status=OrderStatus.PENDING,
        items=[
            schemas_mod.OrderItemOut(
                menu_item_id=item_id,
                name="Adana Kebap",
                quantity=2,
                unit_price=schemas_mod.format_money(Decimal("180.00")),
                line_total=schemas_mod.format_money(Decimal("360.00")),
                notes="No onions",
            )
        ],
        subtotal=schemas_mod.format_money(Decimal("360.00")),
        currency="TRY",
        message="Order sent to kitchen",
        created_at=now,
    )
    dumped = order_out.model_dump(mode="json")
    assert dumped["source"] == "waiter"
    assert dumped["status"] == "pending"
    assert dumped["subtotal"] == "360.00"
    assert dumped["items"][0]["unit_price"] == "180.00"

    transition = schemas_mod.OrderStatusTransitionOut(
        order_id=order_out.order_id,
        status=OrderStatus.READY,
        table_status=TableStatus.OCCUPIED,
        updated_at=now,
    )
    assert transition.table_status == TableStatus.OCCUPIED

    kds_queue = schemas_mod.KdsQueueResponse(
        orders=[
            schemas_mod.KdsOrderOut(
                order_id=order_out.order_id,
                table_id=order_out.table_id,
                table_number=5,
                table_name="Table 5",
                source=OrderSource.QR,
                status=OrderStatus.PENDING,
                items=[
                    schemas_mod.KdsOrderItemOut(
                        menu_item_id=item_id,
                        name="Adana Kebap",
                        quantity=2,
                        notes=None,
                    )
                ],
                created_at=now,
            )
        ]
    )
    assert len(kds_queue.orders) == 1
    assert schemas_mod.SoldOutErrorDetail(menu_item_id=item_id).detail == (
        "This item is currently sold out"
    )


def test_canonical_request_hash_and_idempotency_decision() -> None:
    _, schemas_mod, idem_mod, _ = _load_order_modules()
    table_id = uuid4()
    item_a = uuid4()
    item_b = uuid4()

    hash_order_ab = idem_mod.canonical_order_request_hash(
        endpoint="/api/v1/orders",
        table_id=table_id,
        items=[
            schemas_mod.OrderItemIn(menu_item_id=item_a, quantity=2, notes=" Spicy "),
            schemas_mod.OrderItemIn(menu_item_id=item_b, quantity=1, notes=None),
        ],
    )
    # Reordered identical items and trailing slash on endpoint yield identical hash
    hash_order_ba = idem_mod.canonical_order_request_hash(
        endpoint="/api/v1/orders/",
        table_id=str(table_id),
        items=[
            {"menu_item_id": str(item_b), "quantity": 1, "notes": "  "},
            {"menu_item_id": str(item_a), "quantity": 2, "notes": "Spicy"},
        ],
    )
    assert hash_order_ab == hash_order_ba

    # Changing quantity, table, or endpoint changes hash
    hash_diff_qty = idem_mod.canonical_order_request_hash(
        endpoint="/api/v1/orders",
        table_id=table_id,
        items=[
            schemas_mod.OrderItemIn(menu_item_id=item_a, quantity=3, notes="Spicy"),
            schemas_mod.OrderItemIn(menu_item_id=item_b, quantity=1, notes=None),
        ],
    )
    assert hash_diff_qty != hash_order_ab

    hash_diff_endpoint = idem_mod.canonical_order_request_hash(
        endpoint="/api/v1/qr/orders",
        table_id=table_id,
        items=[
            schemas_mod.OrderItemIn(menu_item_id=item_a, quantity=2, notes="Spicy"),
            schemas_mod.OrderItemIn(menu_item_id=item_b, quantity=1, notes=None),
        ],
    )
    assert hash_diff_endpoint != hash_order_ab

    record = idem_mod.IdempotencyRecord(
        tenant_id=uuid4(),
        key=str(uuid4()),
        endpoint="/api/v1/orders",
        request_hash=hash_order_ab,
        response_status=201,
        response_body={"order_id": str(uuid4())},
        expires_at=datetime.now(UTC) + timedelta(hours=24),
    )
    assert idem_mod.evaluate_existing_record(None, hash_order_ab).action == (
        idem_mod.IdempotencyAction.EXECUTE
    )
    replay = idem_mod.evaluate_existing_record(record, hash_order_ab)
    assert replay.action == idem_mod.IdempotencyAction.REPLAY
    assert replay.record == record
    assert idem_mod.evaluate_existing_record(record, hash_diff_qty).action == (
        idem_mod.IdempotencyAction.CONFLICT
    )


def test_idempotency_middleware_enforces_uuid_on_order_creation_routes() -> None:
    config_mod, _, idem_mod, main_mod = _load_order_modules()
    settings = config_mod.OrderServiceSettings(jwt_secret_key="unit-test-jwt-secret-key-32-bytes")

    async def db_ok() -> bool:
        return True

    app = main_mod.create_app(
        settings,
        redis_client=_StubRedis(),
        db_checker=db_ok,
    )

    from shared.security import create_qr_token

    valid_qr = create_qr_token(
        tenant_id=uuid4(),
        table_id=uuid4(),
        table_number=1,
        qr_version=1,
        settings=settings,
    )

    with TestClient(app) as client:
        # Health & readiness remain unrestricted without Idempotency-Key
        assert client.get("/api/v1/orders/healthz").status_code == 200
        assert client.get("/api/v1/orders/readyz").status_code == 200

        # Invalid QR token is rejected with 401 before Idempotency-Key check
        assert client.post("/api/v1/qr/sample-token/orders", json={}).status_code == 401

        # Missing or malformed Idempotency-Key rejected with contract 400 payload
        for endpoint in ("/api/v1/orders", f"/api/v1/qr/{valid_qr}/orders"):
            missing_res = client.post(endpoint, json={})
            assert missing_res.status_code == 400
            assert missing_res.json() == {"detail": idem_mod.MISSING_KEY_DETAIL}

            bad_res = client.post(
                endpoint,
                headers={"Idempotency-Key": "not-a-valid-uuid"},
                json={},
            )
            assert bad_res.status_code == 400
            assert bad_res.json() == {"detail": idem_mod.MISSING_KEY_DETAIL}

    # Test pure middleware pass-through normalization & header echo on dummy routes
    mw_app = FastAPI()
    mw_app.add_middleware(idem_mod.IdempotencyKeyMiddleware)

    @mw_app.post("/api/v1/orders")
    async def dummy_waiter_order(request: Request) -> dict[str, str]:
        return {"key": request.state.idempotency_key}

    @mw_app.post("/api/v1/qr/{token}/orders")
    async def dummy_qr_order(token: str, request: Request) -> dict[str, str]:
        return {"token": token, "key": request.state.idempotency_key}

    with TestClient(mw_app) as mw_client:
        raw_uuid = UUID("12345678-1234-5678-1234-567812345678")
        padded_upper = f"  {str(raw_uuid).upper()}  "

        waiter_ok = mw_client.post(
            "/api/v1/orders",
            headers={"Idempotency-Key": padded_upper},
            json={},
        )
        assert waiter_ok.status_code == 200
        assert waiter_ok.json() == {"key": str(raw_uuid)}
        assert waiter_ok.headers["Idempotency-Key"] == str(raw_uuid)

        qr_ok = mw_client.post(
            "/api/v1/qr/table-5-token/orders",
            headers={"Idempotency-Key": str(raw_uuid)},
            json={},
        )
        assert qr_ok.status_code == 200
        assert qr_ok.json() == {"token": "table-5-token", "key": str(raw_uuid)}
        assert qr_ok.headers["Idempotency-Key"] == str(raw_uuid)
