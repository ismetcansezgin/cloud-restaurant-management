"""Unit tests verifying Day 32 README.md and RESPONSIBILITIES.md links & traceability matrix."""

from __future__ import annotations

import re
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
README_PATH = ROOT_DIR / "README.md"
RESP_PATH = ROOT_DIR / "RESPONSIBILITIES.md"

_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")


def _check_relative_links(md_path: Path) -> list[str]:
    text = md_path.read_text(encoding="utf-8")
    broken: list[str] = []
    for raw_target in _LINK_RE.findall(text):
        target = raw_target.strip().split("#", 1)[0]
        if not target or target.startswith(("http://", "https://", "mailto:")):
            continue
        resolved = (md_path.parent / target).resolve()
        if not resolved.exists():
            broken.append(f"{md_path.name}: broken link '{raw_target}' -> {resolved}")
    return broken


def test_readme_and_responsibilities_have_zero_broken_local_links() -> None:
    broken = _check_relative_links(README_PATH) + _check_relative_links(RESP_PATH)
    assert broken == [], "\n".join(broken)


def test_readme_covers_all_functional_and_non_functional_requirements() -> None:
    text = README_PATH.read_text(encoding="utf-8")
    for idx in range(1, 10):
        assert f"**FR-{idx}**" in text, f"Missing FR-{idx} in README verification matrix"
    for idx in range(1, 14):
        assert f"**NFR-{idx}**" in text, f"Missing NFR-{idx} in README verification matrix"


def test_readme_and_responsibilities_list_all_services_and_team_members() -> None:
    readme = README_PATH.read_text(encoding="utf-8")
    resp = RESP_PATH.read_text(encoding="utf-8")
    for service in (
        "auth-service",
        "menu-stock-service",
        "order-service",
        "billing-reports-service",
        "realtime-gateway",
        "stock-worker",
        "frontend",
    ):
        assert service in readme, f"Missing {service} in README.md"
    for handle in ("@aydin-eng", "@ismetcansezgin", "@Metehan29", "@Nizco07"):
        assert handle in readme, f"Missing {handle} in README.md"
        assert handle in resp, f"Missing {handle} in RESPONSIBILITIES.md"
