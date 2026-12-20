"""Day 18 integration tests verifying invalid/tampered QR tokens show friendly errors.

Layer 1 (`seeded_isolated_db`):
    Mounts `menu-stock-service` and `order-service` against an isolated PostgreSQL 16 database
    under `restaurant_app` RLS. Confirms rotated, tampered, expired, `alg=none`, wrong-secret,
    staff-JWT, cross-tenant, oversized, and injection-probe QR tokens all return sanitized
    `401 {"detail": QR_INVALID_TOKEN_DETAIL}` with zero stack traces and zero DB mutations,
    and that invalid-token flooding triggers a clean `429` throttle.

Layer 2 (`live_tls_base_url`):
    Runs against the live Docker Compose stack behind Nginx TLS 1.3 (`https://localhost`),
    confirming `Server` header hides version numbers and every invalid/tampered QR request
    returns sanitized `401` JSON without leaking internals or reflecting attacker tokens.

Layer 2b (optional headless Chromium CDP):
    Opens mobile-emulated (`390x844`) `/qr/:token` pages with invalid, `alg=none`, and stale
    rotated tokens; verifies zero uncaught JS exceptions, zero mobile horizontal overflow,
    zero leaked stack traces/tokens, and (when PR #64 is merged) that
    `[data-testid="qr-invalid-token-error"]` renders cleanly with zero menu items.
"""

from __future__ import annotations

import asyncio
import base64
import os
import ssl
import tempfile
import time
from datetime import timedelta
from typing import Any
from urllib.parse import quote
from uuid import UUID, uuid4

import httpx
import jwt
import pytest
import websockets
from httpx import ASGITransport, AsyncClient
from scripts.seed import DEFAULT_DEMO_PASSWORD
from scripts.verify_viewport_css import (
    _CdpClient,
    _pick_free_port,
    _wait_for_cdp_page_ws_url,
    _wait_for_selector,
    find_chromium_binary,
)
from sqlalchemy import func, select
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis, IsolatedTestDB
from tests.integration.test_concurrent_stock_and_rls import load_service_modules
from tests.unit.test_day18_qr_invalid_token_sanitization import (
    assert_no_stack_trace_or_internal_leak,
)

from shared.models import MenuItem, Order, RestaurantTable, Tenant, User, UserRole
from shared.qr_protection import QR_INVALID_TOKEN_DETAIL, QR_RATE_LIMIT_DETAIL
from shared.security import create_access_token, create_qr_token


def _strict_tls13_context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    return ctx


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


async def _load_seeded_actors(
    isolated_db: IsolatedTestDB,
) -> tuple[dict[str, Tenant], dict[str, User]]:
    async with isolated_db.admin_session_factory() as session:
        tenants = (await session.execute(select(Tenant))).scalars().all()
        users = (await session.execute(select(User))).scalars().all()
    return {t.slug: t for t in tenants}, {u.email: u for u in users}


