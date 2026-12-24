"""Async Redis queue worker persisting idempotent stock ledger entries and events (Day 10)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from shared.audit import configure_json_logging
from shared.config import BaseServiceSettings
from shared.db import create_db_engine, create_session_factory, tenant_session
from shared.redis_client import (
    STOCK_DEDUCTION_QUEUE,
    close_redis,
    create_redis_client,
    invalidate_menu_cache,
    publish_event,
    push_stock_dlq,
    tables_channel,
)

SERVICE_NAME = "stock-worker"
DEFAULT_RETRY_BACKOFF_SECONDS: tuple[float, ...] = (1.0, 4.0, 16.0)

_INSERT_STOCK_LEDGER_SQL = text(
    """
    INSERT INTO stock_ledger (
        id,
        tenant_id,
        job_id,
        order_id,
        menu_item_id,
        delta_qty,
        remaining_stock,
        reason,
        created_at
    )
    VALUES (
        :id,
        :tenant_id,
        :job_id,
        :order_id,
        :menu_item_id,
        :delta_qty,
        :remaining_stock,
        :reason,
        :created_at
    )
    ON CONFLICT (job_id, menu_item_id) DO NOTHING
    RETURNING id
    """
)

_SELECT_ITEM_AVAILABILITY_SQL = text(
    """
    SELECT stock_qty, is_available
    FROM menu_items
    WHERE id = :menu_item_id
      AND tenant_id = :tenant_id
    """
)


class StockWorkerSettings(BaseServiceSettings):
    """Environment-backed configuration for the stock-worker daemon."""

    worker_block_seconds: int = Field(default=5, ge=1)
    stock_worker_poll_seconds: int | None = Field(default=None, ge=1)
    stock_worker_max_retries: int = Field(default=3, ge=0)
    worker_heartbeat_path: str = "/tmp/stock-worker-heartbeat"

    @property
    def effective_block_seconds(self) -> int:
        """Resolve BRPOP timeout honoring `STOCK_WORKER_POLL_SECONDS` when set."""
        if self.stock_worker_poll_seconds is not None:
            return self.stock_worker_poll_seconds
        return self.worker_block_seconds

    @property
    def effective_retry_backoff(self) -> tuple[float, ...]:
        """Compute exponential backoff schedule (1s, 4s, 16s, ...) for max retries."""
        return tuple(float(4**idx) for idx in range(self.stock_worker_max_retries))


class StockDeductionItem(BaseModel):
    """Single item deduction snapshot inside a `queue:stock_deduction` job."""

    menu_item_id: UUID
    quantity: int = Field(..., ge=1)
    remaining_stock: int = Field(..., ge=0)


class StockDeductionJob(BaseModel):
    """Validated job schema matching docs/api-contract.md §5.8."""

    job_id: UUID
    tenant_id: UUID
    order_id: UUID | None = None
    items: list[StockDeductionItem] = Field(..., min_length=1)
    created_at: str | datetime | None = None
    attempt: int = Field(default=1, ge=1)


@dataclass(frozen=True, slots=True)
class JobProcessResult:
    """Summary returned after processing one `StockDeductionJob`."""

    job_id: UUID
    tenant_id: UUID
    inserted_rows: int
    published_events: int


def _utc_now_z() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


class StockWorker:
    """Consumes `queue:stock_deduction`, writes idempotent ledger rows, and emits events."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        redis_client: Any,
        *,
        block_seconds: int = 5,
        retry_backoff: Sequence[float] = DEFAULT_RETRY_BACKOFF_SECONDS,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        heartbeat_path: str | Path | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._redis = redis_client
        self._block_seconds = block_seconds
        self._retry_backoff = tuple(retry_backoff)
        self._sleep = sleep_fn
        self._heartbeat_path = Path(heartbeat_path) if heartbeat_path is not None else None
        self._logger = logger or configure_json_logging(SERVICE_NAME)

    def touch_heartbeat(self) -> None:
        """Atomically write a JSON heartbeat file for Kubernetes liveness/readiness probes."""
        if self._heartbeat_path is None:
            return
        payload = json.dumps(
            {
                "service": SERVICE_NAME,
                "status": "ok",
                "pid": os.getpid(),
                "timestamp": _utc_now_z(),
            },
            separators=(",", ":"),
        )
        tmp_path = self._heartbeat_path.parent / f"{self._heartbeat_path.name}.tmp.{os.getpid()}"
        try:
            self._heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path.write_text(payload, encoding="utf-8")
            os.replace(tmp_path, self._heartbeat_path)
        except OSError:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    def clear_heartbeat(self) -> None:
        """Remove the heartbeat file on graceful shutdown so probes detect drain immediately."""
        if self._heartbeat_path is None:
            return
        try:
            self._heartbeat_path.unlink(missing_ok=True)
        except OSError:
            pass

    async def execute_job(self, job: StockDeductionJob) -> JobProcessResult:
        """Persist idempotent stock_ledger rows under PG RLS, clear cache, and notify rooms."""
        now = datetime.now(UTC)
        reason = (
            f"Order {job.order_id} stock deduction"
            if job.order_id
            else "Order stock deduction"
        )
        inserted_rows = 0
        event_snapshots: list[tuple[UUID, int, bool]] = []

        async with tenant_session(self._session_factory, job.tenant_id) as session:
            for item in job.items:
                insert_res = await session.execute(
                    _INSERT_STOCK_LEDGER_SQL,
                    {
                        "id": uuid4(),
                        "tenant_id": job.tenant_id,
                        "job_id": job.job_id,
                        "order_id": job.order_id,
                        "menu_item_id": item.menu_item_id,
                        "delta_qty": -item.quantity,
                        "remaining_stock": item.remaining_stock,
                        "reason": reason,
                        "created_at": now,
                    },
                )
                if insert_res.first() is not None:
                    inserted_rows += 1

                item_res = await session.execute(
                    _SELECT_ITEM_AVAILABILITY_SQL,
                    {
                        "menu_item_id": item.menu_item_id,
                        "tenant_id": job.tenant_id,
                    },
                )
                row = item_res.mappings().first()
                if row is not None:
                    actual_stock = int(row["stock_qty"])
                    is_available = bool(row["is_available"])
                else:
                    actual_stock = item.remaining_stock
                    is_available = True

                event_snapshots.append(
                    (
                        item.menu_item_id,
                        actual_stock,
                        actual_stock <= 0 or not is_available,
                    )
                )

        await invalidate_menu_cache(self._redis, job.tenant_id)

        timestamp_z = _utc_now_z()
        channel = tables_channel(job.tenant_id)
        for menu_item_id, actual_stock, is_sold_out in event_snapshots:
            await publish_event(
                self._redis,
                channel,
                {
                    "event": "stock_updated",
                    "tenant_id": str(job.tenant_id),
                    "menu_item_id": str(menu_item_id),
                    "stock_qty": actual_stock,
                    "is_sold_out": is_sold_out,
                    "timestamp": timestamp_z,
                },
            )

        self._logger.info(
            "stock_job_processed",
            extra={
                "fields": {
                    "job_id": str(job.job_id),
                    "tenant_id": str(job.tenant_id),
                    "inserted_rows": inserted_rows,
                    "published_events": len(event_snapshots),
                }
            },
        )
        return JobProcessResult(
            job_id=job.job_id,
            tenant_id=job.tenant_id,
            inserted_rows=inserted_rows,
            published_events=len(event_snapshots),
        )

    async def _send_to_dlq(self, payload: dict[str, Any], error: str) -> None:
        try:
            await push_stock_dlq(self._redis, payload, error)
        except Exception as dlq_exc:
            self._logger.error(
                "stock_dlq_push_failed",
                extra={"fields": {"error": str(dlq_exc), "original_error": error}},
            )

    async def process_raw_payload(
        self,
        raw_payload: str | dict[str, Any],
    ) -> JobProcessResult | None:
        """Validate a queued payload, retry transient failures with backoff, or route to DLQ."""
        try:
            decoded: Any = (
                json.loads(raw_payload) if isinstance(raw_payload, str) else dict(raw_payload)
            )
            if not isinstance(decoded, dict):
                raise ValueError("Queued stock deduction job must be a JSON object.")
            job = StockDeductionJob.model_validate(decoded)
        except (json.JSONDecodeError, ValidationError, ValueError, TypeError) as exc:
            self._logger.error(
                "stock_job_poison_payload",
                extra={"fields": {"error": str(exc)}},
            )
            dlq_payload = (
                decoded
                if "decoded" in locals() and isinstance(decoded, dict)
                else {"raw_payload": str(raw_payload)}
            )
            await self._send_to_dlq(dlq_payload, str(exc))
            return None

        current_job = job
        retry_index = 0
        while True:
            try:
                return await self.execute_job(current_job)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if retry_index < len(self._retry_backoff):
                    delay = self._retry_backoff[retry_index]
                    retry_index += 1
                    self._logger.warning(
                        "stock_job_retry_scheduled",
                        extra={
                            "fields": {
                                "job_id": str(current_job.job_id),
                                "tenant_id": str(current_job.tenant_id),
                                "attempt": current_job.attempt,
                                "retry_delay_seconds": delay,
                                "error": str(exc),
                            }
                        },
                    )
                    await self._sleep(delay)
                    current_job = current_job.model_copy(
                        update={"attempt": current_job.attempt + 1}
                    )
                    continue

                self._logger.error(
                    "stock_job_moved_to_dlq",
                    extra={
                        "fields": {
                            "job_id": str(current_job.job_id),
                            "tenant_id": str(current_job.tenant_id),
                            "attempt": current_job.attempt,
                            "error": str(exc),
                        }
                    },
                )
                await self._send_to_dlq(current_job.model_dump(mode="json"), str(exc))
                return None

    async def pop_and_process_once(self) -> bool:
        """Block up to `block_seconds` for one job on `queue:stock_deduction` and process it."""
        result = await self._redis.brpop([STOCK_DEDUCTION_QUEUE], timeout=self._block_seconds)
        self.touch_heartbeat()
        if result is None:
            return False
        _, raw_payload = result
        await self.process_raw_payload(raw_payload)
        self.touch_heartbeat()
        return True

    async def run(self, stop_event: asyncio.Event | None = None) -> None:
        """Continuously consume `queue:stock_deduction` until `stop_event` is signaled."""
        halt = stop_event or asyncio.Event()
        self.touch_heartbeat()
        while not halt.is_set():
            try:
                await self.pop_and_process_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._logger.warning(
                    "stock_worker_poll_error",
                    extra={"fields": {"error": str(exc)}},
                )
                await self._sleep(0.5)


