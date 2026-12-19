"""Unit tests for Day 17 KDS audio/visual autoplay unlock verification on Chrome & Edge."""

from __future__ import annotations

from pathlib import Path

from scripts.verify_kds_audio_alerts import (
    AUTOPLAY_BANNER_REGION_LABEL,
    AUTOPLAY_UNLOCK_BUTTON_TEXT,
    EXPECTED_NEW_ORDER_FREQUENCIES_HZ,
    audit_kds_audio_source_contracts,
    discover_chromium_browsers,
)

ROOT_DIR = Path(__file__).resolve().parents[2]
FRONTEND_DIR = ROOT_DIR / "frontend"
CI_WORKFLOW = ROOT_DIR / ".github" / "workflows" / "ci.yml"
REPORT_DOC = ROOT_DIR / "docs" / "kds-audio-autoplay-report.md"


def test_day17_kds_audio_visual_autoplay_source_contracts() -> None:
    report = audit_kds_audio_source_contracts(FRONTEND_DIR)
    assert report["banner_button"] == AUTOPLAY_UNLOCK_BUTTON_TEXT
    assert report["banner_region_label"] == AUTOPLAY_BANNER_REGION_LABEL
    assert report["audited_files"] == 3
    for freq in EXPECTED_NEW_ORDER_FREQUENCIES_HZ:
        assert freq in report["chime_frequencies_hz"]


def test_day17_discover_chromium_browsers_returns_valid_unique_executables() -> None:
    browsers = discover_chromium_browsers()
    assert isinstance(browsers, list)
    seen_paths: set[str] = set()
    for name, exe_path in browsers:
        assert name in {"chrome", "edge", "chromium-env"}
        assert Path(exe_path).is_file(), f"Discovered browser does not exist: {exe_path}"
        normalized = exe_path.lower()
        assert normalized not in seen_paths, f"Duplicate browser path discovered: {exe_path}"
        seen_paths.add(normalized)


def test_day17_ci_and_report_wire_kds_audio_autoplay_verification() -> None:
    ci_text = CI_WORKFLOW.read_text(encoding="utf-8")
    assert "scripts/verify_kds_audio_alerts.py" in ci_text
    assert "python3 scripts/verify_kds_audio_alerts.py --static-only" in ci_text

    doc_text = REPORT_DOC.read_text(encoding="utf-8")
    for expected in (
        "Enable Kitchen Sound Alerts",
        "Google Chrome",
        "Microsoft Edge",
        "659.25",
        "880",
        "crm_kds_audio_muted",
        "verify_kds_audio_alerts.py",
    ):
        assert expected in doc_text, f"Missing {expected!r} in docs/kds-audio-autoplay-report.md"
