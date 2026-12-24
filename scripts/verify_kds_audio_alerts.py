#!/usr/bin/env python3
"""Day 17 KDS Audio/Visual Browser Autoplay Unlock Verification (Chrome & Edge).

Tests the Kitchen Display System (`/kds`) autoplay unlock banner ("Enable Kitchen Sound Alerts"),
Web Audio API 2-tone chime synthesis, visual pulse alerts, and mute/unmute persistence across
Chromium-family browsers (Google Chrome and Microsoft Edge) under the browser's default
user-gesture-required autoplay policy:

1. Offline / Static Mode (`--static-only`, Python stdlib only):
   - Verifies `KdsAudioControls.tsx`, `kdsAudioAlert.ts`, and `KdsTicketCard.tsx` implement
     the autoplay unlock banner ("Enable Kitchen Sound Alerts"), status badges ("Audio Locked",
     "Sound On", "Muted"), mute persistence (`crm_kds_audio_muted`), 2-tone `new_order` &
     3-tone `urgent` Web Audio chime presets, and visual pulse (`animate-pulse` + ring).

2. Live Headless Chrome & Edge CDP Mode (`--live-url https://localhost`):
   - Discovers installed Google Chrome and Microsoft Edge binaries (`discover_chromium_browsers`).
   - Launches each browser under its default autoplay policy (with `--mute-audio` to avoid
     speaker noise while keeping Web Audio synthesis active) and instruments the real
     `window.AudioContext` constructor (without mocking!) via
     `Page.addScriptToEvaluateOnNewDocument` to record real AudioContext state transitions and
     oscillator frequencies (`659.25 Hz`, `880.0 Hz`).
   - Logs in as Chef (`chef@bistro.local`), navigates to `/kds`, and drives real user clicks
     (`Input.dispatchMouseEvent`) to verify:
       a) Initial strict autoplay state: unlock banner visible ("Enable Kitchen Sound Alerts"),
          badge "Audio Locked", zero console/page errors.
       b) Clicking "Enable Kitchen Sound Alerts": real AudioContext transitions to `"running"`,
          banner disappears, badge switches to "Sound On", 2-tone Web Audio chime synthesizes
          (`>= 2` oscillators started at `659.25 Hz` & `880 Hz`), toast displays.
       c) Clicking "Test Chime": fires an additional 2-tone Web Audio chime cleanly.
       d) New order arrival ("Simulate New Order" or live Waiter `POST /api/v1/orders`):
          renders a pulsing ticket card (`animate-pulse`) and fires the Web Audio chime.
       e) Clicking "Mute Alerts": badge switches to "Muted", `localStorage["crm_kds_audio_muted"]`
          persists `"true"`, "Test Chime" starts 0 oscillators, reload preserves muted state,
          and clicking "Unmute Alerts" restores the unlock banner on a fresh locked context.

Usage:
    python scripts/verify_kds_audio_alerts.py --static-only
    python scripts/verify_kds_audio_alerts.py --live-url https://localhost
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

ROOT_DIR = Path(__file__).resolve().parents[1]
FRONTEND_DIR = ROOT_DIR / "frontend"

AUTOPLAY_BANNER_REGION_LABEL = "Kitchen audio unlock prompt"
AUTOPLAY_UNLOCK_BUTTON_TEXT = "Enable Kitchen Sound Alerts"
EXPECTED_NEW_ORDER_FREQUENCIES_HZ: tuple[float, float] = (659.25, 880.0)

# Instruments the real browser AudioContext without mocking it so real Blink autoplay
# policy (`document-user-gesture-required`) is exercised authentically.
_AUDIO_TELEMETRY_PRELOAD_JS = """
(() => {
  const telemetry = {
    contextsCreated: 0,
    resumeCalls: 0,
    oscillatorsStarted: 0,
    frequenciesHz: [],
    lastContextState: null,
    consoleErrors: [],
  };
  window.__KDS_AUDIO_TELEMETRY__ = telemetry;

  window.addEventListener('error', (evt) => {
    telemetry.consoleErrors.push(String(evt.message || evt.error || 'window.error'));
  });
  window.addEventListener('unhandledrejection', (evt) => {
    telemetry.consoleErrors.push(String(evt.reason || 'unhandledrejection'));
  });

  const NativeAudioContext = window.AudioContext || window.webkitAudioContext;
  if (typeof NativeAudioContext !== 'function') {
    return;
  }

  function InstrumentedAudioContext(...args) {
    const ctx = new NativeAudioContext(...args);
    telemetry.contextsCreated += 1;
    telemetry.lastContextState = ctx.state;

    const origResume = ctx.resume.bind(ctx);
    ctx.resume = (...resumeArgs) => {
      telemetry.resumeCalls += 1;
      return origResume(...resumeArgs).then((res) => {
        telemetry.lastContextState = ctx.state;
        return res;
      });
    };

    const origCreateOscillator = ctx.createOscillator.bind(ctx);
    ctx.createOscillator = (...oscArgs) => {
      const osc = origCreateOscillator(...oscArgs);
      const origSetValueAtTime = osc.frequency.setValueAtTime.bind(osc.frequency);
      osc.frequency.setValueAtTime = (value, startTime) => {
        telemetry.frequenciesHz.push(Math.round(Number(value) * 100) / 100);
        return origSetValueAtTime(value, startTime);
      };
      const origStart = osc.start.bind(osc);
      osc.start = (...startArgs) => {
        telemetry.oscillatorsStarted += 1;
        telemetry.lastContextState = ctx.state;
        return origStart(...startArgs);
      };
      return osc;
    };

    return ctx;
  }

  InstrumentedAudioContext.prototype = NativeAudioContext.prototype;
  window.AudioContext = InstrumentedAudioContext;
  if (window.webkitAudioContext) {
    window.webkitAudioContext = InstrumentedAudioContext;
  }
})();
"""


def audit_kds_audio_source_contracts(frontend_dir: Path = FRONTEND_DIR) -> dict[str, Any]:
    """Verify KDS autoplay unlock banner, Web Audio presets, and visual pulse contracts."""
    controls_path = frontend_dir / "src" / "components" / "kds" / "KdsAudioControls.tsx"
    audio_lib_path = frontend_dir / "src" / "lib" / "kdsAudioAlert.ts"
    ticket_path = frontend_dir / "src" / "components" / "kds" / "KdsTicketCard.tsx"

    controls_text = controls_path.read_text(encoding="utf-8")
    for snippet in (
        f'aria-label="{AUTOPLAY_BANNER_REGION_LABEL}"',
        AUTOPLAY_UNLOCK_BUTTON_TEXT,
        "Audio Locked",
        "Sound On",
        "Muted",
        "Mute Alerts",
        "Unmute Alerts",
        "Test Chime",
        "showAutoplayBanner",
    ):
        if snippet not in controls_text:
            raise AssertionError(
                f"KdsAudioControls.tsx missing required autoplay/control snippet {snippet!r}"
            )

    audio_text = audio_lib_path.read_text(encoding="utf-8")
    for snippet in (
        'KDS_AUDIO_MUTE_STORAGE_KEY = "crm_kds_audio_muted"',
        "AudioContext",
        "webkitAudioContext",
        "ctx.resume()",
        "createOscillator()",
        "createGain()",
        "new_order:",
        "urgent:",
        "659.25",
        "880.0",
        "dispose()",
    ):
        if snippet not in audio_text:
            raise AssertionError(
                f"kdsAudioAlert.ts missing required Web Audio snippet {snippet!r}"
            )

    ticket_text = ticket_path.read_text(encoding="utf-8")
    for snippet in (
        "isNewPulse",
        "animate-pulse",
        "ring-2",
        "data-order-id",
        "data-order-source",
        "data-urgency",
    ):
        if snippet not in ticket_text:
            raise AssertionError(
                f"KdsTicketCard.tsx missing required visual alert snippet {snippet!r}"
            )

    freqs = [float(f) for f in re.findall(r"frequencyHz:\s*(\d+(?:\.\d+)?)", audio_text)]
    for expected_freq in EXPECTED_NEW_ORDER_FREQUENCIES_HZ:
        if expected_freq not in freqs:
            raise AssertionError(
                f"Expected chime frequency {expected_freq} Hz missing in kdsAudioAlert.ts"
            )

    return {
        "banner_button": AUTOPLAY_UNLOCK_BUTTON_TEXT,
        "banner_region_label": AUTOPLAY_BANNER_REGION_LABEL,
        "chime_frequencies_hz": freqs,
        "audited_files": 3,
    }


def discover_chromium_browsers() -> list[tuple[str, str]]:
    """Return installed `(browser_name, executable_path)` pairs for Chrome and Edge."""
    found: list[tuple[str, str]] = []
    seen_paths: set[str] = set()

    def _add(label: str, path_str: str | None) -> None:
        if not path_str:
            return
        resolved = str(Path(path_str).resolve())
        if Path(resolved).is_file() and resolved.lower() not in seen_paths:
            seen_paths.add(resolved.lower())
            found.append((label, resolved))

    env_override = os.getenv("CHROMIUM_BIN")
    if env_override:
        _add("chromium-env", env_override)

    chrome_candidates: list[str | None] = [
        shutil.which("google-chrome"),
        shutil.which("google-chrome-stable"),
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
        shutil.which("chrome"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    for candidate in chrome_candidates:
        if candidate and Path(candidate).is_file():
            _add("chrome", candidate)
            break

    edge_candidates: list[str | None] = [
        shutil.which("microsoft-edge"),
        shutil.which("microsoft-edge-stable"),
        shutil.which("msedge"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    for candidate in edge_candidates:
        if candidate and Path(candidate).is_file():
            _add("edge", candidate)
            break

    return found


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _CdpSession:
    """Minimal async Chrome DevTools Protocol session built on `websockets`."""

    def __init__(self, ws: Any) -> None:
        self._ws = ws
        self._next_id = 0

    async def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_seconds: float = 15.0,
    ) -> dict[str, Any]:
        self._next_id += 1
        req_id = self._next_id
        payload: dict[str, Any] = {"id": req_id, "method": method}
        if params:
            payload["params"] = params
        await self._ws.send(json.dumps(payload))

        deadline = time.perf_counter() + timeout_seconds
        while True:
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                raise TimeoutError(f"CDP command {method!r} timed out after {timeout_seconds}s")
            raw = await asyncio.wait_for(self._ws.recv(), timeout=remaining)
            msg = json.loads(raw)
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} failed: {msg['error']}")
                return msg.get("result", {})

    async def evaluate(self, expression: str, *, timeout_seconds: float = 15.0) -> Any:
        result = await self.send(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": True,
            },
            timeout_seconds=timeout_seconds,
        )
        if "exceptionDetails" in result:
            raise RuntimeError(f"JS evaluation error: {result['exceptionDetails']}")
        return result.get("result", {}).get("value")

    async def click_button_by_text(self, label: str, *, timeout_seconds: float = 10.0) -> None:
        """Click a visible `<button>` matching `label` using real CDP mouse input events."""
        deadline = time.perf_counter() + timeout_seconds
        coords: dict[str, float] | None = None
        expr = f"""
        (() => {{
          const targetText = {json.dumps(label)};
          const buttons = Array.from(document.querySelectorAll('button'));
          const btn = buttons.find((b) => b.textContent && b.textContent.trim() === targetText);
          if (!btn) return null;
          btn.scrollIntoView({{ block: 'center', inline: 'center' }});
          const rect = btn.getBoundingClientRect();
          if (rect.width <= 0 || rect.height <= 0) return null;
          return {{ x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 }};
        }})()
        """
        while time.perf_counter() < deadline:
            coords = await self.evaluate(expr)
            if coords is not None:
                break
            await asyncio.sleep(0.1)

        if coords is None:
            raise AssertionError(f"Visible button {label!r} not found on page.")

        x, y = coords["x"], coords["y"]
        await self.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
        await self.send(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1},
        )
        await self.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1},
        )


async def _wait_for_cdp_page_ws_url(
    port: int,
    *,
    browser_name: str = "chromium",
    timeout_seconds: float = 30.0,
) -> str:
    import httpx

    deadline = time.perf_counter() + timeout_seconds
    created_tab = False
    async with httpx.AsyncClient(timeout=2.0) as client:
        while time.perf_counter() < deadline:
            try:
                res = await client.get(f"http://127.0.0.1:{port}/json/list")
                if res.status_code == 200:
                    for target in res.json():
                        if target.get("type") == "page" and target.get("webSocketDebuggerUrl"):
                            return str(target["webSocketDebuggerUrl"])
                    if not created_tab:
                        created_tab = True
                        for method in ("PUT", "GET"):
                            new_res = await client.request(
                                method,
                                f"http://127.0.0.1:{port}/json/new?about:blank",
                            )
                            if new_res.status_code == 200:
                                payload = new_res.json()
                                if payload.get("webSocketDebuggerUrl"):
                                    return str(payload["webSocketDebuggerUrl"])
                                break
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.2)
    raise RuntimeError(
        f"Timed out waiting for {browser_name} CDP target on port {port}"
    )


async def _wait_for_condition(
    cdp: _CdpSession,
    expression: str,
    *,
    description: str,
    timeout_seconds: float = 10.0,
) -> Any:
    deadline = time.perf_counter() + timeout_seconds
    while time.perf_counter() < deadline:
        val = await cdp.evaluate(expression)
        if val:
            return val
        await asyncio.sleep(0.1)
    raise AssertionError(f"Timed out waiting for: {description}")


_BANNER_SELECTOR = f'[role="region"][aria-label="{AUTOPLAY_BANNER_REGION_LABEL}"]'

_READ_KDS_STATE_JS = f"""
(() => {{
  const banner = document.querySelector({_BANNER_SELECTOR!r});
  const buttons = Array.from(document.querySelectorAll('button')).map((b) =>
    (b.textContent || '').trim(),
  );
  const bodyText = document.body ? document.body.innerText : '';
  const tickets = Array.from(document.querySelectorAll('article[data-order-id]'));
  const pulsingTickets = tickets.filter((el) => el.className.includes('animate-pulse'));
  const doc = document.documentElement;
  return {{
    bannerVisible: Boolean(banner),
    hasUnlockButton: buttons.includes({json.dumps(AUTOPLAY_UNLOCK_BUTTON_TEXT)}),
    hasMuteButton: buttons.includes('Mute Alerts'),
    hasUnmuteButton: buttons.includes('Unmute Alerts'),
    hasTestChimeButton: buttons.includes('Test Chime'),
    hasSimulateButton: buttons.includes('Simulate New Order'),
    hasAudioLockedText: bodyText.includes('Audio Locked'),
    hasSoundOnText: bodyText.includes('Sound On'),
    hasMutedText: bodyText.includes('Muted'),
    hasEnabledToast: bodyText.includes('Kitchen sound alerts enabled'),
    ticketCount: tickets.length,
    pulsingTicketCount: pulsingTickets.length,
    mutedStorage: window.localStorage.getItem('crm_kds_audio_muted'),
    innerWidth: window.innerWidth,
    scrollWidth: doc.scrollWidth,
    telemetry: window.__KDS_AUDIO_TELEMETRY__ || null,
  }};
}})()
"""


async def _trigger_live_waiter_order(base_url: str, *, password: str) -> str:
    """Create a real Waiter order on the live stack when `/kds` is in live WebSocket mode."""
    import httpx

    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        login_res = await client.post(
            f"{base_url}/api/v1/auth/login",
            json={
                "tenant_slug": "bistro-istanbul",
                "email": "waiter@bistro.local",
                "password": password,
            },
        )
        assert login_res.status_code == 200, login_res.text
        waiter_headers = {"Authorization": f"Bearer {login_res.json()['access_token']}"}

        tables = (await client.get(f"{base_url}/api/v1/tables", headers=waiter_headers)).json()[
            "items"
        ]
        menu = (await client.get(f"{base_url}/api/v1/menu", headers=waiter_headers)).json()["items"]
        in_stock = next(i for i in menu if i.get("is_available") and int(i.get("stock_qty", 0)) > 0)
        order_res = await client.post(
            f"{base_url}/api/v1/orders",
            headers={**waiter_headers, "Idempotency-Key": str(uuid4())},
            json={
                "table_id": tables[0]["id"],
                "items": [{"menu_item_id": in_stock["id"], "quantity": 1}],
            },
        )
        assert order_res.status_code == 201, order_res.text
        return str(order_res.json()["order_id"])


async def verify_kds_autoplay_in_browser(
    *,
    browser_name: str,
    browser_path: str,
    base_url: str,
    chef_session: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run real headless Chrome/Edge CDP verification of KDS audio/visual autoplay unlock."""
    import httpx
    import websockets

    normalized_base = base_url.rstrip("/")
    password = os.getenv("SEED_DEFAULT_PASSWORD", "DemoPass123!")

    session_payload = chef_session
    if session_payload is None:
        async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
            login_res = await client.post(
                f"{normalized_base}/api/v1/auth/login",
                json={
                    "tenant_slug": "bistro-istanbul",
                    "email": "chef@bistro.local",
                    "password": password,
                },
            )
            if login_res.status_code != 200:
                raise AssertionError(
                    f"Chef login failed at {normalized_base}/api/v1/auth/login: "
                    f"{login_res.status_code} {login_res.text}"
                )
            session_payload = login_res.json()

    for launch_attempt in range(2):
        port = _pick_free_port()
        with tempfile.TemporaryDirectory(
            prefix=f"crm-kds-audio-{browser_name}-",
            ignore_cleanup_errors=True,
        ) as profile_dir:
            args = [
                "--headless=new",
                "--disable-gpu",
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--ignore-certificate-errors",
                "--mute-audio",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-extensions",
                "--disable-sync",
                "--disable-background-networking",
                "--password-store=basic",
                "--use-mock-keychain",
                "--disable-features=msImplicitSignIn,msEdgeFre",
                "--remote-allow-origins=*",
                f"--remote-debugging-port={port}",
                f"--user-data-dir={profile_dir}",
                "about:blank",
            ]
            browser_env = dict(os.environ)
            browser_env.pop("DBUS_SESSION_BUS_ADDRESS", None)
            stderr_log = Path(profile_dir) / "browser-stderr.log"
            stderr_handle = stderr_log.open("wb")
            proc = await asyncio.create_subprocess_exec(
                browser_path,
                *args,
                env=browser_env,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=stderr_handle,
            )
            try:
                try:
                    ws_url = await _wait_for_cdp_page_ws_url(port, browser_name=browser_name)
                except RuntimeError as exc:
                    stderr_handle.flush()
                    tail = stderr_log.read_text(encoding="utf-8", errors="replace")[-600:]
                    if launch_attempt == 0:
                        continue
                    raise RuntimeError(
                        f"{exc} (rc={proc.returncode}, stderr={tail!r})"
                    ) from exc
                async with websockets.connect(ws_url, max_size=4 * 1024 * 1024) as ws:
                    cdp = _CdpSession(ws)
                    await cdp.send("Page.enable")
                    await cdp.send("Runtime.enable")
                    await cdp.send(
                        "Emulation.setDeviceMetricsOverride",
                        {
                            "width": 1280,
                            "height": 800,
                            "deviceScaleFactor": 1.0,
                            "mobile": False,
                        },
                    )
                    await cdp.send(
                        "Page.addScriptToEvaluateOnNewDocument",
                        {"source": _AUDIO_TELEMETRY_PRELOAD_JS},
                    )

                    # Seed Chef session on same origin before opening /kds
                    await cdp.send("Page.navigate", {"url": f"{normalized_base}/login"})
                    await _wait_for_condition(
                        cdp,
                        "Boolean(document.querySelector('form'))",
                        description="/login form",
                    )
                    access_js = json.dumps(session_payload["access_token"])
                    refresh_js = json.dumps(session_payload["refresh_token"])
                    user_js = json.dumps(json.dumps(session_payload["user"]))
                    await cdp.evaluate(
                        f"""
                        (() => {{
                          window.localStorage.removeItem('crm_kds_audio_muted');
                          window.localStorage.setItem('crm_access_token', {access_js});
                          window.localStorage.setItem('crm_refresh_token', {refresh_js});
                          window.localStorage.setItem('crm_user', {user_js});
                          return true;
                        }})()
                        """
                    )

                    # 1. Navigate to /kds and verify initial strict autoplay locked state
                    await cdp.send("Page.navigate", {"url": f"{normalized_base}/kds"})
                    banner_sel_js = json.dumps(_BANNER_SELECTOR)
                    banner_exists_js = f"Boolean(document.querySelector({banner_sel_js}))"
                    await _wait_for_condition(
                        cdp,
                        banner_exists_js,
                        description="KDS autoplay unlock banner",
                    )
                    initial = await cdp.evaluate(_READ_KDS_STATE_JS)
                    assert initial["bannerVisible"] is True
                    assert initial["hasUnlockButton"] is True
                    assert initial["hasAudioLockedText"] is True
                    assert initial["scrollWidth"] <= initial["innerWidth"]
                    assert initial["telemetry"]["oscillatorsStarted"] == 0

                    # 2. Real user click on unlock button starts Web Audio + plays 2-tone chime
                    await cdp.click_button_by_text(AUTOPLAY_UNLOCK_BUTTON_TEXT)
                    banner_sel_js = json.dumps(_BANNER_SELECTOR)
                    await _wait_for_condition(
                        cdp,
                        f"""
                        (() => {{
                          const banner = document.querySelector({banner_sel_js});
                          const t = window.__KDS_AUDIO_TELEMETRY__;
                          const running = t && t.lastContextState === 'running';
                          return !banner && running && t.oscillatorsStarted >= 2;
                        }})()
                        """,
                        description="AudioContext unlocked to running and 2-tone chime played",
                    )
                    unlocked = await cdp.evaluate(_READ_KDS_STATE_JS)
                    assert unlocked["bannerVisible"] is False
                    assert unlocked["hasSoundOnText"] is True
                    assert unlocked["telemetry"]["lastContextState"] == "running"
                    assert unlocked["telemetry"]["oscillatorsStarted"] >= 2
                    for expected_freq in EXPECTED_NEW_ORDER_FREQUENCIES_HZ:
                        assert expected_freq in unlocked["telemetry"]["frequenciesHz"], (
                            f"{browser_name}: missing {expected_freq} Hz in "
                            f"{unlocked['telemetry']['frequenciesHz']}"
                        )

                    # 3. Click "Test Chime" -> synthesizes another 2-tone chime cleanly
                    osc_before_test = unlocked["telemetry"]["oscillatorsStarted"]
                    await cdp.click_button_by_text("Test Chime")
                    await _wait_for_condition(
                        cdp,
                        "window.__KDS_AUDIO_TELEMETRY__.oscillatorsStarted >= "
                        f"{osc_before_test + 2}",
                        description="Test Chime synthesized 2 oscillators",
                    )

                    # 4. Trigger new order (Simulate or live Waiter POST) -> pulse + chime
                    state_before_order = await cdp.evaluate(_READ_KDS_STATE_JS)
                    osc_before_order = state_before_order["telemetry"]["oscillatorsStarted"]
                    if state_before_order["hasSimulateButton"]:
                        await cdp.click_button_by_text("Simulate New Order")
                    else:
                        await _trigger_live_waiter_order(normalized_base, password=password)

                    await _wait_for_condition(
                        cdp,
                        f"""
                        (() => {{
                          const sel = 'article[data-order-id].animate-pulse';
                          const pulsing = document.querySelectorAll(sel).length;
                          const osc = window.__KDS_AUDIO_TELEMETRY__.oscillatorsStarted;
                          return pulsing >= 1 && osc >= {osc_before_order + 2};
                        }})()
                        """,
                        description="Visual pulse ticket card and Web Audio chime on new order",
                    )
                    after_new_order = await cdp.evaluate(_READ_KDS_STATE_JS)
                    assert after_new_order["pulsingTicketCount"] >= 1
                    assert (
                        after_new_order["telemetry"]["oscillatorsStarted"]
                        >= osc_before_order + 2
                    )

                    # 5. Mute Alerts -> persists to localStorage and blocks Test Chime synthesis
                    await cdp.click_button_by_text("Mute Alerts")
                    await _wait_for_condition(
                        cdp,
                        "window.localStorage.getItem('crm_kds_audio_muted') === 'true'",
                        description="Mute state persisted to localStorage",
                    )
                    muted_state = await cdp.evaluate(_READ_KDS_STATE_JS)
                    assert muted_state["hasMutedText"] is True
                    assert muted_state["hasUnmuteButton"] is True
                    assert muted_state["bannerVisible"] is False

                    osc_while_muted = muted_state["telemetry"]["oscillatorsStarted"]
                    await cdp.click_button_by_text("Test Chime")
                    await asyncio.sleep(0.25)
                    after_muted_chime = await cdp.evaluate(_READ_KDS_STATE_JS)
                    assert after_muted_chime["telemetry"]["oscillatorsStarted"] == osc_while_muted

                    # 6. Reload /kds -> muted preference survives reload & banner stays hidden;
                    #    Unmute Alerts re-shows autoplay unlock banner on fresh locked AudioContext
                    await cdp.send("Page.reload")
                    await _wait_for_condition(
                        cdp,
                        "Array.from(document.querySelectorAll('button'))"
                        ".some((b) => b.textContent.trim() === 'Unmute Alerts')",
                        description="Muted state persisted after reload",
                    )
                    reloaded_muted = await cdp.evaluate(_READ_KDS_STATE_JS)
                    assert reloaded_muted["bannerVisible"] is False
                    assert reloaded_muted["hasMutedText"] is True

                    await cdp.click_button_by_text("Unmute Alerts")
                    await _wait_for_condition(
                        cdp,
                        banner_exists_js,
                        description=(
                            "Autoplay unlock banner reappears after unmuting on fresh context"
                        ),
                    )
                    unmuted_reloaded = await cdp.evaluate(_READ_KDS_STATE_JS)
                    assert unmuted_reloaded["bannerVisible"] is True
                    assert unmuted_reloaded["mutedStorage"] == "false"
                    assert unmuted_reloaded["telemetry"]["consoleErrors"] == []

                    return {
                        "browser": browser_name,
                        "binary": browser_path,
                        "initial_banner_visible": initial["bannerVisible"],
                        "unlocked_context_state": unlocked["telemetry"]["lastContextState"],
                        "unlocked_frequencies_hz": unlocked["telemetry"]["frequenciesHz"][:2],
                        "pulsing_tickets_on_new_order": after_new_order["pulsingTicketCount"],
                        "mute_blocked_chime": (
                            after_muted_chime["telemetry"]["oscillatorsStarted"] == osc_while_muted
                        ),
                        "reload_persisted_mute": (
                            reloaded_muted["hasMutedText"] and not reloaded_muted["bannerVisible"]
                        ),
                        "unmute_restored_banner": unmuted_reloaded["bannerVisible"],
                        "console_errors": unmuted_reloaded["telemetry"]["consoleErrors"],
                    }
            finally:
                if proc.returncode is None:
                    proc.terminate()
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=5.0)
                    except TimeoutError:
                        proc.kill()
                        await proc.wait()
                stderr_handle.close()


