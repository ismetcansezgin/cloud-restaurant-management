"""Day 17 live integration test: KDS audio/visual autoplay unlock banner on Chrome/Edge.

Exercises the live Docker Compose stack behind Nginx TLS 1.3 (`https://localhost/kds`):
- Authenticates as Chef (`chef@bistro.local` on `bistro-istanbul`)
- Drives every installed Chromium-family browser (Google Chrome / Microsoft Edge) via CDP:
  1. Confirms initial locked autoplay banner ("Enable Kitchen Sound Alerts") & "Audio Locked" badge
  2. Real user click unlocks real Blink `AudioContext` (`running`) & plays 2-tone chime
     (`659.25 Hz`, `880 Hz`), dismissing banner and switching badge to "Sound On"
  3. Clicking "Test Chime" synthesizes 2 additional Web Audio oscillators cleanly
  4. New order arrival triggers visual `animate-pulse` ring on the ticket card + 2-tone chime
  5. Clicking "Mute Alerts" persists `crm_kds_audio_muted="true"`, silences chimes, survives
     full reload, and clicking "Unmute Alerts" restores the unlock banner on a fresh context
"""

from __future__ import annotations

import httpx
import pytest
from scripts.verify_kds_audio_alerts import (
    EXPECTED_NEW_ORDER_FREQUENCIES_HZ,
    discover_chromium_browsers,
    run_live_kds_audio_audit_all_browsers,
)


@pytest.mark.asyncio
async def test_day17_live_kds_autoplay_unlock_banner_and_visual_alerts_chrome_edge(
    live_tls_base_url: str,
) -> None:
    if not discover_chromium_browsers():
        pytest.skip("No Chrome or Edge binary available for live KDS autoplay test.")

    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        try:
            health = await client.get(f"{live_tls_base_url}/healthz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live Nginx gateway not reachable at {live_tls_base_url}: {exc}")
        assert health.status_code == 200

    reports = await run_live_kds_audio_audit_all_browsers(live_tls_base_url)
    assert len(reports) >= 1
    for rep in reports:
        assert rep["initial_banner_visible"] is True
        assert rep["unlocked_context_state"] == "running"
        for expected_freq in EXPECTED_NEW_ORDER_FREQUENCIES_HZ:
            assert expected_freq in rep["unlocked_frequencies_hz"]
        assert rep["pulsing_tickets_on_new_order"] >= 1
        assert rep["mute_blocked_chime"] is True
        assert rep["reload_persisted_mute"] is True
        assert rep["unmute_restored_banner"] is True
        assert rep["console_errors"] == []
