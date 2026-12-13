"""Unit tests for Day 10 services/stock-worker/worker.py and Dockerfile contract."""

from __future__ import annotations

import importlib
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID, uuid4

import pytest
from tests.conftest import InMemoryRedis

from shared.redis_client import (
    STOCK_DEDUCTION_DLQ,
    STOCK_DEDUCTION_QUEUE,
    menu_cache_key,
    tables_channel,
)

ROOT_DIR = Path(__file__).resolve().parents[2]
WORKER_DIR = ROOT_DIR / "services" / "stock-worker"


def _load_worker_module() -> ModuleType:
    if "worker" in sys.modules:
        sys.modules.pop("worker", None)
    sys.path.insert(0, str(WORKER_DIR))
    try:
        return importlib.import_module("worker")
    finally:
        if sys.path and sys.path[0] == str(WORKER_DIR):
            sys.path.pop(0)


class _MappingResult:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self._row = row

    def mappings(self) -> _MappingResult:
        return self

    def first(self) -> dict[str, Any] | None:
        return self._row


class _RowResult:
    def __init__(self, row: tuple[Any, ...] | None) -> None:
        self._row = row

    def first(self) -> tuple[Any, ...] | None:
        return self._row


class _FakeWorkerSession:
    """In-memory AsyncSession double tracking RLS tenant_id and idempotent ledger inserts."""

    def __init__(
        self,
        *,
        item_states: dict[UUID, tuple[int, bool]],
        ledger_keys: set[tuple[UUID, UUID]],
        bound_tenants: list[str],
        fail_on_execute: Exception | None = None,
    ) -> None:
        self._item_states = item_states
        self._ledger_keys = ledger_keys
        self._bound_tenants = bound_tenants
        self._fail_on_execute = fail_on_execute
        self.inserted_rows: list[dict[str, Any]] = []

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        sql_text = str(statement)
        args = params or {}

        if "set_config('app.tenant_id'" in sql_text:
            self._bound_tenants.append(str(args["tenant_id"]))
            return _RowResult(None)

        if self._fail_on_execute is not None:
            raise self._fail_on_execute

        if "INSERT INTO stock_ledger" in sql_text:
            key = (UUID(str(args["job_id"])), UUID(str(args["menu_item_id"])))
            if key in self._ledger_keys:
                return _RowResult(None)
            self._ledger_keys.add(key)
            self.inserted_rows.append(dict(args))
            return _RowResult((args["id"],))

        if "FROM menu_items" in sql_text:
            item_id = UUID(str(args["menu_item_id"]))
            state = self._item_states.get(item_id)
            if state is None:
                return _MappingResult(None)
            return _MappingResult({"stock_qty": state[0], "is_available": state[1]})

        raise AssertionError(f"Unexpected SQL statement in worker unit test: {sql_text}")


def _make_session_factory(
    *,
    item_states: dict[UUID, tuple[int, bool]],
    fail_on_execute: Exception | None = None,
) -> tuple[Any, set[tuple[UUID, UUID]], list[str], list[_FakeWorkerSession]]:
    ledger_keys: set[tuple[UUID, UUID]] = set()
    bound_tenants: list[str] = []
    sessions: list[_FakeWorkerSession] = []

    class _Factory:
        def __call__(self) -> Any:
            @asynccontextmanager
            async def _ctx():
                session = _FakeWorkerSession(
                    item_states=item_states,
                    ledger_keys=ledger_keys,
                    bound_tenants=bound_tenants,
                    fail_on_execute=fail_on_execute,
                )
                sessions.append(session)

                @asynccontextmanager
                async def _begin():
                    yield

                session.begin = _begin  # type: ignore[attr-defined]
                yield session

            return _ctx()

    return _Factory(), ledger_keys, bound_tenants, sessions


