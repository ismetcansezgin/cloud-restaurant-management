"""Tenant-isolated room manager and single-owner Redis Pub/Sub fan-out hub."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from fastapi import WebSocket

from shared.redis_client import SESSION_REVOKED_CHANNEL, kds_channel, tables_channel

from .auth import WS_CLOSE_UNAUTHORIZED, is_event_permitted

WS_CLOSE_GOING_AWAY = 1001


def utc_now_z() -> str:
    """Return current UTC timestamp formatted with trailing `Z`."""
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def redis_channel_name(tenant_id: str, logical_channel: str) -> str:
    """Resolve logical channel (`kds` or `tables`) to tenant-scoped Redis Pub/Sub channel."""
    if logical_channel == "kds":
        return kds_channel(tenant_id)
    if logical_channel == "tables":
        return tables_channel(tenant_id)
    raise ValueError(f"Unsupported logical WebSocket channel: {logical_channel!r}")


def parse_redis_channel(channel_name: str) -> tuple[str, str] | None:
    """Parse `tenant:{tenant_id}:{kds|tables}` into `(tenant_id, logical_channel)`."""
    parts = channel_name.split(":")
    if len(parts) != 3 or parts[0] != "tenant" or parts[2] not in {"kds", "tables"}:
        return None
    if not parts[1]:
        return None
    return parts[1], parts[2]


def compact_ws_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Trim redundant null/blank optional fields from outbound WebSocket event payloads."""
    if payload.get("event") != "new_order":
        return payload

    raw_items = payload.get("items")
    if not isinstance(raw_items, list):
        return payload

    compact_items: list[Any] = []
    for item in raw_items:
        if not isinstance(item, dict):
            compact_items.append(item)
            continue
        notes = item.get("notes")
        if "notes" in item and (notes is None or (isinstance(notes, str) and not notes.strip())):
            compact_items.append({k: v for k, v in item.items() if k != "notes"})
        else:
            compact_items.append(item)

    return {**payload, "items": compact_items}


def compact_json_dumps(payload: dict[str, Any]) -> str:
    """Serialize a WebSocket JSON frame without whitespace or ASCII escapes for Turkish UTF-8."""
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


@dataclass(eq=False, slots=True)
class ClientConnection:
    """Active authenticated WebSocket connection bound to a tenant and role."""

    websocket: WebSocket
    tenant_id: str
    user_id: str
    role: str
    channels: frozenset[str]
    jti: str = ""
    exp: int = 0
    client_id: str | None = None
    iat: int = 0
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def send_text(
        self,
        text_frame: str,
        *,
        send_timeout: float = 5.0,
    ) -> bool:
        """Send a pre-serialized JSON text frame safely under a per-socket write lock."""
        try:
            async with self.send_lock:
                send_text_fn = getattr(self.websocket, "send_text", None)
                if callable(send_text_fn):
                    await asyncio.wait_for(
                        send_text_fn(text_frame),
                        timeout=send_timeout,
                    )
                else:
                    # Compatibility fallback for minimal test doubles implementing only send_json.
                    await asyncio.wait_for(
                        self.websocket.send_json(json.loads(text_frame)),
                        timeout=send_timeout,
                    )
            return True
        except Exception:
            return False

    async def send_json(
        self,
        payload: dict[str, Any],
        *,
        send_timeout: float = 5.0,
    ) -> bool:
        """Serialize compactly and send a JSON frame safely under a per-socket write lock."""
        return await self.send_text(
            compact_json_dumps(payload),
            send_timeout=send_timeout,
        )


