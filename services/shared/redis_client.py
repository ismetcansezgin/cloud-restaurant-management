"""Shared async Redis helpers for Pub/Sub, stock queues, menu caching, and JWT revocation."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from redis.asyncio import Redis

if TYPE_CHECKING:
    from redis.asyncio.client import PubSub

STOCK_DEDUCTION_QUEUE = "queue:stock_deduction"
STOCK_DEDUCTION_DLQ = "queue:stock_deduction:dlq"
SESSION_REVOKED_CHANNEL = "control:session_revoked"


def kds_channel(tenant_id: UUID | str) -> str:
    """Return the tenant-isolated Redis Pub/Sub channel for KDS order events."""
    return f"tenant:{tenant_id}:kds"


def tables_channel(tenant_id: UUID | str) -> str:
    """Return the tenant-isolated Redis Pub/Sub channel for table and stock events."""
    return f"tenant:{tenant_id}:tables"


def menu_cache_key(tenant_id: UUID | str) -> str:
    """Return the Redis cache key storing a tenant's menu items."""
    return f"tenant:{tenant_id}:menu"


def revoked_jti_key(jti: str) -> str:
    """Return the Redis key marking a revoked JWT identifier."""
    return f"revoked_jti:{jti}"


def user_revoked_after_key(user_id: UUID | str) -> str:
    """Return the Redis key storing the UTC epoch cutoff revoking all prior user JWTs."""
    return f"user_revoked_after:{user_id}"


def _json_default(value: Any) -> str:
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _dumps(payload: Any) -> str:
    return json.dumps(
        payload,
        default=_json_default,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def create_redis_client(
    redis_url: str,
    *,
    max_connections: int = 50,
    socket_timeout: float = 5.0,
) -> Redis:
    """Create a pooled async Redis client configured with UTF-8 string decoding."""
    return Redis.from_url(
        redis_url,
        encoding="utf-8",
        decode_responses=True,
        max_connections=max_connections,
        socket_timeout=socket_timeout,
        socket_connect_timeout=socket_timeout,
    )


async def ping_redis(client: Redis | None, *, timeout_seconds: float = 3.0) -> bool:
    """Return True when Redis responds to PING within the timeout, False otherwise."""
    if client is None:
        return False
    try:
        return bool(await asyncio.wait_for(client.ping(), timeout=timeout_seconds))
    except Exception:
        return False


async def close_redis(client: Redis) -> None:
    """Gracefully close the async Redis connection pool."""
    await client.aclose()


async def publish_event(client: Redis, channel: str, payload: dict[str, Any]) -> int:
    """Publish a JSON-encoded event payload to a Redis Pub/Sub channel."""
    return int(await client.publish(channel, _dumps(payload)))


async def subscribe_channels(client: Redis, *channels: str) -> PubSub:
    """Create a PubSub listener subscribed to the provided Redis channels."""
    pubsub = client.pubsub(ignore_subscribe_messages=True)
    if channels:
        await pubsub.subscribe(*channels)
    return pubsub


async def enqueue_stock_deduction(client: Redis, job_payload: dict[str, Any]) -> int:
    """Push a stock deduction job onto the shared Redis worker queue."""
    return int(await client.lpush(STOCK_DEDUCTION_QUEUE, _dumps(job_payload)))


async def pop_stock_deduction(client: Redis, block_seconds: int = 5) -> dict[str, Any] | None:
    """Pop the oldest stock deduction job from the queue, or return None on timeout."""
    result = await client.brpop([STOCK_DEDUCTION_QUEUE], timeout=block_seconds)
    if result is None:
        return None
    _, raw = result
    return json.loads(raw)


async def push_stock_dlq(client: Redis, job_payload: dict[str, Any], error: str) -> int:
    """Push a failed stock deduction job onto the dead-letter queue with error metadata."""
    dlq_payload = {
        **job_payload,
        "last_error": error,
        "failed_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    }
    return int(await client.lpush(STOCK_DEDUCTION_DLQ, _dumps(dlq_payload)))


async def get_cached_menu(client: Redis, tenant_id: UUID | str) -> list[dict[str, Any]] | None:
    """Fetch cached menu items for a tenant if present."""
    raw = await client.get(menu_cache_key(tenant_id))
    if raw is None:
        return None
    return json.loads(raw)


async def set_cached_menu(
    client: Redis,
    tenant_id: UUID | str,
    items: list[dict[str, Any]],
    ttl_seconds: int = 300,
) -> None:
    """Cache serialized menu items for a tenant with a TTL in seconds."""
    await client.set(menu_cache_key(tenant_id), _dumps(items), ex=ttl_seconds)


async def invalidate_menu_cache(client: Redis, tenant_id: UUID | str) -> int:
    """Delete the cached menu entry for a tenant."""
    return int(await client.delete(menu_cache_key(tenant_id)))


async def revoke_jti(client: Redis, jti: str, ttl_seconds: int) -> None:
    """Store a revoked JWT identifier in Redis until its natural expiration."""
    if ttl_seconds <= 0:
        return
    await client.set(revoked_jti_key(jti), "1", ex=ttl_seconds)


async def claim_jti_revocation(client: Redis, jti: str, ttl_seconds: int) -> bool:
    """Atomically revoke a JTI once via SET NX EX; return False if already revoked."""
    if ttl_seconds <= 0:
        return False
    key = revoked_jti_key(jti)
    try:
        claimed = await client.set(key, "1", ex=ttl_seconds, nx=True)
    except TypeError:
        if await client.exists(key):
            return False
        await client.set(key, "1", ex=ttl_seconds)
        return True
    return bool(claimed)


async def is_jti_revoked(client: Redis, jti: str) -> bool:
    """Return True if a JWT identifier has been explicitly revoked."""
    return bool(await client.exists(revoked_jti_key(jti)))


async def revoke_user_sessions(
    client: Redis,
    user_id: UUID | str,
    ttl_seconds: int,
    *,
    revoked_at: int | None = None,
) -> int:
    """Record a UTC epoch cutoff invalidating all tokens issued at or before that second."""
    cutoff = int(datetime.now(UTC).timestamp()) if revoked_at is None else int(revoked_at)
    if ttl_seconds > 0:
        await client.set(user_revoked_after_key(user_id), str(cutoff), ex=ttl_seconds)
    return cutoff


async def get_user_revoked_after(client: Redis, user_id: UUID | str) -> int | None:
    """Return the UTC epoch cutoff for a user's revoked sessions, or None if unset."""
    get_fn = getattr(client, "get", None)
    if not callable(get_fn):
        return None
    raw = await get_fn(user_revoked_after_key(user_id))
    if raw is None:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="ignore")
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


async def publish_session_revocation(
    client: Redis,
    *,
    jti: str | None = None,
    user_id: UUID | str | None = None,
    revoked_after: int | None = None,
) -> int:
    """Publish a control event instructing realtime-gateway pods to close revoked sockets."""
    payload = {
        "type": "session_revoked",
        "jti": jti,
        "user_id": str(user_id) if user_id is not None else None,
        "revoked_after": revoked_after,
    }
    return await publish_event(client, SESSION_REVOKED_CHANNEL, payload)
