# Tablet & Mobile Viewport CSS Verification Matrix (Day 15)

**Scope:** Waiter Tablet Floor Plan (`/waiter`), Staff Login (`/login`), and Customer QR Mobile (`/qr/:token`)  
**Related Requirements:** `FR-5`, `US-1`, `NFR-7`, `NFR-12`  
**Verification Tool:** [`scripts/verify_viewport_css.py`](../scripts/verify_viewport_css.py)

---

## 1. Verified Device Breakpoint Matrix

| Profile | Target Device Class | Viewport (`W × H`) | Tailwind Tier | Waiter Grid Cols | Primary Nav (`md:`) | WS Badge Label (`sm:`) | Measured Card Width | Horizontal Overflow |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `mobile-compact-360` | Android Compact Mobile | `360 × 800` | `< sm` | `2` | Mobile drawer | Compact | `131 px` | `0 px` |
| `iphone-14-390` | iOS Safari Mobile | `390 × 844` | `< sm` | `2` | Mobile drawer | Compact | `146 px` | `0 px` |
| `android-tablet-7in-600` | Android 7–8" Tablet Portrait | `600 × 960` | `< sm` | `2` | Mobile drawer | Compact | `251 px` | `0 px` |
| `ipad-mini-portrait-768` | iPad / iPad Mini Portrait | `768 × 1024` | `md` | `3` | Inline bar | Full | `212.7 px` | `0 px` |
| `android-tablet-portrait-800` | Galaxy Tab / Pixel Tablet Portrait | `800 × 1280` | `md` | `3` | Inline bar | Full | `223.3 px` | `0 px` |
| `ipad-air-portrait-820` | iPad Air Portrait | `820 × 1180` | `md` | `3` | Inline bar | Full | `230 px` | `0 px` |
| `ipad-landscape-1024` | iPad Landscape | `1024 × 768` | `lg` | `4` | Inline bar + Staff badge | Full | `215.8 px` | `0 px` |
| `android-tablet-landscape-1280` | Android Tablet Landscape / KDS | `1280 × 800` | `xl` | `4` | Inline bar + Staff badge | Full | `279.8 px` | `0 px` |

---

## 2. FR-5 Color-Coded Table Status Contrast Audit (WCAG 2.1)

All 6 Light and Dark theme table status badge combinations in `frontend/src/index.css` exceed **WCAG AAA (`7.0:1`)**:

| Table Status (`FR-5`) | Light Theme (`:root`) | Dark Theme (`.dark`) | Status |
| :--- | :---: | :---: | :---: |
| **Empty** (Green) | `8.30:1` | `7.58:1` | PASS (`>= 7.0:1` AAA) |
| **Occupied** (Blue) | `8.49:1` | `7.29:1` | PASS (`>= 7.0:1` AAA) |
| **Awaiting Order** (Yellow/Amber) | `8.15:1` | `7.28:1` | PASS (`>= 7.0:1` AAA) |

---

## 3. Running Viewport CSS Verification

### Offline Source & Compiled Tailwind CSS Audit (runs in `frontend-build` CI job)
```bash
cd frontend && npm run build && cd ..
python scripts/verify_viewport_css.py --static-only
```

### Live Headless Chromium CDP Audit (runs in `live-stack-smoke` CI job)
```bash
docker compose up -d --build
python scripts/verify_viewport_css.py --live-url https://localhost
```

Or via `pytest`:
```bash
pytest tests/unit/test_tablet_mobile_viewport_css_day15.py -v
pytest tests/integration/test_tablet_mobile_viewport_live.py -v
```
