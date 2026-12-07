"""Unit tests for shared Redis and audit logging helpers."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from uuid import UUID, uuid4

from shared.audit import (
    AuditAction,
    JsonLogFormatter,
    configure_json_logging,
    log_unknown_tenant_login_failed,
    write_audit_log,
)
from shared.redis_client import (
    STOCK_DEDUCTION_DLQ,
    STOCK_DEDUCTION_QUEUE,
    enqueue_stock_deduction,
    get_cached_menu,
    invalidate_menu_cache,
    is_jti_revoked,
    kds_channel,
    menu_cache_key,
    ping_redis,
    pop_stock_deduction,
    publish_event,
    push_stock_dlq,
    revoke_jti,
    revoked_jti_key,
    set_cached_menu,
    tables_channel,
)


class FakeRedis:
    """Minimal in-memory async Redis double supporting tests without a live broker."""

    def __init__(self, *, fail_ping: bool = False) -> None:
        self.fail_ping = fail_ping
        self.kv: dict[str, tuple[str, int | None]] = {}
        self.lists: dict[str, list[str]] = {}
        self.published: list[tuple[str, str]] = []

    async def ping(self) -> bool:
        if self.fail_ping:
            raise ConnectionError("Redis unreachable")
        return True

    async def publish(self, channel: str, message: str) -> int:
        self.published.append((channel, message))
        return 1

    async def lpush(self, key: str, value: str) -> int:
        bucket = self.lists.setdefault(key, [])
        bucket.insert(0, value)
        return len(bucket)

    async def brpop(self, keys: list[str], **_: object) -> tuple[str, str] | None:
        for key in keys:
            bucket = self.lists.get(key)
            if bucket:
                return key, bucket.pop()
        return None

    async def get(self, key: str) -> str | None:
        entry = self.kv.get(key)
        return entry[0] if entry is not None else None

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        self.kv[key] = (value, ex)
        return True

    async def delete(self, key: str) -> int:
        return 1 if self.kv.pop(key, None) is not None else 0

    async def exists(self, key: str) -> int:
        return 1 if key in self.kv else 0

    async def aclose(self) -> None:
        return None


class FakeAsyncSession:
    """Minimal SQLAlchemy AsyncSession double recording executed statements."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def execute(self, statement: object, params: dict[str, object]) -> None:
        self.calls.append((str(statement), params))


def test_redis_key_and_channel_builders() -> None:
    tid = uuid4()
    assert kds_channel(tid) == f"tenant:{tid}:kds"
    assert tables_channel(tid) == f"tenant:{tid}:tables"
    assert menu_cache_key(tid) == f"tenant:{tid}:menu"
    assert revoked_jti_key("abc-123") == "revoked_jti:abc-123"


async def test_redis_ping_pubsub_queue_cache_and_revocation() -> None:
    redis = FakeRedis()
    assert await ping_redis(redis) is True
    assert await ping_redis(FakeRedis(fail_ping=True)) is False

    tid = uuid4()
    now = datetime(2026, 12, 5, 18, 0, 0, tzinfo=UTC)
    await publish_event(redis, kds_channel(tid), {"event": "new_order", "created_at": now})
    assert len(redis.published) == 1
    channel, raw = redis.published[0]
    assert channel == f"tenant:{tid}:kds"
    assert json.loads(raw)["created_at"] == "2026-12-05T18:00:00Z"

    job = {"job_id": str(uuid4()), "tenant_id": str(tid), "attempt": 1}
    assert await enqueue_stock_deduction(redis, job) == 1
    popped = await pop_stock_deduction(redis, block_seconds=1)
    assert popped == job
    assert await pop_stock_deduction(redis, block_seconds=1) is None

    await push_stock_dlq(redis, job, "DB deadlock")
    dlq_raw = redis.lists[STOCK_DEDUCTION_DLQ][0]
    dlq_item = json.loads(dlq_raw)
    assert dlq_item["last_error"] == "DB deadlock"
    assert "failed_at" in dlq_item
    assert STOCK_DEDUCTION_QUEUE == "queue:stock_deduction"

    items = [{"id": str(uuid4()), "name": "Adana Kebap", "price": "180.00"}]
    await set_cached_menu(redis, tid, items, ttl_seconds=120)
    assert redis.kv[menu_cache_key(tid)][1] == 120
    assert await get_cached_menu(redis, tid) == items
    assert await invalidate_menu_cache(redis, tid) == 1
    assert await get_cached_menu(redis, tid) is None

    assert await is_jti_revoked(redis, "jti-1") is False
    await revoke_jti(redis, "jti-1", ttl_seconds=600)
    assert await is_jti_revoked(redis, "jti-1") is True
    await revoke_jti(redis, "jti-expired", ttl_seconds=0)
    assert await is_jti_revoked(redis, "jti-expired") is False


def test_audit_action_enum_and_json_formatter() -> None:
    expected = {
        "LOGIN_SUCCEEDED",
        "LOGIN_FAILED",
        "USER_CREATED",
        "USER_ANONYMIZED",
        "STOCK_UPDATED",
        "QR_TOKEN_ROTATED",
        "ORDER_CREATED",
        "ORDER_READY",
        "ORDER_DELIVERED",
        "ORDER_CANCELLED",
        "BILL_CLOSED",
    }
    assert {action.value for action in AuditAction} == expected

    formatter = JsonLogFormatter("order-service")
    record = logging.LogRecord(
        name="order-service",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="order_created",
        args=(),
        exc_info=None,
    )
    record.fields = {"table_number": 5}
    parsed = json.loads(formatter.format(record))
    assert parsed["service"] == "order-service"
    assert parsed["level"] == "INFO"
    assert parsed["message"] == "order_created"
    assert parsed["table_number"] == 5
    assert parsed["timestamp"].endswith("Z")

    logger_a = configure_json_logging("test-service", "DEBUG")
    logger_b = configure_json_logging("test-service", "INFO")
    assert logger_a is logger_b
    assert len(logger_b.handlers) == 1


async def test_write_audit_log_and_unknown_tenant_stdout(capsys: object) -> None:
    session = FakeAsyncSession()
    tenant_id = uuid4()
    order_id = uuid4()
    user_id = uuid4()

    audit_id = await write_audit_log(
        session,  # type: ignore[arg-type]
        tenant_id=tenant_id,
        action=AuditAction.ORDER_CREATED,
        entity_type="order",
        entity_id=order_id,
        user_id=user_id,
        metadata={"table_number": 5, "source": "waiter"},
    )
    assert isinstance(audit_id, UUID)
    assert len(session.calls) == 1
    sql, params = session.calls[0]
    assert "INSERT INTO audit_logs" in sql
    assert params["tenant_id"] == str(tenant_id)
    assert params["action"] == "ORDER_CREATED"
    assert json.loads(str(params["metadata"])) == {"table_number": 5, "source": "waiter"}

    log_unknown_tenant_login_failed(
        tenant_slug="nonexistent-cafe",
        email="x@y.com",
        client_ip="127.0.0.1",
    )
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    last_line = captured.out.strip().splitlines()[-1]
    event = json.loads(last_line)
    assert event["action"] == "LOGIN_FAILED"
    assert event["tenant_slug"] == "nonexistent-cafe"
