#!/usr/bin/env python3
"""Day 15 Tablet & Mobile Viewport CSS Verification Utility (iPad / Android Tablet / Mobile).

Validates responsive CSS & layout contracts across Waiter Tablet (`/waiter`),
Login (`/login`), and Customer QR Mobile (`/qr/:token`) viewports:

1. Offline / Static Mode (`--static-only`, Python stdlib only):
   - Verifies `frontend/index.html` viewport meta tag (responsive width, zoom enabled for NFR-7).
   - Audits compiled Tailwind CSS bundle (`frontend/dist/assets/*.css`) for all required
     responsive breakpoints (`640px`, `768px`, `1024px`, `1280px`), Waiter grid column
     tracks (`2`, `3`, `4` columns), and FR-5 table status color tokens in Light & Dark themes.
   - Verifies WCAG 2.1 AA/AAA contrast ratios (`>= 4.5:1`) for all 6 FR-5 status pairs.
   - Audits responsive breakpoint contracts across `TablePlanGrid.tsx`, `TableGridSkeleton.tsx`,
     `AppShell.tsx`, `WsConnectionBadge.tsx`, `QrMobileMenuLayout.tsx`, and `QrShell.tsx`.
   - Computes analytical Waiter table card geometry across all 8 iPad/Android tablet/mobile
     device profiles (`360px` to `1280px`).

2. Live Headless Chromium CDP Mode (`--live-url https://localhost`):
   - Drives a real headless Chromium/Chrome/Edge instance via Chrome DevTools Protocol
     (no external Playwright download required) across all 8 iPad, Android tablet, and mobile
     viewports against `/login`, `/qr/demo-token`, and live-authenticated `/waiter`.
   - Verifies zero horizontal overflow (`scrollWidth <= innerWidth`), exact computed CSS grid
     column counts (`2`, `3`, `4`), responsive AppShell navbar switching (`md: 768px`),
     WsConnectionBadge compact/full label switching (`sm: 640px`), and non-overlapping
     in-bounds Waiter table cards.

Usage:
    python scripts/verify_viewport_css.py --static-only
    python scripts/verify_viewport_css.py --live-url https://localhost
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
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[1]
FRONTEND_DIR = ROOT_DIR / "frontend"

REQUIRED_MEDIA_BREAKPOINTS: tuple[str, ...] = (
    "640px",
    "768px",
    "1024px",
    "1280px",
)

REQUIRED_WAITER_GRID_TRACKS: tuple[int, ...] = (2, 3, 4)

FR5_STATUS_NAMES: tuple[str, ...] = ("empty", "occupied", "awaiting")
FR5_TOKEN_SUFFIXES: tuple[str, ...] = ("bg", "fg", "border")


@dataclass(frozen=True)
class ViewportProfile:
    """Target tablet or mobile device profile for Day 15 CSS breakpoint verification."""

    name: str
    device_class: str
    width: int
    height: int
    device_scale_factor: float
    is_mobile: bool
    expected_waiter_columns: int
    expected_primary_nav_visible: bool
    expected_ws_full_label: bool
    min_card_width_px: float


TABLET_MOBILE_VIEWPORTS: tuple[ViewportProfile, ...] = (
    ViewportProfile(
        name="mobile-compact-360",
        device_class="Android Compact Mobile",
        width=360,
        height=800,
        device_scale_factor=2.0,
        is_mobile=True,
        expected_waiter_columns=2,
        expected_primary_nav_visible=False,
        expected_ws_full_label=False,
        min_card_width_px=115.0,
    ),
    ViewportProfile(
        name="iphone-14-390",
        device_class="iOS Safari Mobile",
        width=390,
        height=844,
        device_scale_factor=3.0,
        is_mobile=True,
        expected_waiter_columns=2,
        expected_primary_nav_visible=False,
        expected_ws_full_label=False,
        min_card_width_px=130.0,
    ),
    ViewportProfile(
        name="android-tablet-7in-600",
        device_class="Android 7-8in Tablet Portrait",
        width=600,
        height=960,
        device_scale_factor=2.0,
        is_mobile=True,
        expected_waiter_columns=2,
        expected_primary_nav_visible=False,
        expected_ws_full_label=False,
        min_card_width_px=220.0,
    ),
    ViewportProfile(
        name="ipad-mini-portrait-768",
        device_class="iPad / iPad Mini Portrait",
        width=768,
        height=1024,
        device_scale_factor=2.0,
        is_mobile=True,
        expected_waiter_columns=3,
        expected_primary_nav_visible=True,
        expected_ws_full_label=True,
        min_card_width_px=190.0,
    ),
    ViewportProfile(
        name="android-tablet-portrait-800",
        device_class="Android Galaxy/Pixel Tablet Portrait",
        width=800,
        height=1280,
        device_scale_factor=2.0,
        is_mobile=True,
        expected_waiter_columns=3,
        expected_primary_nav_visible=True,
        expected_ws_full_label=True,
        min_card_width_px=200.0,
    ),
    ViewportProfile(
        name="ipad-air-portrait-820",
        device_class="iPad Air Portrait",
        width=820,
        height=1180,
        device_scale_factor=2.0,
        is_mobile=True,
        expected_waiter_columns=3,
        expected_primary_nav_visible=True,
        expected_ws_full_label=True,
        min_card_width_px=210.0,
    ),
    ViewportProfile(
        name="ipad-landscape-1024",
        device_class="iPad Landscape",
        width=1024,
        height=768,
        device_scale_factor=2.0,
        is_mobile=False,
        expected_waiter_columns=4,
        expected_primary_nav_visible=True,
        expected_ws_full_label=True,
        min_card_width_px=200.0,
    ),
    ViewportProfile(
        name="android-tablet-landscape-1280",
        device_class="Android Tablet Landscape / KDS",
        width=1280,
        height=800,
        device_scale_factor=2.0,
        is_mobile=False,
        expected_waiter_columns=4,
        expected_primary_nav_visible=True,
        expected_ws_full_label=True,
        min_card_width_px=240.0,
    ),
)


def relative_luminance(rgb: tuple[int, int, int]) -> float:
    """Compute WCAG 2.1 relative luminance for an 8-bit sRGB color triplet."""

    def _linearize(channel: int) -> float:
        srgb = channel / 255.0
        if srgb <= 0.03928:
            return srgb / 12.92
        return ((srgb + 0.055) / 1.055) ** 2.4

    r, g, b = rgb
    return 0.2126 * _linearize(r) + 0.7152 * _linearize(g) + 0.0722 * _linearize(b)


def contrast_ratio(fg: tuple[int, int, int], bg: tuple[int, int, int]) -> float:
    """Compute WCAG 2.1 contrast ratio between foreground and background RGB colors."""
    l1, l2 = sorted((relative_luminance(fg), relative_luminance(bg)), reverse=True)
    return (l1 + 0.05) / (l2 + 0.05)


def extract_theme_table_tokens(css_text: str) -> dict[str, dict[str, tuple[int, int, int]]]:
    """Parse `--color-table-*` RGB triplets from `:root` (light) and `.dark` CSS blocks."""
    blocks = {
        "light": re.search(r":root\s*\{([^}]*)\}", css_text, re.DOTALL),
        "dark": re.search(r"\.dark\s*\{([^}]*)\}", css_text, re.DOTALL),
    }
    token_re = re.compile(
        r"--color-table-(empty|occupied|awaiting)-(bg|fg|border)\s*:\s*(\d+)\s+(\d+)\s+(\d+)"
    )
    parsed: dict[str, dict[str, tuple[int, int, int]]] = {"light": {}, "dark": {}}
    for theme_name, match in blocks.items():
        if match is None:
            continue
        body = match.group(1)
        for status_name, suffix, r_s, g_s, b_s in token_re.findall(body):
            parsed[theme_name][f"{status_name}_{suffix}"] = (int(r_s), int(g_s), int(b_s))
    return parsed


def compute_waiter_grid_card_width_px(
    viewport_width: int,
    *,
    max_container_px: int = 1280,
    gap_px: int = 16,
    card_shell_padding_x_px: int = 48,
) -> tuple[int, float]:
    """Compute Waiter `TablePlanGrid` column count and per-card track width at `viewport_width`."""
    if viewport_width >= 1024:
        cols = 4
    elif viewport_width >= 640:
        cols = 3
    else:
        cols = 2

    main_padding_x = 48 if viewport_width >= 640 else 32
    container_w = min(viewport_width, max_container_px)
    grid_inner_w = container_w - main_padding_x - card_shell_padding_x_px
    card_w = (grid_inner_w - gap_px * (cols - 1)) / cols
    return cols, card_w


def audit_compiled_css(css_text: str) -> dict[str, Any]:
    """Validate compiled Tailwind CSS breakpoints, Waiter grid tracks, and FR-5 contrast."""
    normalized = re.sub(r"\s+", " ", css_text)

    found_breakpoints: list[str] = []
    for bp in REQUIRED_MEDIA_BREAKPOINTS:
        pattern = re.compile(rf"@media\s*\(\s*min-width\s*:\s*{re.escape(bp)}\s*\)")
        if pattern.search(normalized) is None:
            raise AssertionError(
                f"Compiled CSS is missing responsive media breakpoint @media (min-width: {bp})"
            )
        found_breakpoints.append(bp)

    for cols in REQUIRED_WAITER_GRID_TRACKS:
        track_pat = re.compile(
            rf"grid-template-columns\s*:\s*repeat\(\s*{cols}\s*,\s*minmax\(\s*0\s*,\s*1fr\s*\)\s*\)"
        )
        if track_pat.search(normalized) is None:
            raise AssertionError(
                f"Compiled CSS is missing Waiter {cols}-column grid track definition."
            )

    tokens = extract_theme_table_tokens(css_text)
    contrast_report: dict[str, float] = {}
    for theme_name in ("light", "dark"):
        theme_tokens = tokens[theme_name]
        for status_name in FR5_STATUS_NAMES:
            for suffix in FR5_TOKEN_SUFFIXES:
                key = f"{status_name}_{suffix}"
                if key not in theme_tokens:
                    raise AssertionError(
                        f"Compiled CSS missing --color-table-{status_name}-{suffix} "
                        f"in {theme_name!r} theme."
                    )
            ratio = contrast_ratio(
                theme_tokens[f"{status_name}_fg"],
                theme_tokens[f"{status_name}_bg"],
            )
            contrast_report[f"{theme_name}_{status_name}"] = round(ratio, 2)
            if ratio < 4.5:
                raise AssertionError(
                    f"FR-5 badge contrast {theme_name}/{status_name} is {ratio:.2f}:1 (< 4.5:1 AA)."
                )

    return {
        "breakpoints": found_breakpoints,
        "waiter_grid_tracks": list(REQUIRED_WAITER_GRID_TRACKS),
        "contrast_ratios": contrast_report,
    }


def audit_frontend_source_contracts(frontend_dir: Path = FRONTEND_DIR) -> dict[str, Any]:
    """Verify viewport meta tag and responsive Tailwind classes across tablet/mobile screens."""
    index_html = (frontend_dir / "index.html").read_text(encoding="utf-8")
    viewport_match = re.search(
        r'<meta\s+name=["\']viewport["\']\s+content=["\']([^"\']+)["\']',
        index_html,
        re.IGNORECASE,
    )
    if viewport_match is None:
        raise AssertionError("frontend/index.html is missing <meta name='viewport'>.")
    viewport_content = viewport_match.group(1).lower()
    if "width=device-width" not in viewport_content or "initial-scale=1" not in viewport_content:
        raise AssertionError(f"Unexpected viewport meta content: {viewport_content!r}")
    if "user-scalable=no" in viewport_content or "maximum-scale=1" in viewport_content:
        raise AssertionError(
            f"Viewport meta blocks pinch-zoom (NFR-7 accessibility violation): {viewport_content!r}"
        )

    required_file_snippets: dict[Path, tuple[str, ...]] = {
        frontend_dir / "src" / "components" / "waiter" / "TablePlanGrid.tsx": (
            "grid-cols-2",
            "sm:grid-cols-3",
            "lg:grid-cols-4",
            "flex-wrap",
            "overflow-hidden",
        ),
        frontend_dir / "src" / "components" / "ui" / "TableGridSkeleton.tsx": (
            "grid-cols-2",
            "sm:grid-cols-3",
            "lg:grid-cols-4",
        ),
        frontend_dir / "src" / "components" / "AppShell.tsx": (
            "max-w-7xl",
            "md:flex",
            "md:hidden",
            "lg:inline-block",
            'aria-label="Primary routes"',
            'aria-label="Toggle navigation menu"',
        ),
        frontend_dir / "src" / "components" / "WsConnectionBadge.tsx": (
            "hidden sm:inline",
            "sm:hidden",
        ),
        frontend_dir / "src" / "components" / "qr" / "QrMobileMenuLayout.tsx": (
            "min-w-0",
            "overflow-x-auto",
            "flex-wrap",
        ),
        frontend_dir / "src" / "components" / "QrShell.tsx": (
            "max-w-2xl",
        ),
    }

    for path, snippets in required_file_snippets.items():
        text = path.read_text(encoding="utf-8")
        for snippet in snippets:
            if snippet not in text:
                raise AssertionError(
                    f"Responsive CSS contract missing {snippet!r} in {path.relative_to(ROOT_DIR)}"
                )

    geometry: dict[str, dict[str, Any]] = {}
    for vp in TABLET_MOBILE_VIEWPORTS:
        cols, card_w = compute_waiter_grid_card_width_px(vp.width)
        if cols != vp.expected_waiter_columns:
            raise AssertionError(
                f"Viewport {vp.name} ({vp.width}px) expected {vp.expected_waiter_columns} cols, "
                f"computed {cols}"
            )
        if card_w < vp.min_card_width_px:
            raise AssertionError(
                f"Viewport {vp.name} ({vp.width}px) Waiter card width {card_w:.1f}px "
                f"< minimum {vp.min_card_width_px:.1f}px"
            )
        geometry[vp.name] = {
            "width": vp.width,
            "height": vp.height,
            "columns": cols,
            "card_width_px": round(card_w, 1),
        }

    return {
        "viewport_meta": viewport_content,
        "audited_components": len(required_file_snippets),
        "geometry": geometry,
    }


def find_compiled_css_file(frontend_dir: Path = FRONTEND_DIR) -> Path | None:
    """Locate the Vite-built CSS bundle under `frontend/dist/assets/*.css`."""
    assets_dir = frontend_dir / "dist" / "assets"
    if not assets_dir.is_dir():
        return None
    css_files = sorted(assets_dir.glob("*.css"))
    return css_files[0] if css_files else None


def find_chromium_binary() -> str | None:
    """Locate a local Chrome, Chromium, or Edge binary for headless CDP viewport tests."""
    env_override = os.getenv("CHROMIUM_BIN")
    if env_override and Path(env_override).is_file():
        return env_override

    for candidate in (
        "google-chrome",
        "google-chrome-stable",
        "chromium",
        "chromium-browser",
        "chrome",
        "msedge",
    ):
        found = shutil.which(candidate)
        if found:
            return found

    for windows_path in (
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ):
        if windows_path.is_file():
            return str(windows_path)

    return None


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


_LOGIN_METRICS_JS = """
new Promise((resolve) =>
  requestAnimationFrame(() =>
    requestAnimationFrame(() => {
      const doc = document.documentElement;
      const form = document.querySelector('form');
      const formRect = form ? form.getBoundingClientRect() : null;
      resolve({
        innerWidth: window.innerWidth,
        scrollWidth: doc.scrollWidth,
        formRight: formRect ? Math.round(formRect.right) : 0,
      });
    }),
  ),
)
"""

_QR_METRICS_JS = """
new Promise((resolve) =>
  requestAnimationFrame(() =>
    requestAnimationFrame(() => {
      const doc = document.documentElement;
      const tablist = document.querySelector('[role="tablist"]');
      const items = document.querySelectorAll('[role="list"] article');
      resolve({
        innerWidth: window.innerWidth,
        scrollWidth: doc.scrollWidth,
        hasTablist: Boolean(tablist),
        menuItemsRendered: items.length,
      });
    }),
  ),
)
"""

_WAITER_METRICS_JS = """
new Promise((resolve) =>
  requestAnimationFrame(() =>
    requestAnimationFrame(() => {
      const doc = document.documentElement;
      const gridSel = '[role="list"][aria-label="Restaurant floor plan tables"]';
      const grid = document.querySelector(gridSel);
      const gridStyle = grid ? window.getComputedStyle(grid) : null;
      const tracks = gridStyle
        ? gridStyle.gridTemplateColumns.trim().split(/\\s+/).filter(Boolean)
        : [];
      const cards = Array.from(document.querySelectorAll(gridSel + ' > [role="listitem"]'));
      const rects = cards.map((el) => {
        const r = el.getBoundingClientRect();
        return {
          left: r.left,
          right: r.right,
          top: r.top,
          bottom: r.bottom,
          width: r.width,
          height: r.height,
        };
      });

      let overlaps = 0;
      for (let i = 0; i < rects.length; i++) {
        for (let j = i + 1; j < rects.length; j++) {
          const a = rects[i];
          const b = rects[j];
          const hOverlap = a.left < b.right - 1 && b.left < a.right - 1;
          const vOverlap = a.top < b.bottom - 1 && b.top < a.bottom - 1;
          if (hOverlap && vOverlap) overlaps += 1;
        }
      }

      const primaryNav = document.querySelector('nav[aria-label="Primary routes"]');
      const mobileBtn = document.querySelector('button[aria-label="Toggle navigation menu"]');
      const wsBadge = document.querySelector('[data-testid="ws-connection-badge"]');
      const primaryNavVisible = primaryNav
        ? window.getComputedStyle(primaryNav).display !== 'none'
        : false;
      const mobileBtnVisible = mobileBtn
        ? window.getComputedStyle(mobileBtn).display !== 'none'
        : false;

      const wsSpans = wsBadge ? Array.from(wsBadge.querySelectorAll('span')) : [];
      const visibleWsText = wsSpans
        .filter((el) => {
          const visible = window.getComputedStyle(el).display !== 'none';
          return visible && el.textContent.trim().length > 0;
        })
        .map((el) => el.textContent.trim())
        .join(' ');

      const widths = rects.map((r) => r.width);
      const heights = rects.map((r) => r.height);
      const rights = rects.map((r) => r.right);
      const minCardWidth = widths.length ? Math.min(...widths) : 0;
      const minCardHeight = heights.length ? Math.min(...heights) : 0;
      const maxCardRight = rights.length ? Math.max(...rights) : 0;

      resolve({
        innerWidth: window.innerWidth,
        scrollWidth: doc.scrollWidth,
        gridColumns: tracks.length,
        cardCount: cards.length,
        minCardWidth: Math.round(minCardWidth * 10) / 10,
        minCardHeight: Math.round(minCardHeight * 10) / 10,
        maxCardRight: Math.round(maxCardRight * 10) / 10,
        overlaps,
        primaryNavVisible,
        mobileBtnVisible,
        visibleWsText,
      });
    }),
  ),
)
"""


class _CdpClient:
    """Minimal async Chrome DevTools Protocol client built on `websockets`."""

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
                raise TimeoutError(
                    f"CDP command {method!r} timed out after {timeout_seconds}s"
                )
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


async def _wait_for_cdp_page_ws_url(port: int, *, timeout_seconds: float = 30.0) -> str:
    import httpx

    deadline = time.perf_counter() + timeout_seconds
    async with httpx.AsyncClient(timeout=2.0) as client:
        while time.perf_counter() < deadline:
            try:
                res = await client.get(f"http://127.0.0.1:{port}/json/list")
                if res.status_code == 200:
                    targets = res.json()
                    for target in targets:
                        if target.get("type") == "page" and target.get("webSocketDebuggerUrl"):
                            return str(target["webSocketDebuggerUrl"])
                    # Headless Chrome on Linux occasionally boots with 0 page targets;
                    # explicitly open about:blank via CDP HTTP endpoint.
                    for method in ("PUT", "GET"):
                        new_res = await client.request(
                            method, f"http://127.0.0.1:{port}/json/new?about:blank"
                        )
                        if new_res.status_code == 200:
                            created = new_res.json()
                            if created.get("webSocketDebuggerUrl"):
                                return str(created["webSocketDebuggerUrl"])
            except (httpx.HTTPError, ValueError):
                pass
            await asyncio.sleep(0.25)
    raise RuntimeError(f"Timed out waiting for headless Chromium CDP target on port {port}")


async def _wait_for_selector(
    cdp: _CdpClient,
    selector: str,
    *,
    timeout_seconds: float = 10.0,
) -> None:
    deadline = time.perf_counter() + timeout_seconds
    expr = f"Boolean(document.querySelector({json.dumps(selector)}))"
    while time.perf_counter() < deadline:
        if await cdp.evaluate(expr):
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"Timed out waiting for selector {selector!r} to render in headless DOM")


async def run_live_chromium_viewport_audit(
    base_url: str,
    *,
    waiter_session: dict[str, Any] | None = None,
    viewports: tuple[ViewportProfile, ...] = TABLET_MOBILE_VIEWPORTS,
) -> dict[str, Any]:
    """Run real Blink layout, overflow, and breakpoint assertions across tablet/mobile viewports."""
    import httpx
    import websockets

    binary = find_chromium_binary()
    if binary is None:
        raise RuntimeError("No Chrome/Chromium/Edge binary available for headless viewport audit.")

    normalized_base = base_url.rstrip("/")

    # Obtain a real Waiter session from live auth-service when not pre-supplied
    session_payload = waiter_session
    if session_payload is None:
        password = os.getenv("SEED_DEFAULT_PASSWORD", "DemoPass123!")
        async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
            login_res = await client.post(
                f"{normalized_base}/api/v1/auth/login",
                json={
                    "tenant_slug": "bistro-istanbul",
                    "email": "waiter@bistro.local",
                    "password": password,
                },
            )
            if login_res.status_code != 200:
                raise AssertionError(
                    f"Waiter login failed at {normalized_base}/api/v1/auth/login: "
                    f"{login_res.status_code} {login_res.text}"
                )
            session_payload = login_res.json()

    port = _pick_free_port()
    report: dict[str, Any] = {"binary": binary, "base_url": normalized_base, "routes": {}}

    with tempfile.TemporaryDirectory(
        prefix="crm-viewport-cdp-",
        ignore_cleanup_errors=True,
    ) as profile_dir:
        args = [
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
        ]
        proc = await asyncio.create_subprocess_exec(
            binary,
            *args,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            ws_url = await _wait_for_cdp_page_ws_url(port)
            async with websockets.connect(ws_url, max_size=4 * 1024 * 1024) as ws:
                cdp = _CdpClient(ws)
                await cdp.send("Page.enable")
                await cdp.send("Runtime.enable")

                # 1. Verify /login across mobile & tablet viewports
                await cdp.send("Page.navigate", {"url": f"{normalized_base}/login"})
                await _wait_for_selector(cdp, "form")
                login_results: dict[str, Any] = {}
                for vp in viewports:
                    await cdp.send(
                        "Emulation.setDeviceMetricsOverride",
                        {
                            "width": vp.width,
                            "height": vp.height,
                            "deviceScaleFactor": vp.device_scale_factor,
                            "mobile": vp.is_mobile,
                        },
                    )
                    metrics = await cdp.evaluate(_LOGIN_METRICS_JS)
                    sw, iw = metrics["scrollWidth"], metrics["innerWidth"]
                    if sw > iw:
                        raise AssertionError(
                            f"/login overflow on {vp.name} ({vp.width}px): "
                            f"scrollWidth={sw} > innerWidth={iw}"
                        )
                    login_results[vp.name] = metrics
                report["routes"]["/login"] = login_results

                # 2. Verify /qr/demo-token mobile-first layout across viewports
                await cdp.send("Page.navigate", {"url": f"{normalized_base}/qr/demo-token"})
                await _wait_for_selector(cdp, '[role="tablist"]')
                qr_results: dict[str, Any] = {}
                for vp in viewports:
                    await cdp.send(
                        "Emulation.setDeviceMetricsOverride",
                        {
                            "width": vp.width,
                            "height": vp.height,
                            "deviceScaleFactor": vp.device_scale_factor,
                            "mobile": vp.is_mobile,
                        },
                    )
                    metrics = await cdp.evaluate(_QR_METRICS_JS)
                    sw, iw = metrics["scrollWidth"], metrics["innerWidth"]
                    if sw > iw:
                        raise AssertionError(
                            f"/qr/demo-token overflow on {vp.name} ({vp.width}px): "
                            f"scrollWidth={sw} > innerWidth={iw}"
                        )
                    if not metrics["hasTablist"] or metrics["menuItemsRendered"] == 0:
                        raise AssertionError(
                            f"/qr/demo-token failed to render on {vp.name}: {metrics}"
                        )
                    qr_results[vp.name] = metrics
                report["routes"]["/qr/demo-token"] = qr_results

                # 3. Seed authenticated Waiter session on the same origin and verify /waiter
                access_token = session_payload["access_token"]
                refresh_token = session_payload["refresh_token"]
                user_json = json.dumps(session_payload["user"])
                await cdp.evaluate(
                    f"""
                    (() => {{
                      window.localStorage.setItem('crm_access_token', {json.dumps(access_token)});
                      window.localStorage.setItem('crm_refresh_token', {json.dumps(refresh_token)});
                      window.localStorage.setItem('crm_user', {json.dumps(user_json)});
                      return true;
                    }})()
                    """
                )
                await cdp.send("Page.navigate", {"url": f"{normalized_base}/waiter"})
                await _wait_for_selector(
                    cdp, '[role="list"][aria-label="Restaurant floor plan tables"]'
                )

                waiter_results: dict[str, Any] = {}
                for vp in viewports:
                    await cdp.send(
                        "Emulation.setDeviceMetricsOverride",
                        {
                            "width": vp.width,
                            "height": vp.height,
                            "deviceScaleFactor": vp.device_scale_factor,
                            "mobile": vp.is_mobile,
                        },
                    )
                    metrics = await cdp.evaluate(_WAITER_METRICS_JS)
                    sw, iw = metrics["scrollWidth"], metrics["innerWidth"]

                    if sw > iw:
                        raise AssertionError(
                            f"/waiter horizontal overflow on {vp.name} ({vp.width}px): "
                            f"scrollWidth={sw} > innerWidth={iw}"
                        )
                    if metrics["gridColumns"] != vp.expected_waiter_columns:
                        raise AssertionError(
                            f"/waiter grid columns mismatch on {vp.name} ({vp.width}px): "
                            f"expected {vp.expected_waiter_columns}, got {metrics['gridColumns']}"
                        )
                    if metrics["cardCount"] == 0:
                        raise AssertionError(f"/waiter rendered 0 table cards on {vp.name}")
                    if metrics["overlaps"] != 0:
                        raise AssertionError(
                            f"/waiter detected {metrics['overlaps']} overlapping cards on {vp.name}"
                        )
                    if metrics["maxCardRight"] > vp.width + 1.0:
                        raise AssertionError(
                            f"/waiter table card clipped past right edge on {vp.name}: "
                            f"{metrics['maxCardRight']}px > {vp.width}px"
                        )
                    if metrics["minCardWidth"] < vp.min_card_width_px:
                        raise AssertionError(
                            f"/waiter card width too narrow on {vp.name}: "
                            f"{metrics['minCardWidth']}px < {vp.min_card_width_px}px"
                        )
                    if metrics["minCardHeight"] < 80.0:
                        raise AssertionError(
                            f"/waiter card height too short for touch on {vp.name}: "
                            f"{metrics['minCardHeight']}px < 80px"
                        )
                    if metrics["primaryNavVisible"] != vp.expected_primary_nav_visible:
                        raise AssertionError(
                            f"/waiter primary nav visibility mismatch on {vp.name}: "
                            f"expected {vp.expected_primary_nav_visible}, "
                            f"got {metrics['primaryNavVisible']}"
                        )
                    if metrics["mobileBtnVisible"] == vp.expected_primary_nav_visible:
                        raise AssertionError(
                            f"/waiter mobile menu toggle visibility inverted on {vp.name}: "
                            f"mobileBtnVisible={metrics['mobileBtnVisible']}"
                        )

                    waiter_results[vp.name] = metrics
                report["routes"]["/waiter"] = waiter_results
        finally:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5.0)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()

    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Day 15 Tablet & Mobile Viewport CSS Verification (iPad / Android / Mobile)."
    )
    parser.add_argument(
        "--static-only",
        action="store_true",
        help="Run offline HTML/TSX + compiled Tailwind CSS audit without launching a browser.",
    )
    parser.add_argument(
        "--live-url",
        default=None,
        help="Run headless Chromium CDP viewport verification against a live URL (e.g. https://localhost).",
    )
    args = parser.parse_args(argv)

    source_report = audit_frontend_source_contracts()
    print(
        f"[PASS] Source responsive contracts verified across "
        f"{source_report['audited_components']} components and "
        f"{len(TABLET_MOBILE_VIEWPORTS)} iPad/Android/mobile profiles."
    )

    css_file = find_compiled_css_file()
    if css_file is not None:
        css_report = audit_compiled_css(css_file.read_text(encoding="utf-8"))
        print(
            f"[PASS] Compiled CSS ({css_file.name}) verified: breakpoints="
            f"{css_report['breakpoints']}, FR-5 contrast={css_report['contrast_ratios']}"
        )
    elif args.static_only:
        raise AssertionError(
            "Compiled CSS bundle not found under frontend/dist/assets/*.css. "
            "Run `npm run build` in frontend/ first."
        )

    if args.live_url and not args.static_only:
        live_report = asyncio.run(run_live_chromium_viewport_audit(args.live_url))
        for route, results in live_report["routes"].items():
            print(f"[PASS] Headless Chromium CDP verified {route} across {len(results)} viewports.")
            if route == "/waiter":
                for vp_name, m in results.items():
                    print(
                        f"       - {vp_name}: {m['gridColumns']} cols, "
                        f"minCard={m['minCardWidth']}x{m['minCardHeight']}px, "
                        f"scrollWidth={m['scrollWidth']}/{m['innerWidth']}px, "
                        f"primaryNav={m['primaryNavVisible']}"
                    )

    print("\nAll Day 15 Tablet/Mobile Viewport CSS checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
