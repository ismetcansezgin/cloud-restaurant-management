"""Unit tests for Day 15 tablet & mobile viewport CSS testing (iPad/Android breakpoints)."""

from __future__ import annotations

from pathlib import Path

import pytest
from scripts.verify_viewport_css import (
    TABLET_MOBILE_VIEWPORTS,
    audit_compiled_css,
    audit_frontend_source_contracts,
    compute_waiter_grid_card_width_px,
    contrast_ratio,
    extract_theme_table_tokens,
    find_compiled_css_file,
)

ROOT_DIR = Path(__file__).resolve().parents[2]
FRONTEND_DIR = ROOT_DIR / "frontend"
INDEX_CSS = FRONTEND_DIR / "src" / "index.css"
CI_WORKFLOW = ROOT_DIR / ".github" / "workflows" / "ci.yml"
VIEWPORT_DOC = ROOT_DIR / "docs" / "viewport-css-matrix.md"


def test_tablet_mobile_viewport_matrix_covers_ipad_android_and_mobile_breakpoints() -> None:
    widths = {vp.width for vp in TABLET_MOBILE_VIEWPORTS}
    # Covers compact mobile (360), iPhone (390), Android 7" (600),
    # iPad Portrait (768, 820), Android Tablet Portrait (800),
    # iPad Landscape (1024), Android Tablet Landscape (1280)
    assert {360, 390, 600, 768, 800, 820, 1024, 1280}.issubset(widths)

    for vp in TABLET_MOBILE_VIEWPORTS:
        cols, card_w = compute_waiter_grid_card_width_px(vp.width)
        assert cols == vp.expected_waiter_columns, (
            f"{vp.name}: expected {vp.expected_waiter_columns} cols, got {cols}"
        )
        assert card_w >= vp.min_card_width_px, (
            f"{vp.name}: card width {card_w:.1f}px < min {vp.min_card_width_px}px"
        )
        assert vp.expected_primary_nav_visible == (vp.width >= 768)
        assert vp.expected_ws_full_label == (vp.width >= 640)


def test_frontend_source_responsive_contracts_and_fr5_wcag_contrast() -> None:
    report = audit_frontend_source_contracts(FRONTEND_DIR)
    assert "width=device-width" in report["viewport_meta"]
    assert report["audited_components"] == 6
    assert len(report["geometry"]) == len(TABLET_MOBILE_VIEWPORTS)

    # Verify FR-5 table status tokens in index.css achieve WCAG AAA (>= 7.0:1) in Light & Dark
    raw_css = INDEX_CSS.read_text(encoding="utf-8")
    tokens = extract_theme_table_tokens(raw_css)
    for theme_name in ("light", "dark"):
        for status_name in ("empty", "occupied", "awaiting"):
            fg = tokens[theme_name][f"{status_name}_fg"]
            bg = tokens[theme_name][f"{status_name}_bg"]
            ratio = contrast_ratio(fg, bg)
            assert ratio >= 7.0, (
                f"FR-5 {theme_name}/{status_name} contrast {ratio:.2f}:1 fell below 7.0:1 AAA"
            )


def test_compiled_css_auditor_accepts_valid_bundle_and_rejects_missing_breakpoints() -> None:
    sample_valid_css = "\n".join(
        [
            INDEX_CSS.read_text(encoding="utf-8"),
            ".grid-cols-2{grid-template-columns:repeat(2,minmax(0,1fr))}",
            "@media(min-width:640px){.sm\\:grid-cols-3{"
            "grid-template-columns:repeat(3,minmax(0,1fr))}}",
            "@media(min-width:768px){.md\\:flex{display:flex}}",
            "@media(min-width:1024px){.lg\\:grid-cols-4{"
            "grid-template-columns:repeat(4,minmax(0,1fr))}}",
            "@media(min-width:1280px){.xl\\:grid-cols-3{"
            "grid-template-columns:repeat(3,minmax(0,1fr))}}",
        ]
    )
    audit = audit_compiled_css(sample_valid_css)
    assert audit["breakpoints"] == ["640px", "768px", "1024px", "1280px"]
    assert audit["waiter_grid_tracks"] == [2, 3, 4]
    assert all(r >= 7.0 for r in audit["contrast_ratios"].values())

    # Missing 768px (iPad portrait breakpoint) must fail loudly
    broken_css = sample_valid_css.replace("768px", "767px")
    with pytest.raises(AssertionError, match="768px"):
        audit_compiled_css(broken_css)

    # Low-contrast FR-5 badge tokens must fail loudly
    low_contrast_css = sample_valid_css.replace(
        "--color-table-empty-fg: 20 83 45;",
        "--color-table-empty-fg: 210 245 220;",
    )
    with pytest.raises(AssertionError, match="contrast"):
        audit_compiled_css(low_contrast_css)

    # If a local Vite production build exists, audit the real compiled CSS bundle too
    compiled = find_compiled_css_file(FRONTEND_DIR)
    if compiled is not None:
        real_audit = audit_compiled_css(compiled.read_text(encoding="utf-8"))
        assert real_audit["breakpoints"] == ["640px", "768px", "1024px", "1280px"]


def test_ci_and_docs_wire_day15_viewport_css_verification() -> None:
    ci_text = CI_WORKFLOW.read_text(encoding="utf-8")
    assert "scripts/verify_viewport_css.py" in ci_text
    assert "--static-only" in ci_text

    doc_text = VIEWPORT_DOC.read_text(encoding="utf-8")
    for expected in ("768", "800", "1024", "1280", "360", "verify_viewport_css.py"):
        assert expected in doc_text, f"Missing {expected!r} in docs/viewport-css-matrix.md"