@pytest.mark.asyncio
async def test_stock_worker_processes_job_idempotently_and_publishes_events() -> None:
    worker_mod = _load_worker_module()
    tenant_id = uuid4()
    order_id = uuid4()
    job_id = uuid4()
    sold_out_item = uuid4()
    in_stock_item = uuid4()

    factory, ledger_keys, bound_tenants, sessions = _make_session_factory(
        item_states={
            sold_out_item: (0, True),
            in_stock_item: (7, True),
        }
    )
    redis = InMemoryRedis()
    await redis.set(menu_cache_key(tenant_id), "cached-menu", ex=300)

    worker = worker_mod.StockWorker(factory, redis)
    payload = {
        "job_id": str(job_id),
        "tenant_id": str(tenant_id),
        "order_id": str(order_id),
        "items": [
            {"menu_item_id": str(sold_out_item), "quantity": 2, "remaining_stock": 0},
            {"menu_item_id": str(in_stock_item), "quantity": 1, "remaining_stock": 7},
        ],
        "created_at": "2026-12-12T10:00:00Z",
        "attempt": 1,
    }

    first_res = await worker.process_raw_payload(json.dumps(payload))
    assert first_res is not None
    assert first_res.inserted_rows == 2
    assert first_res.published_events == 2
    assert bound_tenants == [str(tenant_id)]
    assert len(ledger_keys) == 2
    assert sessions[0].inserted_rows[0]["delta_qty"] == -2
    assert sessions[0].inserted_rows[1]["delta_qty"] == -1
    assert await redis.get(menu_cache_key(tenant_id)) is None

    published = [(ch, json.loads(raw)) for ch, raw in redis.published]
    assert len(published) == 2
    assert all(ch == tables_channel(tenant_id) for ch, _ in published)
    assert published[0][1]["event"] == "stock_updated"
    assert published[0][1]["menu_item_id"] == str(sold_out_item)
    assert published[0][1]["stock_qty"] == 0
    assert published[0][1]["is_sold_out"] is True
    assert published[1][1]["menu_item_id"] == str(in_stock_item)
    assert published[1][1]["stock_qty"] == 7
    assert published[1][1]["is_sold_out"] is False

    # Replaying the exact same job must be idempotent (0 new ledger inserts, nothing in DLQ).
    replay_res = await worker.process_raw_payload(payload)
    assert replay_res is not None
    assert replay_res.inserted_rows == 0
    assert len(ledger_keys) == 2
    assert redis.queues.get(STOCK_DEDUCTION_DLQ, []) == []


@pytest.mark.asyncio
async def test_stock_worker_retries_with_exponential_backoff_and_succeeds() -> None:
    worker_mod = _load_worker_module()
    tenant_id = uuid4()
    item_id = uuid4()
    job_id = uuid4()
    attempts = 0
    sleeps: list[float] = []

    class _FlakySession(_FakeWorkerSession):
        async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
            nonlocal attempts
            if "INSERT INTO stock_ledger" in str(statement):
                attempts += 1
                if attempts < 3:
                    raise RuntimeError("transient PG deadlock")
            return await super().execute(statement, params)

    ledger_keys: set[tuple[UUID, UUID]] = set()
    bound: list[str] = []

    class _FlakyFactory:
        def __call__(self) -> Any:
            @asynccontextmanager
            async def _ctx():
                session = _FlakySession(
                    item_states={item_id: (4, True)},
                    ledger_keys=ledger_keys,
                    bound_tenants=bound,
                )

                @asynccontextmanager
                async def _begin():
                    yield

                session.begin = _begin  # type: ignore[attr-defined]
                yield session

            return _ctx()

    async def _fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    redis = InMemoryRedis()
    worker = worker_mod.StockWorker(_FlakyFactory(), redis, sleep_fn=_fake_sleep)
    res = await worker.process_raw_payload(
        {
            "job_id": str(job_id),
            "tenant_id": str(tenant_id),
            "items": [{"menu_item_id": str(item_id), "quantity": 1, "remaining_stock": 4}],
        }
    )

    assert res is not None
    assert res.inserted_rows == 1
    assert attempts == 3
    assert sleeps == [1.0, 4.0]
    assert redis.queues.get(STOCK_DEDUCTION_DLQ, []) == []


