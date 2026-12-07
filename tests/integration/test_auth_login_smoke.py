"""Opt-in live Nginx HTTPS (TLS 1.3) smoke integration test for auth-service."""

from __future__ import annotations

import os

import httpx
import pytest


def _get_live_base_url() -> str:
    base_url = os.getenv("LIVE_TLS_BASE_URL", "").strip().rstrip("/")
    if not base_url:
        pytest.skip("Set LIVE_TLS_BASE_URL (e.g. https://localhost) to run live auth smoke tests.")
    return base_url


@pytest.mark.asyncio
async def test_live_https_login_me_and_logout_across_seeded_tenants() -> None:
    base_url = _get_live_base_url()
    api_base = f"{base_url}/api/v1"
    password = os.getenv("SEED_DEFAULT_PASSWORD", "DemoPass123!")

    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        try:
            health_res = await client.get(f"{api_base}/auth/healthz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live Nginx gateway not reachable at {base_url}: {exc}")

        assert health_res.status_code == 200
        assert health_res.json() == {"status": "ok", "service": "auth-service"}

        bad_res = await client.post(
            f"{api_base}/auth/login",
            json={
                "tenant_slug": "bistro-istanbul",
                "email": "waiter@bistro.local",
                "password": "invalid-password",
            },
        )
        assert bad_res.status_code == 401

        accounts = (
            ("bistro-istanbul", "waiter@bistro.local", "waiter"),
            ("bistro-istanbul", "chef@bistro.local", "chef"),
            ("bistro-istanbul", "cashier@bistro.local", "cashier"),
            ("bistro-istanbul", "manager@bistro.local", "manager"),
            ("aegean-kitchen", "waiter@aegean.local", "waiter"),
            ("aegean-kitchen", "chef@aegean.local", "chef"),
            ("aegean-kitchen", "cashier@aegean.local", "cashier"),
            ("aegean-kitchen", "manager@aegean.local", "manager"),
        )

        for tenant_slug, email, expected_role in accounts:
            login_res = await client.post(
                f"{api_base}/auth/login",
                json={
                    "tenant_slug": tenant_slug,
                    "email": email,
                    "password": password,
                },
            )
            assert login_res.status_code == 200
            body = login_res.json()
            assert body["user"]["tenant_slug"] == tenant_slug
            assert body["user"]["email"] == email
            assert body["user"]["role"] == expected_role

            me_res = await client.get(
                f"{api_base}/auth/me",
                headers={"Authorization": f"Bearer {body['access_token']}"},
            )
            assert me_res.status_code == 200
            assert me_res.json()["email"] == email

            logout_res = await client.post(
                f"{api_base}/auth/logout",
                headers={"Authorization": f"Bearer {body['access_token']}"},
                json={"refresh_token": body["refresh_token"]},
            )
            assert logout_res.status_code == 204

            revoked_me = await client.get(
                f"{api_base}/auth/me",
                headers={"Authorization": f"Bearer {body['access_token']}"},
            )
            assert revoked_me.status_code == 401