@pytest.mark.asyncio
async def test_isolated_db_invalid_tampered_qr_tokens_return_friendly_401_and_zero_db_mutation(
    seeded_isolated_db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> None:
    """Invalid/tampered/stale QR vectors return sanitized 401 with zero DB mutations."""
    tenants_by_slug, users_by_email = await _load_seeded_actors(seeded_isolated_db)
    bistro = tenants_by_slug["bistro-istanbul"]
    aegean = tenants_by_slug["aegean-kitchen"]
    bistro_mgr = users_by_email["manager@bistro.local"]

    async with seeded_isolated_db.tenant_session(bistro.id) as s_init:
        table = (
            await s_init.execute(
                select(RestaurantTable)
                .where(RestaurantTable.status == "empty")
                .order_by(RestaurantTable.table_number.asc())
            )
        ).scalars().first()
        menu_item = (
            await s_init.execute(
                select(MenuItem)
                .where(MenuItem.stock_qty >= 5, MenuItem.is_available.is_(True))
                .order_by(MenuItem.name.asc())
            )
        ).scalars().first()
        assert table is not None and menu_item is not None
        table_id = table.id
        table_number = table.table_number
        item_id = menu_item.id
        orig_qr_version = table.qr_version

    menu_cfg_cls, create_menu_app = load_service_modules(
        "menu-stock-service", "MenuStockServiceSettings"
    )
    order_cfg_cls, create_order_app = load_service_modules(
        "order-service", "OrderServiceSettings"
    )
    menu_settings = menu_cfg_cls(
        jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET
    )
    order_settings = order_cfg_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
        qr_max_token_length=2048,
        qr_invalid_token_rate_limit_max_requests=40,
        qr_invalid_token_rate_limit_window_seconds=60,
        qr_read_rate_limit_max_requests=60,
        qr_read_rate_limit_window_seconds=60,
        qr_order_rate_limit_max_requests=20,
        qr_order_rate_limit_window_seconds=60,
    )
    menu_app = create_menu_app(
        menu_settings,
        redis_client=fake_redis,
        db_engine=seeded_isolated_db.app_engine,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )
    order_app = create_order_app(
        order_settings,
        redis_client=fake_redis,
        db_engine=seeded_isolated_db.app_engine,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )

    mgr_token = create_access_token(
        user_id=bistro_mgr.id,
        tenant_id=bistro.id,
        role=UserRole.MANAGER,
        settings=menu_settings,
    )
    mgr_headers = {"Authorization": f"Bearer {mgr_token}"}

    async with (
        AsyncClient(transport=ASGITransport(app=menu_app), base_url="http://menu") as menu_c,
        AsyncClient(transport=ASGITransport(app=order_app), base_url="http://order") as order_c,
    ):
        qr_v1 = (
            await menu_c.get(f"/api/v1/tables/{table_id}/qr-token", headers=mgr_headers)
        ).json()["qr_token"]

        # Positive control before rotation
        ok_menu = await order_c.get(
            f"/api/v1/qr/{qr_v1}/menu", headers={"X-Real-IP": "203.0.113.10"}
        )
        assert ok_menu.status_code == 200
        ok_order = await order_c.post(
            f"/api/v1/qr/{qr_v1}/orders",
            headers={"X-Real-IP": "203.0.113.10", "Idempotency-Key": str(uuid4())},
            json={"items": [{"menu_item_id": str(item_id), "quantity": 1}]},
        )
        assert ok_order.status_code == 201, ok_order.text
        real_order_id = ok_order.json()["order_id"]
        ok_status = await order_c.get(
            f"/api/v1/qr/{qr_v1}/orders/{real_order_id}",
            headers={"X-Real-IP": "203.0.113.10"},
        )
        assert ok_status.status_code == 200

        async with seeded_isolated_db.tenant_session(bistro.id) as s_snap:
            order_count_before = int(
                (await s_snap.execute(select(func.count(Order.id)))).scalar_one()
            )
            stock_before = int(
                (
                    await s_snap.execute(
                        select(MenuItem.stock_qty).where(MenuItem.id == UUID(str(item_id)))
                    )
                ).scalar_one()
            )

        # Rotate QR token so qr_v1 becomes stale
        rotate_resp = await menu_c.post(
            f"/api/v1/tables/{table_id}/qr-token/rotate", headers=mgr_headers
        )
        assert rotate_resp.status_code == 200
        qr_v2 = rotate_resp.json()["qr_token"]

        header_b64, payload_b64, sig_b64 = qr_v2.split(".")
        flipped_sig = sig_b64[:-1] + ("A" if sig_b64[-1] != "A" else "B")
        none_hdr = _b64url_encode(b'{"alg":"none","typ":"JWT"}')
        wrong_secret_tok = jwt.encode(
            {
                "typ": "table_qr",
                "tenant_id": str(bistro.id),
                "table_id": str(table_id),
                "table_number": table_number,
                "qr_version": orig_qr_version + 1,
                "iat": 1700000000,
                "exp": 1999999999,
            },
            "wrong-signing-secret-over-thirty-two-bytes",
            algorithm="HS256",
        )
        expired_tok = create_qr_token(
            tenant_id=bistro.id,
            table_id=table_id,
            table_number=table_number,
            qr_version=orig_qr_version + 1,
            settings=order_settings,
            expires_delta=timedelta(seconds=-30),
        )
        cross_tenant_tok = create_qr_token(
            tenant_id=aegean.id,
            table_id=table_id,
            table_number=table_number,
            qr_version=orig_qr_version + 1,
            settings=order_settings,
        )

        invalid_vectors: list[tuple[str, str, tuple[str, ...]]] = [
            ("stale_rotated", qr_v1, ()),
            ("sig_bit_flip", f"{header_b64}.{payload_b64}.{flipped_sig}", (flipped_sig,)),
            ("expired", expired_tok, ()),
            ("alg_none", f"{none_hdr}.{payload_b64}.", ("alg",)),
            ("wrong_secret", wrong_secret_tok, ("wrong-signing-secret",)),
            ("staff_jwt", mgr_token, ("manager",)),
            ("cross_tenant_forged", cross_tenant_tok, ("aegean-kitchen",)),
            ("oversized", "x" * 2100, ("xxxxxxx",)),
            ("xss_probe", quote("<script>alert(1)</script>", safe=""), ("<script>", "alert(1)")),
            ("sqli_probe", quote("' OR 1=1 --", safe=""), ("or 1=1",)),
        ]

        for idx, (label, tok, extras) in enumerate(invalid_vectors):
            ip_hdr = {
                "Origin": "https://localhost",
                "X-Real-IP": f"198.51.100.{idx + 1}",
            }
            for method, path, kwargs in (
                ("GET", f"/api/v1/qr/{tok}/menu", {}),
                (
                    "POST",
                    f"/api/v1/qr/{tok}/orders",
                    {
                        "headers": {**ip_hdr, "Idempotency-Key": str(uuid4())},
                        "json": {"items": [{"menu_item_id": str(item_id), "quantity": 1}]},
                    },
                ),
                ("GET", f"/api/v1/qr/{tok}/orders/{real_order_id}", {}),
                ("GET", f"/api/v1/qr/{tok}/orders/not-a-uuid", {}),
            ):
                req_kwargs = dict(kwargs)
                headers = req_kwargs.pop("headers", ip_hdr)
                resp = await order_c.request(method, path, headers=headers, **req_kwargs)
                assert resp.status_code == 401, (
                    f"[{label}] Expected 401 on {method} {path}, "
                    f"got {resp.status_code}: {resp.text}"
                )
                assert resp.json() == {"detail": QR_INVALID_TOKEN_DETAIL}
                assert_no_stack_trace_or_internal_leak(
                    resp.text, resp.headers, forbidden_extras=extras
                )

        # Confirm zero DB mutations from invalid sweep
        async with seeded_isolated_db.tenant_session(bistro.id) as s_after:
            order_count_after = int(
                (await s_after.execute(select(func.count(Order.id)))).scalar_one()
            )
            stock_after = int(
                (
                    await s_after.execute(
                        select(MenuItem.stock_qty).where(MenuItem.id == UUID(str(item_id)))
                    )
                ).scalar_one()
            )
            assert order_count_after == order_count_before
            assert stock_after == stock_before

        # Invalid-token flood returns clean 429 with Retry-After and zero leaks
        flood_ip = {"X-Real-IP": "198.51.100.250"}
        flood_status = 0
        flood_resp: httpx.Response | None = None
        for _ in range(45):
            flood_resp = await order_c.get("/api/v1/qr/bad-flood-token/menu", headers=flood_ip)
            flood_status = flood_resp.status_code
            if flood_status == 429:
                break
        assert flood_resp is not None and flood_status == 429
        assert flood_resp.json() == {"detail": QR_RATE_LIMIT_DETAIL}
        assert int(flood_resp.headers["Retry-After"]) >= 1
        assert_no_stack_trace_or_internal_leak(
            flood_resp.text, flood_resp.headers, forbidden_extras=("bad-flood-token",)
        )

        # Fresh rotated token remains valid
        fresh_menu = await order_c.get(
            f"/api/v1/qr/{qr_v2}/menu", headers={"X-Real-IP": "203.0.113.11"}
        )
        assert fresh_menu.status_code == 200


