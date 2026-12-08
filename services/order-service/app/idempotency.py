"""Idempotency-Key header middleware and canonical request hash helpers (NFR-8)."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from fastapi import Request, status
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

from .schemas import OrderItemIn

IDEMPOTENCY_HEADER = "Idempotency-Key"
MISSING_KEY_DETAIL = "Valid Idempotency-Key UUID header is required."
PAYLOAD_CONFLICT_DETAIL = "Idempotency-Key already used with a different request payload."

_QR_ORDER_PATH_RE = re.compile(r"^/api/v1/qr/[^/]+/orders$")


class IdempotencyAction(StrEnum):
    """Next action determined by inspecting stored `idempotency_keys` rows."""

    EXECUTE = "execute"
    REPLAY = "replay"
    CONFLICT = "conflict"


@dataclass(frozen=True, slots=True)
class IdempotencyRecord:
    """In-memory representation of a persisted `idempotency_keys` row."""

    tenant_id: UUID
    key: str
    endpoint: str
    request_hash: str
    response_status: int
    response_body: dict[str, Any]
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class IdempotencyDecision:
    """Outcome of comparing an incoming request hash against an existing record."""

    action: IdempotencyAction
    record: IdempotencyRecord | None = None


def requires_idempotency_key(method: str, path: str) -> bool:
    """Return True only for POST `/api/v1/orders` and POST `/api/v1/qr/{token}/orders`."""
    if method.upper() != "POST":
        return False
    normalized = path.rstrip("/") or "/"
    return normalized == "/api/v1/orders" or bool(_QR_ORDER_PATH_RE.match(normalized))


def parse_idempotency_key(raw_value: str | None) -> UUID:
    """Parse and validate a required UUID `Idempotency-Key` header value."""
    if raw_value is None or not raw_value.strip():
        raise ValueError(MISSING_KEY_DETAIL)
    try:
        return UUID(raw_value.strip())
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValueError(MISSING_KEY_DETAIL) from exc


def _normalize_item(item: OrderItemIn | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(item, OrderItemIn):
        menu_item_id = str(item.menu_item_id)
        quantity = int(item.quantity)
        notes = item.notes
    else:
        menu_item_id = str(UUID(str(item["menu_item_id"])))
        quantity = int(item["quantity"])
        raw_notes = item.get("notes")
        notes = raw_notes.strip() if isinstance(raw_notes, str) else raw_notes
        notes = notes or None
    return {
        "menu_item_id": menu_item_id,
        "quantity": quantity,
        "notes": notes,
    }


def canonical_order_request_hash(
    *,
    endpoint: str,
    table_id: UUID | str,
    items: Sequence[OrderItemIn | Mapping[str, Any]],
) -> str:
    """Compute canonical SHA-256 hash of `(endpoint, table_id, sorted_items)` per §5.2."""
    normalized_items = [_normalize_item(item) for item in items]
    sorted_items = sorted(
        normalized_items,
        key=lambda item: (item["menu_item_id"], item["quantity"], item["notes"] or ""),
    )
    canonical_payload = {
        "endpoint": endpoint.rstrip("/") or "/",
        "table_id": str(UUID(str(table_id))),
        "items": sorted_items,
    }
    encoded = json.dumps(canonical_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def evaluate_existing_record(
    existing: IdempotencyRecord | None,
    request_hash: str,
) -> IdempotencyDecision:
    """Decide whether to execute a new order, replay stored JSON, or reject with 409."""
    if existing is None:
        return IdempotencyDecision(action=IdempotencyAction.EXECUTE)
    if existing.request_hash == request_hash:
        return IdempotencyDecision(action=IdempotencyAction.REPLAY, record=existing)
    return IdempotencyDecision(action=IdempotencyAction.CONFLICT, record=existing)


class IdempotencyKeyMiddleware(BaseHTTPMiddleware):
    """Enforce valid `Idempotency-Key` UUID headers on order creation routes (NFR-8)."""

    async def dispatch(
        self,
        request: Request,
        call_next: RequestResponseEndpoint,
    ) -> Response:
        if not requires_idempotency_key(request.method, request.url.path):
            return await call_next(request)

        try:
            parsed_key = parse_idempotency_key(request.headers.get(IDEMPOTENCY_HEADER))
        except ValueError:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"detail": MISSING_KEY_DETAIL},
            )

        canonical_key = str(parsed_key)
        request.state.idempotency_key = canonical_key
        response = await call_next(request)
        response.headers[IDEMPOTENCY_HEADER] = canonical_key
        return response
