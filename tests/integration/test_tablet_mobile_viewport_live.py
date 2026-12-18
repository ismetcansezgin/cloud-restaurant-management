"""Day 15 live integration tests for tablet & mobile viewport CSS across iPad/Android breakpoints.

Runs against the live Docker Compose stack behind Nginx TLS 1.3 (`https://localhost`):
1. Fetches the live served HTML and compiled Tailwind CSS bundle from `https://localhost`
   and audits all Tailwind responsive breakpoints (`640px`, `768px`, `1024px`, `1280px`),
   Waiter grid track rules (`2`, `3`, `4` cols), and FR-5 light/dark WCAG contrast ratios.
2. When headless Chrome/Chromium/Edge is available (including GitHub Actions `ubuntu-latest`),
   drives the live SPA over Chrome DevTools Protocol across all 8 iPad, Android tablet, and
   mobile device profiles (`/login`, `/qr/demo-token`, and authenticated `/waiter`) to verify:
   - Zero horizontal overflow (`scrollWidth <= innerWidth`)
   - Exact computed CSS grid column progression (`2` -> `3` -> `4`)
   - Responsive navbar switching at `768px` (`md`)
   - Non-overlapping, in-bounds Waiter table cards with touch-friendly dimensions
"""

from __future__ import annotations

import httpx
import pytest
from scripts.verify_nginx_routing import extract_spa_asset_paths
from scripts.verify_viewport_css import (
    TABLET_MOBILE_VIEWPORTS,
    audit_compiled_css,
    find_chromium_binary,
    run_live_chromium_viewport_audit,
)


@pytest.mark.asyncio
async def test_day15_live_served_css_bundle_has_tablet_mobile_breakpoints_and_fr5_contrast(
    live_tls_base_url: str,
) -> None:
    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        try:
            html_res = await client.get(f"{live_tls_base_url}/waiter")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live Nginx gateway not reachable at {live_tls_base_url}: {exc}")

        assert html_res.status_code == 200
        css_paths = [p for p in extract_spa_asset_paths(html_res.text) if p.endswith(".css")]
        assert css_paths, "Served SPA index.html did not link a compiled /assets/*.css stylesheet"

        css_res = await client.get(f"{live_tls_base_url}{css_paths[0]}")
        assert css_res.status_code == 200
        audit = audit_compiled_css(css_res.text)
        assert audit["breakpoints"] == ["640px", "768px", "1024px", "1280px"]
        assert audit["waiter_grid_tracks"] == [2, 3, 4]
        assert all(ratio >= 7.0 for ratio in audit["contrast_ratios"].values())


@pytest.mark.asyncio
async def test_day15_live_chromium_ipad_android_mobile_viewports_zero_overflow(
    live_tls_base_url: str,
) -> None:
    if find_chromium_binary() is None:
        pytest.skip("No Chrome/Chromium/Edge binary available for live CDP viewport test.")

    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        try:
            health = await client.get(f"{live_tls_base_url}/healthz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live Nginx gateway not reachable at {live_tls_base_url}: {exc}")
        assert health.status_code == 200

    report = await run_live_chromium_viewport_audit(live_tls_base_url)
    assert set(report["routes"].keys()) == {"/login", "/qr/demo-token", "/waiter"}

    waiter_metrics = report["routes"]["/waiter"]
    assert len(waiter_metrics) == len(TABLET_MOBILE_VIEWPORTS)
    for vp in TABLET_MOBILE_VIEWPORTS:
        m = waiter_metrics[vp.name]
        assert m["scrollWidth"] <= m["innerWidth"]
        assert m["gridColumns"] == vp.expected_waiter_columns
        assert m["overlaps"] == 0
        assert m["primaryNavVisible"] is vp.expected_primary_nav_visible
        assert m["mobileBtnVisible"] is (not vp.expected_primary_nav_visible)
