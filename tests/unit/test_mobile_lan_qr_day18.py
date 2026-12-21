"""Unit tests for Day 18 mobile LAN QR access (`https://<local-ip>/qr/:token`)."""

from __future__ import annotations

import ipaddress
from pathlib import Path

from scripts.verify_mobile_lan_qr import (
    MOBILE_BROWSER_PROFILES,
    audit_mobile_lan_infra_contracts,
    build_lan_qr_url,
    detect_local_lan_ip,
    is_private_lan_origin,
)

ROOT_DIR = Path(__file__).resolve().parents[2]
CI_WORKFLOW = ROOT_DIR / ".github" / "workflows" / "ci.yml"
LAN_GUIDE = ROOT_DIR / "docs" / "mobile-lan-qr-guide.md"


def test_day18_mobile_lan_infra_contracts_and_dynamic_origin() -> None:
    report = audit_mobile_lan_infra_contracts(ROOT_DIR)
    assert report["cors_regex_active"] is True
    assert report["ios_x509_compliant"] is True
    assert "ios-safari-iphone14" in report["mobile_profiles"]
    assert "android-chrome-pixel7" in report["mobile_profiles"]

    detected = detect_local_lan_ip()
    parsed = ipaddress.ip_address(detected)
    assert parsed.version == 4


def test_day18_private_lan_cors_regex_allows_rfc1918_https_and_rejects_untrusted() -> None:
    allowed_origins = (
        "https://localhost",
        "https://127.0.0.1",
        "https://192.168.1.42",
        "https://192.168.0.105:8443",
        "https://10.0.0.12",
        "https://172.16.4.8",
        "https://172.31.255.1",
    )
    for origin in allowed_origins:
        assert is_private_lan_origin(origin) is True, f"Should allow LAN origin {origin!r}"

    rejected_origins = (
        "http://192.168.1.42",  # plain HTTP disallowed
        "https://evil.example",
        "https://192.168.1.42.evil.example",
        "https://8.8.8.8",  # public IP
        "https://172.15.0.1",  # outside 172.16-31/12
        "https://172.32.0.1",  # outside 172.16-31/12
        "",
    )
    for origin in rejected_origins:
        assert is_private_lan_origin(origin) is False, f"Should reject origin {origin!r}"


def test_day18_build_lan_qr_url_and_mobile_profiles() -> None:
    assert (
        build_lan_qr_url("192.168.1.42", "abc.def.ghi")
        == "https://192.168.1.42/qr/abc.def.ghi"
    )
    assert (
        build_lan_qr_url("10.0.0.7", "tok/1", https_port=8443)
        == "https://10.0.0.7:8443/qr/tok%2F1"
    )

    names = {p.name for p in MOBILE_BROWSER_PROFILES}
    assert names == {"ios-safari-iphone14", "android-chrome-pixel7"}
    for profile in MOBILE_BROWSER_PROFILES:
        assert 360 <= profile.width <= 430
        assert profile.device_scale_factor >= 2.0


def test_day18_ci_and_guide_wire_mobile_lan_qr_verification() -> None:
    ci_text = CI_WORKFLOW.read_text(encoding="utf-8")
    assert "scripts/verify_mobile_lan_qr.py" in ci_text
    assert "python3 scripts/verify_mobile_lan_qr.py --static-only" in ci_text

    guide_text = LAN_GUIDE.read_text(encoding="utf-8")
    for expected in (
        "LAN_IP",
        "https://<local-ip>/qr/:token",
        "iOS Safari",
        "Android Chrome",
        "CORS_ORIGIN_REGEX",
        "verify_mobile_lan_qr.py",
    ):
        assert expected in guide_text, f"Missing {expected!r} in docs/mobile-lan-qr-guide.md"
