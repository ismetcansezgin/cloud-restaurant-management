"""Shared structured JSON logging and PostgreSQL audit trail helpers (NFR-11)."""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from sqlalchemy import text

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


class AuditAction(StrEnum):
    """Canonical audit log action identifiers defined in docs/api-contract.md §4.4."""

    LOGIN_SUCCEEDED = "LOGIN_SUCCEEDED"
    LOGIN_FAILED = "LOGIN_FAILED"
    USER_CREATED = "USER_CREATED"
    USER_ANONYMIZED = "USER_ANONYMIZED"
    STOCK_UPDATED = "STOCK_UPDATED"
    QR_TOKEN_ROTATED = "QR_TOKEN_ROTATED"
    ORDER_CREATED = "ORDER_CREATED"
    ORDER_READY = "ORDER_READY"
    ORDER_DELIVERED = "ORDER_DELIVERED"
    ORDER_CANCELLED = "ORDER_CANCELLED"
    BILL_CLOSED = "BILL_CLOSED"


def _json_default(value: Any) -> str:
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


class JsonLogFormatter(logging.Formatter):
    """Formats log records as single-line UTC JSON objects."""

    def __init__(self, service_name: str) -> None:
        super().__init__()
        self.service_name = service_name

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC)
            .isoformat()
            .replace("+00:00", "Z"),
            "level": record.levelname,
            "service": self.service_name,
            "logger": record.name,
            "message": record.getMessage(),
        }
        extra_fields = getattr(record, "fields", None)
        if isinstance(extra_fields, dict):
            payload.update(extra_fields)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=_json_default, separators=(",", ":"))


class _DynamicStdoutHandler(logging.StreamHandler):
    """Writes log records to the current `sys.stdout` stream (capsys-safe)."""

    def __init__(self) -> None:
        super().__init__(sys.stdout)

    def emit(self, record: logging.LogRecord) -> None:
        self.stream = sys.stdout
        super().emit(record)


def configure_json_logging(service_name: str, level: str = "INFO") -> logging.Logger:
    """Configure a stdout JSON logger for a microservice without duplicating handlers."""
    logger = logging.getLogger(service_name)
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    logger.setLevel(numeric_level)
    logger.propagate = False

    formatter = JsonLogFormatter(service_name=service_name)
    if logger.handlers:
        for existing in logger.handlers:
            existing.setFormatter(formatter)
            existing.setLevel(numeric_level)
        return logger

    handler = _DynamicStdoutHandler()
    handler.setLevel(numeric_level)
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    return logger


_AUDIT_LOGGER = configure_json_logging("audit")

_INSERT_AUDIT_SQL = text(
    """
    INSERT INTO audit_logs (
        id,
        tenant_id,
        user_id,
        action,
        entity_type,
        entity_id,
        metadata,
        created_at
    )
    VALUES (
        :id,
        :tenant_id,
        :user_id,
        :action,
        :entity_type,
        :entity_id,
        CAST(:metadata AS jsonb),
        :created_at
    )
    """
)


async def write_audit_log(
    session: AsyncSession,
    *,
    tenant_id: UUID | str,
    action: AuditAction | str,
    entity_type: str,
    entity_id: UUID | str,
    user_id: UUID | str | None = None,
    metadata: dict[str, Any] | None = None,
) -> UUID:
    """Persist a tenant-scoped audit record inside the active RLS transaction and log it."""
    audit_id = uuid4()
    created_at = datetime.now(UTC)
    action_value = action.value if isinstance(action, AuditAction) else str(action)
    serialized_metadata = json.dumps(
        metadata or {},
        default=_json_default,
        separators=(",", ":"),
    )

    await session.execute(
        _INSERT_AUDIT_SQL,
        {
            "id": str(audit_id),
            "tenant_id": str(tenant_id),
            "user_id": str(user_id) if user_id is not None else None,
            "action": action_value,
            "entity_type": entity_type,
            "entity_id": str(entity_id),
            "metadata": serialized_metadata,
            "created_at": created_at,
        },
    )

    _AUDIT_LOGGER.info(
        "audit_event",
        extra={
            "fields": {
                "audit_id": str(audit_id),
                "tenant_id": str(tenant_id),
                "user_id": str(user_id) if user_id is not None else None,
                "action": action_value,
                "entity_type": entity_type,
                "entity_id": str(entity_id),
                "metadata": metadata or {},
            }
        },
    )
    return audit_id


def log_unknown_tenant_login_failed(
    *,
    tenant_slug: str,
    email: str,
    client_ip: str | None = None,
) -> None:
    """Log failed logins for unknown tenant slugs to stdout JSON only (FK/RLS safe)."""
    _AUDIT_LOGGER.warning(
        "login_failed_unknown_tenant",
        extra={
            "fields": {
                "action": AuditAction.LOGIN_FAILED.value,
                "tenant_slug": tenant_slug,
                "email": email,
                "client_ip": client_ip,
            }
        },
    )