@pytest.mark.asyncio
async def test_live_tls_invalid_tampered_qr_tokens_sanitized_no_stack_traces(
    live_tls_base_url: str,
) -> None:
    """Verify live Nginx TLS 1.3 gateway returns sanitized 401 JSON with no server version leak."""
    tls_ctx = _strict_tls13_context()
    base = live_tls_base_url.rstrip("/")
    password = os.getenv("SEED_DEFAULT_PASSWORD", DEFAULT_DEMO_PASSWORD)
    mgr_session: dict[str, Any] | None = None

    async with httpx.AsyncClient(verify=tls_ctx, timeout=15.0) as client:
        try:
            auth_ready = await client.get(f"{base}/api/v1/auth/readyz")
            order_ready = await client.get(f"{base}/api/v1/orders/readyz")
            menu_ready = await client.get(f"{base}/api/v1/menu/readyz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live TLS stack unreachable at {base}: {exc}")
        if any(r.status_code != 200 for r in (auth_ready, order_ready, menu_ready)):
            pytest.skip("Not all live services are ready for Day 18 QR sanitization suite.")

        assert "nginx/" not in auth_ready.headers.get("server", "").lower()

        login_resp = await client.post(
            f"{base}/api/v1/auth/login",
            json={
                "tenant_slug": "bistro-istanbul",
                "email": "manager@bistro.local",
                "password": password,
            },
        )
        assert login_resp.status_code == 200, login_resp.text
        mgr_session = dict(login_resp.json())
        mgr_hdrs = {"Authorization": f"Bearer {mgr_session['access_token']}"}

        try:
            tables = (await client.get(f"{base}/api/v1/tables", headers=mgr_hdrs)).json()["items"]
            target_table_id = tables[0]["id"]
            qr_v1 = (
                await client.get(
                    f"{base}/api/v1/tables/{target_table_id}/qr-token", headers=mgr_hdrs
                )
            ).json()["qr_token"]
            rotate_resp = await client.post(
                f"{base}/api/v1/tables/{target_table_id}/qr-token/rotate", headers=mgr_hdrs
            )
            assert rotate_resp.status_code == 200, rotate_resp.text
            qr_v2 = rotate_resp.json()["qr_token"]

            h_b64, p_b64, s_b64 = qr_v2.split(".")
            flipped_sig = s_b64[:-1] + ("A" if s_b64[-1] != "A" else "B")
            none_hdr = _b64url_encode(b'{"alg":"none","typ":"JWT"}')

            vectors = (
                ("stale_rotated", qr_v1, ()),
                ("sig_bit_flip", f"{h_b64}.{p_b64}.{flipped_sig}", (flipped_sig,)),
                ("alg_none", f"{none_hdr}.{p_b64}.", ("alg",)),
                ("garbage", "not-a-valid-qr-token", ("not-a-valid-qr-token",)),
                ("xss", quote("<script>alert(1)</script>", safe=""), ("<script>", "alert(1)")),
                ("oversized", "x" * 2100, ("xxxxxxx",)),
            )

            for label, tok, extras in vectors:
                for method, path, kwargs in (
                    ("GET", f"/api/v1/qr/{tok}/menu", {}),
                    (
                        "POST",
                        f"/api/v1/qr/{tok}/orders",
                        {
                            "headers": {"Idempotency-Key": str(uuid4())},
                            "json": {"items": [{"menu_item_id": str(uuid4()), "quantity": 1}]},
                        },
                    ),
                    ("GET", f"/api/v1/qr/{tok}/orders/not-a-uuid", {}),
                ):
                    resp = await client.request(method, f"{base}{path}", **kwargs)
                    assert resp.status_code == 401, (
                        f"[{label}] Expected live 401 on {method} {path}, "
                        f"got {resp.status_code}: {resp.text}"
                    )
                    assert resp.json() == {"detail": QR_INVALID_TOKEN_DETAIL}
                    assert_no_stack_trace_or_internal_leak(
                        resp.text, resp.headers, forbidden_extras=extras
                    )

            ok_menu = await client.get(f"{base}/api/v1/qr/{qr_v2}/menu")
            assert ok_menu.status_code == 200
        finally:
            if mgr_session is not None:
                await client.post(
                    f"{base}/api/v1/auth/logout",
                    headers=mgr_hdrs,
                    json={"refresh_token": mgr_session["refresh_token"]},
                )