@pytest.mark.asyncio
async def test_stock_worker_moves_exhausted_job_to_dlq_after_3_retries() -> None:
    worker_mod = _load_worker_module()
    factory, _, _, _ = _make_session_factory(
        item_states={},
        fail_on_execute=ConnectionError("PostgreSQL unavailable"),
    )
    sleeps: list[float] = []

    async def _fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    redis = InMemoryRedis()
    worker = worker_mod.StockWorker(factory, redis, sleep_fn=_fake_sleep)
    job_id = uuid4()
    res = await worker.process_raw_payload(
        {
            "job_id": str(job_id),
            "tenant_id": str(uuid4()),
            "items": [{"menu_item_id": str(uuid4()), "quantity": 2, "remaining_stock": 3}],
        }
    )

    assert res is None
    assert sleeps == [1.0, 4.0, 16.0]
    dlq_items = redis.queues.get(STOCK_DEDUCTION_DLQ, [])
    assert len(dlq_items) == 1
    dlq_payload = json.loads(dlq_items[0])
    assert dlq_payload["job_id"] == str(job_id)
    assert dlq_payload["attempt"] == 4
    assert "PostgreSQL unavailable" in dlq_payload["last_error"]
    assert dlq_payload["failed_at"].endswith("Z")


@pytest.mark.asyncio
async def test_stock_worker_routes_poison_payloads_to_dlq_immediately() -> None:
    worker_mod = _load_worker_module()
    factory, _, _, _ = _make_session_factory(item_states={})
    sleeps: list[float] = []

    async def _fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    redis = InMemoryRedis()
    worker = worker_mod.StockWorker(factory, redis, sleep_fn=_fake_sleep)

    assert await worker.process_raw_payload("{broken-json") is None
    assert await worker.process_raw_payload({"job_id": "not-a-uuid"}) is None
    assert sleeps == []
    assert len(redis.queues.get(STOCK_DEDUCTION_DLQ, [])) == 2


@pytest.mark.asyncio
async def test_stock_worker_pop_and_process_once_and_heartbeat(tmp_path: Path) -> None:
    worker_mod = _load_worker_module()
    tenant_id = uuid4()
    item_id = uuid4()
    heartbeat_file = tmp_path / "heartbeat"

    factory, ledger_keys, _, _ = _make_session_factory(item_states={item_id: (0, True)})
    redis = InMemoryRedis()
    worker = worker_mod.StockWorker(
        factory,
        redis,
        block_seconds=1,
        heartbeat_path=heartbeat_file,
    )

    assert await worker.pop_and_process_once() is False
    assert heartbeat_file.exists()

    await redis.lpush(
        STOCK_DEDUCTION_QUEUE,
        json.dumps(
            {
                "job_id": str(uuid4()),
                "tenant_id": str(tenant_id),
                "items": [{"menu_item_id": str(item_id), "quantity": 1, "remaining_stock": 0}],
            }
        ),
    )
    assert await worker.pop_and_process_once() is True
    assert len(ledger_keys) == 1
    assert redis.queues[STOCK_DEDUCTION_QUEUE] == []


def test_stock_worker_dockerfile_contract() -> None:
    dockerfile_text = (WORKER_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "ARG BASE_IMAGE=restaurant-saas-base:dev" in dockerfile_text
    assert 'SERVICE_MODE="worker"' in dockerfile_text
    assert 'WORKER_MODULE="worker"' in dockerfile_text
    assert "USER appuser" in dockerfile_text
    assert "HEALTHCHECK" in dockerfile_text


def test_stock_worker_settings_honor_compose_env_overrides() -> None:
    worker_mod = _load_worker_module()

    defaults = worker_mod.StockWorkerSettings()
    assert defaults.effective_block_seconds == 5
    assert defaults.effective_retry_backoff == (1.0, 4.0, 16.0)

    overridden = worker_mod.StockWorkerSettings(
        stock_worker_poll_seconds=7,
        stock_worker_max_retries=2,
    )
    assert overridden.effective_block_seconds == 7
    assert overridden.effective_retry_backoff == (1.0, 4.0)
