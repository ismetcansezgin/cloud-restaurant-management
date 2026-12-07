"""Unit tests verifying the Day 05 GitHub Actions CI workflow configuration."""

from __future__ import annotations

from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
CI_WORKFLOW = ROOT_DIR / ".github" / "workflows" / "ci.yml"


def test_ci_workflow_covers_lint_unit_frontend_and_compose() -> None:
    assert CI_WORKFLOW.is_file(), "Missing .github/workflows/ci.yml"
    text = CI_WORKFLOW.read_text(encoding="utf-8")

    # Minimal permissions and concurrency hygiene
    assert "permissions:\n  contents: read" in text
    assert "concurrency:" in text

    # Triggers on both push and pull_request for main and dev
    assert "push:" in text
    assert "pull_request:" in text
    assert "- main" in text
    assert "- dev" in text

    # Required Day 05 CI jobs & commands
    for expected in (
        "backend-lint:",
        "ruff check services tests scripts alembic",
        "backend-unit:",
        "pytest tests/unit -v --tb=short",
        "frontend-build:",
        "working-directory: frontend",
        "npm ci",
        "npm run typecheck",
        "npm run build",
        "compose-validate:",
        "docker compose config --quiet",
    ):
        assert expected in text, f"Expected {expected!r} in .github/workflows/ci.yml"

    # Uses pinned toolchain version files
    assert "python-version-file: .python-version" in text
    assert "node-version-file: frontend/.node-version" in text