class TenantRoomHub:
    """Bridges Redis Pub/Sub tenant channels to per-tenant, role-filtered WebSocket rooms."""

    def __init__(
        self,
        redis_client: Any,
        *,
        poll_timeout: float = 0.02,
        send_timeout: float = 5.0,
        reconnect_delay: float = 0.5,
        logger: logging.Logger | None = None,
    ) -> None:
        self._redis = redis_client
        self._poll_timeout = poll_timeout
        self._send_timeout = send_timeout
        self._reconnect_delay = reconnect_delay
        self._logger = logger or logging.getLogger("realtime-gateway.hub")

        self._rooms: dict[tuple[str, str], set[ClientConnection]] = {}
        self._subscribed_channels: set[str] = set()
        self._unsubscribing_channels: set[str] = set()
        self._control_subscribed = False
        self._sync_waiters: list[asyncio.Event] = []
        self._needs_recovery_notice = False

        self._wakeup = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._draining = False
        self._listener_task: asyncio.Task[None] | None = None
        self._pubsub: Any | None = None
        self._get_message_fn: Callable[[], Awaitable[dict[str, Any] | None]] | None = None

    @property
    def is_draining(self) -> bool:
        """Return True once graceful shutdown drain has started."""
        return self._draining

    @property
    def is_listener_running(self) -> bool:
        """Return True while the background Redis Pub/Sub listener task is active."""
        return (
            self._listener_task is not None
            and not self._listener_task.done()
            and not self._stop_event.is_set()
        )

    @property
    def active_connection_count(self) -> int:
        """Return the number of unique active WebSocket connections across all rooms."""
        unique: set[ClientConnection] = set()
        for conns in self._rooms.values():
            unique.update(conns)
        return len(unique)

    @property
    def active_room_count(self) -> int:
        """Return the number of active `(tenant_id, channel)` rooms."""
        return len(self._rooms)

    @property
    def subscribed_channels(self) -> set[str]:
        """Return a snapshot of currently subscribed Redis Pub/Sub channel names."""
        return set(self._subscribed_channels)

    def _desired_channels(self) -> set[str]:
        return {
            redis_channel_name(tenant_id, logical_channel)
            for tenant_id, logical_channel in self._rooms
        }

    def _listener_running(self) -> bool:
        return self._listener_task is not None and not self._listener_task.done()

    async def start(self) -> None:
        """Start the single-owner Redis Pub/Sub listener if Redis supports `pubsub()`."""
        self._draining = False
        self._stop_event.clear()
        if self._redis is None or not callable(getattr(self._redis, "pubsub", None)):
            return
        if self._listener_running():
            return
        self._listener_task = asyncio.create_task(
            self._listener_loop(),
            name="realtime-gateway-pubsub-hub",
        )

    async def drain_and_close_connections(
        self,
        *,
        close_timeout: float = 2.0,
        drain_timeout: float = 10.0,
    ) -> int:
        """Notify and close all active WebSocket clients concurrently with 1001 Going Away."""
        self._draining = True
        unique_conns: set[ClientConnection] = set()
        for conns in self._rooms.values():
            unique_conns.update(conns)
        self._rooms.clear()

        if not unique_conns:
            return 0

        notice_timeout = min(close_timeout, 1.0)
        shutdown_payload = {
            "type": "server_shutdown",
            "reason": "Server shutting down",
            "reconnect": True,
            "timestamp": utc_now_z(),
        }

        async def _close_one(conn: ClientConnection) -> bool:
            await conn.send_json(shutdown_payload, send_timeout=notice_timeout)
            try:
                async with conn.send_lock:
                    await asyncio.wait_for(
                        conn.websocket.close(
                            code=WS_CLOSE_GOING_AWAY,
                            reason="Server shutting down",
                        ),
                        timeout=close_timeout,
                    )
                return True
            except Exception:
                return False

        tasks = [asyncio.create_task(_close_one(conn)) for conn in unique_conns]
        closed_count = 0
        try:
            results = await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True),
                timeout=max(drain_timeout, close_timeout),
            )
            closed_count = sum(1 for item in results if item is True)
        except TimeoutError:
            for task in tasks:
                if task.done() and not task.cancelled():
                    try:
                        if task.result() is True:
                            closed_count += 1
                    except Exception:
                        pass
                else:
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        self._logger.info(
            "ws_shutdown_drain_completed",
            extra={
                "fields": {
                    "total_connections": len(unique_conns),
                    "closed_connections": closed_count,
                    "close_code": WS_CLOSE_GOING_AWAY,
                }
            },
        )
        return closed_count

    async def stop(
        self,
        *,
        close_timeout: float = 2.0,
        drain_timeout: float = 10.0,
    ) -> int:
        """Stop the Pub/Sub listener and gracefully drain remaining WebSocket connections."""
        self._draining = True
        self._stop_event.set()
        self._wakeup.set()

        for waiter in self._sync_waiters:
            waiter.set()
        self._sync_waiters.clear()

        if self._listener_task is not None:
            self._listener_task.cancel()
            try:
                await self._listener_task
            except asyncio.CancelledError:
                pass
            self._listener_task = None

        await self._close_pubsub()
        return await self.drain_and_close_connections(
            close_timeout=close_timeout,
            drain_timeout=drain_timeout,
        )

    async def register(self, conn: ClientConnection) -> None:
        """Register `conn` in its authorized rooms and wait for Redis channel subscription."""
        superseded: list[ClientConnection] = []
        if conn.client_id:
            seen_existing: set[ClientConnection] = set()
            for room in self._rooms.values():
                for existing in room:
                    if (
                        existing is not conn
                        and existing not in seen_existing
                        and existing.tenant_id == conn.tenant_id
                        and existing.user_id == conn.user_id
                        and existing.client_id == conn.client_id
                    ):
                        seen_existing.add(existing)
                        superseded.append(existing)

        dropped_channels = False
        for old_conn in superseded:
            for old_channel in old_conn.channels:
                room_key = (old_conn.tenant_id, old_channel)
                room = self._rooms.get(room_key)
                if room is not None:
                    room.discard(old_conn)
                    if not room:
                        del self._rooms[room_key]
                        if old_channel not in conn.channels:
                            dropped_channels = True

        needs_subscribe = False
        for channel in conn.channels:
            room_key = (conn.tenant_id, channel)
            room = self._rooms.setdefault(room_key, set())
            room.add(conn)
            redis_ch = redis_channel_name(conn.tenant_id, channel)
            if (
                redis_ch not in self._subscribed_channels
                or redis_ch in self._unsubscribing_channels
            ):
                needs_subscribe = True

        for old_conn in superseded:
            try:
                await old_conn.websocket.close(code=1000, reason="Superseded by reconnect")
            except Exception:
                pass

        if not self._listener_running():
            return

        if not needs_subscribe:
            if dropped_channels:
                self._wakeup.set()
            return

        ready_event = asyncio.Event()
        self._sync_waiters.append(ready_event)
        self._wakeup.set()
        try:
            await asyncio.wait_for(ready_event.wait(), timeout=2.0)
        except TimeoutError:
            if ready_event in self._sync_waiters:
                self._sync_waiters.remove(ready_event)

    async def unregister(self, conn: ClientConnection) -> None:
        """Remove `conn` from all rooms and trigger cleanup of idle Redis subscriptions."""
        removed_room = False
        for channel in conn.channels:
            room_key = (conn.tenant_id, channel)
            room = self._rooms.get(room_key)
            if room is None:
                continue
            room.discard(conn)
            if not room:
                del self._rooms[room_key]
                removed_room = True

        if removed_room and self._listener_running():
            self._wakeup.set()

    async def broadcast_event(
        self,
        tenant_id: str,
        logical_channel: str,
        payload: dict[str, Any],
    ) -> int:
        """Deliver a validated canonical event to authorized connections in the tenant room."""
        room = list(self._rooms.get((tenant_id, logical_channel), ()))
        if not room:
            return 0

        targets = [
            conn
            for conn in room
            if is_event_permitted(
                client_tenant_id=conn.tenant_id,
                client_role=conn.role,
                client_channels=conn.channels,
                logical_channel=logical_channel,
                payload=payload,
            )
        ]
        if not targets:
            return 0

        serialized = compact_json_dumps(compact_ws_payload(payload))
        results = await asyncio.gather(
            *(conn.send_text(serialized, send_timeout=self._send_timeout) for conn in targets),
        )

        delivered = 0
        for conn, ok in zip(targets, results, strict=True):
            if ok:
                delivered += 1
            else:
                await self.unregister(conn)
        return delivered

    async def broadcast_control_message(self, payload: dict[str, Any]) -> int:
        """Send a gateway control frame (e.g. `resync_required`) to all unique sockets."""
        targets: list[ClientConnection] = []
        seen: set[ClientConnection] = set()
        for room in self._rooms.values():
            for conn in room:
                if conn not in seen:
                    seen.add(conn)
                    targets.append(conn)
        if not targets:
            return 0

        serialized = compact_json_dumps(payload)
        results = await asyncio.gather(
            *(conn.send_text(serialized, send_timeout=self._send_timeout) for conn in targets),
        )
        delivered = 0
        for conn, ok in zip(targets, results, strict=True):
            if ok:
                delivered += 1
            else:
                await self.unregister(conn)
        return delivered

    def _build_message_reader(
        self,
        pubsub: Any,
    ) -> Callable[[], Awaitable[dict[str, Any] | None]]:
        get_message = pubsub.get_message
        params = inspect.signature(get_message).parameters
        has_ignore = "ignore_subscribe_messages" in params

        if "timeout" in params:
            if has_ignore:
                return lambda: get_message(
                    ignore_subscribe_messages=True,
                    timeout=self._poll_timeout,
                )
            return lambda: get_message(timeout=self._poll_timeout)

        if "wait_seconds" in params:
            if has_ignore:
                return lambda: get_message(
                    ignore_subscribe_messages=True,
                    wait_seconds=self._poll_timeout,
                )
            return lambda: get_message(wait_seconds=self._poll_timeout)

        if has_ignore:
            return lambda: get_message(ignore_subscribe_messages=True)
        return lambda: get_message()

    async def _ensure_pubsub(self) -> Any:
        if self._pubsub is None:
            pubsub = self._redis.pubsub(ignore_subscribe_messages=True)
            self._pubsub = pubsub
            self._get_message_fn = self._build_message_reader(pubsub)
        return self._pubsub

    async def _close_pubsub(self) -> None:
        pubsub = self._pubsub
        self._pubsub = None
        self._get_message_fn = None
        if pubsub is not None:
            try:
                if self._subscribed_channels and callable(getattr(pubsub, "unsubscribe", None)):
                    await pubsub.unsubscribe(*sorted(self._subscribed_channels))
            except Exception:
                pass
            try:
                if callable(getattr(pubsub, "aclose", None)):
                    await pubsub.aclose()
                elif callable(getattr(pubsub, "close", None)):
                    res = pubsub.close()
                    if inspect.isawaitable(res):
                        await res
            except Exception:
                pass
        self._subscribed_channels.clear()
        self._unsubscribing_channels.clear()
        self._control_subscribed = False

    def _release_sync_waiters(self) -> None:
        if not self._sync_waiters:
            return
        waiters = list(self._sync_waiters)
        self._sync_waiters.clear()
        for waiter in waiters:
            waiter.set()

    async def disconnect_revoked_sessions(
        self,
        *,
        jti: str | None = None,
        user_id: str | None = None,
        revoked_after: int | None = None,
    ) -> int:
        """Unregister and close active sockets matching a revoked JTI or user cutoff."""
        if not jti and not user_id:
            return 0

        targets: list[ClientConnection] = []
        seen: set[ClientConnection] = set()
        for room in self._rooms.values():
            for conn in room:
                if conn in seen:
                    continue
                jti_match = bool(jti and conn.jti == jti)
                user_match = bool(
                    user_id
                    and conn.user_id == user_id
                    and (revoked_after is None or conn.iat <= revoked_after)
                )
                if jti_match or user_match:
                    seen.add(conn)
                    targets.append(conn)

        if not targets:
            return 0

        for conn in targets:
            await self.unregister(conn)

        async def _close_revoked(conn: ClientConnection) -> bool:
            try:
                async with conn.send_lock:
                    await asyncio.wait_for(
                        conn.websocket.close(
                            code=WS_CLOSE_UNAUTHORIZED,
                            reason="Session revoked",
                        ),
                        timeout=min(self._send_timeout, 2.0),
                    )
                return True
            except Exception:
                return False

        results = await asyncio.gather(
            *(_close_revoked(conn) for conn in targets),
            return_exceptions=True,
        )
        return sum(1 for item in results if item is True)

    async def _reconcile_subscriptions(self) -> None:
        desired = self._desired_channels()
        to_subscribe = sorted(desired - self._subscribed_channels)
        to_unsubscribe = sorted(self._subscribed_channels - desired)
        need_control = bool(desired) and not self._control_subscribed
        drop_control = not desired and self._control_subscribed

        if to_subscribe or to_unsubscribe or need_control or drop_control:
            pubsub = await self._ensure_pubsub()
            sub_list = list(to_subscribe)
            if need_control:
                sub_list.append(SESSION_REVOKED_CHANNEL)
            if sub_list:
                await pubsub.subscribe(*sub_list)
                self._subscribed_channels.update(to_subscribe)
                if need_control:
                    self._control_subscribed = True

            if to_unsubscribe or drop_control:
                unsub_list = list(to_unsubscribe)
                if drop_control:
                    unsub_list.append(SESSION_REVOKED_CHANNEL)
                self._unsubscribing_channels.update(to_unsubscribe)
                try:
                    await pubsub.unsubscribe(*unsub_list)
                    self._subscribed_channels.difference_update(to_unsubscribe)
                    if drop_control:
                        self._control_subscribed = False
                finally:
                    self._unsubscribing_channels.difference_update(to_unsubscribe)

            # Re-check if a client rapidly reconnected while unsubscribe was awaiting.
            latest_desired = self._desired_channels()
            newly_desired = sorted(latest_desired - self._subscribed_channels)
            resub_list = list(newly_desired)
            resub_control = bool(latest_desired) and not self._control_subscribed
            if resub_control:
                resub_list.append(SESSION_REVOKED_CHANNEL)
            if resub_list:
                await pubsub.subscribe(*resub_list)
                self._subscribed_channels.update(newly_desired)
                if resub_control:
                    self._control_subscribed = True

        self._release_sync_waiters()

    async def _handle_pubsub_message(self, message: dict[str, Any]) -> None:
        if message.get("type") != "message":
            return

        raw_channel = message.get("channel")
        channel_name = (
            raw_channel.decode("utf-8", errors="replace")
            if isinstance(raw_channel, bytes)
            else str(raw_channel or "")
        )
        if channel_name == SESSION_REVOKED_CHANNEL:
            raw_data = message.get("data")
            if isinstance(raw_data, bytes):
                raw_data = raw_data.decode("utf-8", errors="replace")
            if not isinstance(raw_data, str):
                return
            try:
                control = json.loads(raw_data)
            except json.JSONDecodeError:
                return
            if isinstance(control, dict) and control.get("type") == "session_revoked":
                raw_revoked_after = control.get("revoked_after")
                revoked_after = (
                    int(raw_revoked_after)
                    if isinstance(raw_revoked_after, (int, float))
                    else None
                )
                await self.disconnect_revoked_sessions(
                    jti=control.get("jti") if isinstance(control.get("jti"), str) else None,
                    user_id=(
                        control.get("user_id") if isinstance(control.get("user_id"), str) else None
                    ),
                    revoked_after=revoked_after,
                )
            return

        parsed_channel = parse_redis_channel(channel_name)
        if parsed_channel is None:
            return
        tenant_id, logical_channel = parsed_channel

        raw_data = message.get("data")
        if isinstance(raw_data, bytes):
            raw_data = raw_data.decode("utf-8", errors="replace")
        if not isinstance(raw_data, str):
            return

        try:
            payload = json.loads(raw_data)
        except json.JSONDecodeError:
            self._logger.warning(
                "invalid_pubsub_json",
                extra={"fields": {"channel": channel_name}},
            )
            return

        if not isinstance(payload, dict):
            return

        await self.broadcast_event(tenant_id, logical_channel, payload)

    async def _listener_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self._reconcile_subscriptions()
                if self._stop_event.is_set():
                    break

                if self._needs_recovery_notice:
                    if self._subscribed_channels and self.active_connection_count > 0:
                        self._needs_recovery_notice = False
                        await self.broadcast_control_message(
                            {
                                "type": "resync_required",
                                "reason": "pubsub_reconnected",
                                "timestamp": utc_now_z(),
                            }
                        )
                    elif self.active_connection_count == 0:
                        self._needs_recovery_notice = False

                if not self._subscribed_channels:
                    self._wakeup.clear()
                    # Re-check state after clearing wakeup to avoid lost wakeups.
                    if (
                        self._stop_event.is_set()
                        or self._desired_channels() != self._subscribed_channels
                        or self._sync_waiters
                    ):
                        continue
                    await self._wakeup.wait()
                    continue

                if self._get_message_fn is None:
                    continue

                message = await self._get_message_fn()
                if message is not None:
                    await self._handle_pubsub_message(message)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._logger.warning(
                    "pubsub_listener_error",
                    extra={"fields": {"error": str(exc)}},
                )
                if self.active_connection_count > 0:
                    self._needs_recovery_notice = True
                await self._close_pubsub()
                self._release_sync_waiters()
                if not self._stop_event.is_set():
                    await asyncio.sleep(self._reconnect_delay)