async def run_worker_forever(settings: StockWorkerSettings | None = None) -> None:
    """Bootstrap PostgreSQL + Redis connections and run `StockWorker` until shutdown signal."""
    cfg = settings or StockWorkerSettings()
    logger = configure_json_logging(SERVICE_NAME, cfg.log_level)

    engine: AsyncEngine = create_db_engine(cfg.database_url, echo=False)
    session_factory = create_session_factory(engine)
    redis_client = create_redis_client(cfg.redis_url)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    worker = StockWorker(
        session_factory,
        redis_client,
        block_seconds=cfg.effective_block_seconds,
        retry_backoff=cfg.effective_retry_backoff,
        heartbeat_path=cfg.worker_heartbeat_path,
        logger=logger,
    )

    logger.info(
        "service_started",
        extra={
            "fields": {
                "queue": STOCK_DEDUCTION_QUEUE,
                "app_env": cfg.app_env,
                "heartbeat_path": cfg.worker_heartbeat_path,
                "block_seconds": cfg.effective_block_seconds,
            }
        },
    )
    try:
        await worker.run(stop_event)
    finally:
        worker.clear_heartbeat()
        await close_redis(redis_client)
        await engine.dispose()
        logger.info("service_stopped")


if __name__ == "__main__":
    asyncio.run(run_worker_forever())