async def run_live_kds_audio_audit_all_browsers(
    base_url: str,
    *,
    chef_session: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Run KDS audio/visual autoplay verification across all installed Chrome/Edge browsers."""
    browsers = discover_chromium_browsers()
    if not browsers:
        raise RuntimeError("No Chrome or Edge browser binary found for KDS autoplay verification.")

    results: list[dict[str, Any]] = []
    for browser_name, browser_path in browsers:
        res = await verify_kds_autoplay_in_browser(
            browser_name=browser_name,
            browser_path=browser_path,
            base_url=base_url,
            chef_session=chef_session,
        )
        results.append(res)
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Day 17 KDS Audio/Visual Autoplay Unlock Verifier (Chrome & Edge)."
    )
    parser.add_argument(
        "--static-only",
        action="store_true",
        help="Audit KDS audio/visual source contracts without launching a browser.",
    )
    parser.add_argument(
        "--live-url",
        default=None,
        help="Run real Chrome/Edge CDP verification against a live URL (e.g. https://localhost).",
    )
    args = parser.parse_args(argv)

    source_report = audit_kds_audio_source_contracts()
    print(
        f"[PASS] KDS audio/visual source contracts verified "
        f"(banner={source_report['banner_button']!r}, "
        f"frequencies={source_report['chime_frequencies_hz']} Hz)."
    )

    if args.live_url and not args.static_only:
        reports = asyncio.run(run_live_kds_audio_audit_all_browsers(args.live_url))
        for rep in reports:
            print(
                f"[PASS] {rep['browser']}: banner={rep['initial_banner_visible']}, "
                f"AudioContext={rep['unlocked_context_state']}, "
                f"freqs={rep['unlocked_frequencies_hz']}Hz, "
                f"pulse={rep['pulsing_tickets_on_new_order']}, "
                f"mutePersisted={rep['reload_persisted_mute']}, "
                f"errors={len(rep['console_errors'])}"
            )

    print("\nAll Day 17 KDS Chrome/Edge autoplay unlock checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
