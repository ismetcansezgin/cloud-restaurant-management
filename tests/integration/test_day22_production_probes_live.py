"""Day 22 live integration test: production /healthz and /readyz probes over Nginx TLS 1.3.

Verifies all gateway and HTTP microservice `/healthz` + `/readyz` probes respond `200 OK`
behind the hardened non-root Nginx TLS 1.3 gateway (`https://localhost`).
"""

from __future__ import annotations

from urllib.parse import urlparse

import httpx
import pytest


@pytest.mark.asyncio
async def test_day22_all_gateway_and_service_healthz_readyz_probes_pass_live(
    live_tls_base_url: str,
) -> None:
    parsed = urlparse(live_tls_base_url)
    if parsed.scheme != "https" or not parsed.netloc:
        pytest.skip(f"LIVE_TLS_BASE_URL must be HTTPS, got {live_tls_base_url!r}")

    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        try:
            gw_health = await client.get(f"{live_tls_base_url}/healthz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live Nginx gateway not reachable at {live_tls_base_url}: {exc}")
        assert gw_health.status_code == 200
        assert gw_health.json()["status"] == "ok"

        gw_ready = await client.get(f"{live_tls_base_url}/readyz")
        assert gw_ready.status_code == 200, gw_ready.text
        assert gw_ready.json()["status"] == "ok"
        assert gw_ready.json()["service"] == "nginx-gateway"

        probe_matrix: tuple[tuple[str, str, str], ...] = (
            ("auth-service", "/api/v1/auth/healthz", "/api/v1/auth/readyz"),
            ("menu-stock-service", "/api/v1/menu/healthz", "/api/v1/menu/readyz"),
            ("order-service", "/api/v1/orders/healthz", "/api/v1/orders/readyz"),
            ("billing-reports-service", "/api/v1/bills/healthz", "/api/v1/bills/readyz"),
            ("realtime-gateway", "/ws/healthz", "/ws/readyz"),
        )
        for expected_service, health_path, ready_path in probe_matrix:
            h_res = await client.get(f"{live_tls_base_url}{health_path}")
            assert h_res.status_code == 200, f"{health_path}: {h_res.status_code} {h_res.text}"
            h_body = h_res.json()
            assert h_body["status"] == "ok"
            assert h_body["service"] == expected_service

            r_res = await client.get(f"{live_tls_base_url}{ready_path}")
            assert r_res.status_code == 200, f"{ready_path}: {r_res.status_code} {r_res.text}"
            r_body = r_res.json()
            assert r_body["status"] == "ok"
            assert r_body["service"] == expected_service
            assert r_body.get("checks"), f"{ready_path} missing dependency checks"
            assert all(r_body["checks"].values()), f"{ready_path} failed checks: {r_body['checks']}"
