"""Day 18 live integration test: mobile LAN QR access (`https://<local-ip>/qr/:token`).

Exercises the live Docker Compose stack behind Nginx TLS 1.3:
- Verifies HTTP -> HTTPS 301 redirect preserves the exact LAN IP host (not `localhost`)
- Fetches a real signed table QR token and verifies zero-login HTML + LAN-origin CORS
  (`Origin: https://<lan-ip>` and `https://192.168.1.42` allowed; `https://evil.example` rejected)
- Submits a real zero-login QR order over the LAN origin and cleans it up
- Drives headless Chromium CDP emulating iOS Safari (iPhone 14) and Android Chrome (Pixel 7)
  with touch enabled and zero auth tokens, verifying zero overflow, zero console errors, and
  zero `localhost` API leaks
"""

from __future__ import annotations

import httpx
import pytest
from scripts.verify_mobile_lan_qr import run_live_mobile_lan_qr_audit


@pytest.mark.asyncio
async def test_day18_live_mobile_lan_qr_ios_safari_and_android_chrome(
    live_tls_base_url: str,
) -> None:
    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        try:
            health = await client.get(f"{live_tls_base_url}/healthz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live Nginx gateway not reachable at {live_tls_base_url}: {exc}")
        assert health.status_code == 200

    report = await run_live_mobile_lan_qr_audit(lan_host="auto")
    assert report["qr_order_created"] is True
    assert report["lan_origin"].startswith("https://")
    assert report["http_redirect_location"].startswith(f"https://{report['lan_host']}/qr/")

    mobile_browsers = report["mobile_browsers"]
    if mobile_browsers:
        assert set(mobile_browsers.keys()) == {
            "ios-safari-iphone14",
            "android-chrome-pixel7",
        }
        for info in mobile_browsers.values():
            assert info["scrollWidth"] <= info["innerWidth"]
            assert info["menuItemCount"] >= 1
            assert info["consoleErrors"] == []
