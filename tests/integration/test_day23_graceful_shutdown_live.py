"""Day 23 live integration tests for order-service & realtime-gateway graceful shutdown."""

from __future__ import annotations

import asyncio
import importlib
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import yaml
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis, IsolatedTestDB

from shared.models import MenuItem, Order, RestaurantTable, Tenant, User, UserRole
from shared.security import create_access_token

ROOT_DIR = Path(__file__).resolve().parents[2]


def _load_service(service_dir: str, settings_attr: str) -> tuple[ModuleType, ModuleType, type[Any]]:
    service_path = str(ROOT_DIR / "services" / service_dir)
    for name in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
        sys.modules.pop(name, None)
    sys.path.insert(0, service_path)
    try:
        config_mod = importlib.import_module("app.config")
        main_mod = importlib.import_module("app.main")
        return config_mod, main_mod, getattr(config_mod, settings_attr)
    finally:
        if sys.path and sys.path[0] == service_path:
            sys.path.pop(0)


def _run_kubectl_kustomize() -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["kubectl", "kustomize", str(ROOT_DIR / "k8s" / "base")],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.asyncio
async def test_in_flight_order_commits_during_shutdown_drain_without_loss(
    seeded_isolated_db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> None:
    _, main_mod, settings_cls = _load_service("order-service", "OrderServiceSettings")
    settings = settings_cls(
        _env_file=None,
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
        order_shutdown_drain_timeout_seconds=5.0,
    )

    async with seeded_isolated_db.admin_session_factory() as session:
        tenant = (
            await session.execute(select(Tenant).where(Tenant.slug == "bistro-istanbul"))
        ).scalar_one()
        waiter = (
            await session.execute(
                select(User).where(User.tenant_id == tenant.id, User.role == UserRole.WAITER)
            )
        ).scalar_one()
        table = (
            await session.execute(
                select(RestaurantTable).where(
                    RestaurantTable.tenant_id == tenant.id,
                    RestaurantTable.table_number == 1,
                )
            )
        ).scalar_one()
        item = (
            await session.execute(
                select(MenuItem).where(
                    MenuItem.tenant_id == tenant.id,
                    MenuItem.stock_qty > 5,
                )
            )
        ).scalars().first()
        assert item is not None

    token = create_access_token(
        user_id=waiter.id,
        tenant_id=tenant.id,
        role=UserRole.WAITER,
        settings=settings,
    )
    app = main_mod.create_app(
        settings,
        redis_client=fake_redis,
        db_engine=seeded_isolated_db.app_engine,
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        order_task = asyncio.create_task(
            client.post(
                "/api/v1/orders",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Idempotency-Key": str(uuid4()),
                },
                json={
                    "table_id": str(table.id),
                    "items": [{"menu_item_id": str(item.id), "quantity": 1}],
                },
            )
        )
        # Begin shutdown drain concurrently while the order transaction runs.
        await asyncio.sleep(0.01)
        drained_cleanly, remaining = await main_mod.drain_in_flight_requests(
            app, timeout_seconds=5.0
        )
        order_resp = await order_task

        assert drained_cleanly is True
        assert remaining == 0
        assert order_resp.status_code == 201, order_resp.text
        created_order_id = order_resp.json()["order_id"]

        ready_res = await client.get("/api/v1/orders/readyz")
        assert ready_res.status_code == 503
        assert ready_res.json()["status"] == "shutting_down"

    # Confirm the order row is durably committed in PostgreSQL (zero dropped orders).
    async with seeded_isolated_db.tenant_session(tenant.id) as session:
        persisted = (
            await session.execute(select(Order).where(Order.id == UUID(created_order_id)))
        ).scalar_one_or_none()
        assert persisted is not None
        assert str(persisted.table_id) == str(table.id)


@pytest.mark.asyncio
async def test_live_tls_probes_and_kustomize_graceful_shutdown_manifests(
    live_tls_base_url: str,
) -> None:
    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        try:
            order_ready = await client.get(f"{live_tls_base_url}/api/v1/orders/readyz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live Nginx gateway not reachable at {live_tls_base_url}: {exc}")

        assert order_ready.status_code == 200, order_ready.text
        ws_ready = await client.get(f"{live_tls_base_url}/ws/readyz")
        assert ws_ready.status_code == 200, ws_ready.text

    if shutil.which("kubectl") is None:
        return

    proc = await asyncio.to_thread(_run_kubectl_kustomize)
    assert proc.returncode == 0, f"kubectl kustomize failed: {proc.stderr}"
    docs = [doc for doc in yaml.safe_load_all(proc.stdout) if doc]
    deployments = {
        doc["metadata"]["name"]: doc for doc in docs if doc.get("kind") == "Deployment"
    }
    for svc_name in ("order-service", "realtime-gateway"):
        pod_spec = deployments[svc_name]["spec"]["template"]["spec"]
        assert pod_spec["terminationGracePeriodSeconds"] == 45
        pre_stop = pod_spec["containers"][0]["lifecycle"]["preStop"]["exec"]["command"]
        assert pre_stop == ["/bin/sh", "-c", "sleep 5"]