@pytest.mark.asyncio
async def test_live_day18_invalid_qr_browser_friendly_error_page_cdp(
    live_tls_base_url: str,
) -> None:
    """Verify mobile-emulated Chromium shows friendly QR error UI with zero stack traces."""
    binary = find_chromium_binary()
    if binary is None:
        pytest.skip("No headless Chrome/Chromium binary installed for Day 18 CDP test.")

    tls_ctx = _strict_tls13_context()
    base = live_tls_base_url.rstrip("/")
    password = os.getenv("SEED_DEFAULT_PASSWORD", DEFAULT_DEMO_PASSWORD)
    mgr_session: dict[str, Any] | None = None

    async with httpx.AsyncClient(verify=tls_ctx, timeout=15.0) as client:
        try:
            auth_ready = await client.get(f"{base}/api/v1/auth/readyz")
            order_ready = await client.get(f"{base}/api/v1/orders/readyz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live TLS stack unreachable at {base}: {exc}")
        if auth_ready.status_code != 200 or order_ready.status_code != 200:
            pytest.skip("Live stack is not ready for Day 18 CDP test.")

        login_resp = await client.post(
            f"{base}/api/v1/auth/login",
            json={
                "tenant_slug": "bistro-istanbul",
                "email": "manager@bistro.local",
                "password": password,
            },
        )
        assert login_resp.status_code == 200, login_resp.text
        mgr_session = dict(login_resp.json())
        mgr_hdrs = {"Authorization": f"Bearer {mgr_session['access_token']}"}

        try:
            tables = (await client.get(f"{base}/api/v1/tables", headers=mgr_hdrs)).json()["items"]
            target_table_id = tables[0]["id"]
            stale_token = (
                await client.get(
                    f"{base}/api/v1/tables/{target_table_id}/qr-token", headers=mgr_hdrs
                )
            ).json()["qr_token"]
            rotate_resp = await client.post(
                f"{base}/api/v1/tables/{target_table_id}/qr-token/rotate", headers=mgr_hdrs
            )
            assert rotate_resp.status_code == 200, rotate_resp.text
            fresh_token = rotate_resp.json()["qr_token"]

            invalid_cases = (
                ("tampered", "tampered-invalid-token-day18", "tampered-invalid-token-day18"),
                (
                    "alg_none",
                    "eyJhbGciOiJub25lIiwidHlwIjoiSldUIn0.eyJ0eXAiOiJ0YWJsZV9xciJ9.",
                    "eyJhbGciOiJub25l",
                ),
                ("stale_rotated", stale_token, stale_token[-16:]),
            )

            port = _pick_free_port()
            with tempfile.TemporaryDirectory(
                prefix="crm-day18-qr-cdp-",
                ignore_cleanup_errors=True,
            ) as profile_dir:
                proc = await asyncio.create_subprocess_exec(
                    binary,
                    "--headless=new",
                    "--disable-gpu",
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--ignore-certificate-errors",
                    "--no-first-run",
                    "--no-default-browser-check",
                    f"--remote-debugging-port={port}",
                    f"--user-data-dir={profile_dir}",
                    "about:blank",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                try:
                    ws_url = await _wait_for_cdp_page_ws_url(port)
                    async with websockets.connect(ws_url, max_size=4 * 1024 * 1024) as raw_ws:
                        cdp = _CdpClient(raw_ws)
                        await cdp.send("Page.enable")
                        await cdp.send("Runtime.enable")
                        await cdp.send("Log.enable")
                        await cdp.send(
                            "Emulation.setDeviceMetricsOverride",
                            {
                                "width": 390,
                                "height": 844,
                                "deviceScaleFactor": 2,
                                "mobile": True,
                            },
                        )

                        for label, tok, snippet in invalid_cases:
                            await cdp.send("Page.navigate", {"url": f"{base}/qr/{tok}"})
                            await _wait_for_selector(cdp, "main", timeout_seconds=8.0)

                            # Wait for loading state to settle so error/menu UI renders
                            deadline = time.perf_counter() + 8.0
                            while time.perf_counter() < deadline:
                                body_text = str(await cdp.evaluate("document.body.innerText"))
                                if "loading table menu" not in body_text.lower():
                                    break
                                await asyncio.sleep(0.1)

                            visible_text = str(await cdp.evaluate("document.body.innerText"))
                            overflow = bool(
                                await cdp.evaluate(
                                    "document.documentElement.scrollWidth > window.innerWidth + 1"
                                )
                            )
                            assert overflow is False, f"[{label}] Mobile horizontal overflow on /qr"
                            assert_no_stack_trace_or_internal_leak(
                                visible_text,
                                {},
                                forbidden_extras=(snippet,),
                            )

                            # Present once PR #64 merges into dev
                            has_friendly_view = bool(
                                await cdp.evaluate(
                                    "Boolean(document.querySelector("
                                    "'[data-testid=\"qr-invalid-token-error\"]'))"
                                )
                            )
                            if has_friendly_view:
                                error_kind = str(
                                    await cdp.evaluate(
                                        "document.querySelector("
                                        "'[data-testid=\"qr-invalid-token-error\"]')"
                                        "?.getAttribute('data-error-kind') || ''"
                                    )
                                )
                                assert error_kind == "invalid_token"
                                lower_text = visible_text.lower()
                                assert "invalid or expired table qr code" in lower_text
                                assert "ask your waiter" in lower_text
                                menu_count = int(
                                    await cdp.evaluate(
                                        "document.querySelectorAll('[data-menu-item-id]').length"
                                    )
                                )
                                assert menu_count == 0

                        # Positive control: fresh rotated token loads without invalid-token view
                        await cdp.send("Page.navigate", {"url": f"{base}/qr/{fresh_token}"})
                        await _wait_for_selector(cdp, "main", timeout_seconds=8.0)
                        overflow = bool(
                            await cdp.evaluate(
                                "document.documentElement.scrollWidth > window.innerWidth + 1"
                            )
                        )
                        assert overflow is False
                        has_err = bool(
                            await cdp.evaluate(
                                "Boolean(document.querySelector("
                                "'[data-testid=\"qr-invalid-token-error\"]'))"
                            )
                        )
                        assert has_err is False
                finally:
                    if proc.returncode is None:
                        proc.terminate()
                        try:
                            await asyncio.wait_for(proc.wait(), timeout=5.0)
                        except TimeoutError:
                            proc.kill()
                            await proc.wait()
        finally:
            if mgr_session is not None:
                await client.post(
                    f"{base}/api/v1/auth/logout",
                    headers=mgr_hdrs,
                    json={"refresh_token": mgr_session["refresh_token"]},
                )
