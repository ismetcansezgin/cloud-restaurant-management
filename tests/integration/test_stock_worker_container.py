"""Live integration tests verifying Day 10 stock-worker container and health probe."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess

import pytest
from infra.docker.worker_healthcheck import check_worker_dependencies


def _inspect_container(name: str) -> dict | None:
    if shutil.which("docker") is None:
        return None
    proc = subprocess.run(
        ["docker", "inspect", name],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    data = json.loads(proc.stdout)
    return data[0] if data else None


@pytest.mark.asyncio
async def test_stock_worker_health_probe_and_live_container_state() -> None:
    database_url = os.getenv("DATABASE_URL", "").strip()
    redis_url = os.getenv("REDIS_URL", "").strip()
    if not database_url or not redis_url:
        pytest.skip("Set DATABASE_URL and REDIS_URL to run live stock-worker dependency checks.")

    checks = await check_worker_dependencies(
        redis_url=redis_url,
        database_url=database_url,
        timeout_seconds=5.0,
    )
    assert checks == {"redis": True, "postgres": True}, f"Worker dependencies unhealthy: {checks}"

    # When running against the live Docker Compose stack (e.g. CI live-stack-smoke),
    # confirm the stock-worker container is running, configured with unless-stopped, and healthy.
    info = await asyncio.to_thread(_inspect_container, "restaurant-stock-worker")
    if info is None:
        return

    assert info["State"]["Running"] is True, f"stock-worker not running: {info['State']}"
    assert info["HostConfig"]["RestartPolicy"]["Name"] == "unless-stopped"

    health = info["State"].get("Health", {})
    status = health.get("Status")
    if status == "starting":
        for _ in range(15):
            await asyncio.sleep(2.0)
            refreshed = await asyncio.to_thread(_inspect_container, "restaurant-stock-worker")
            assert refreshed is not None
            status = refreshed["State"].get("Health", {}).get("Status")
            if status != "starting":
                break
    assert status == "healthy", f"Expected restaurant-stock-worker healthy, got {status!r}"
