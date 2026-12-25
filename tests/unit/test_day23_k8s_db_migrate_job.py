"""Day 23 unit tests for the K8s DB migrate/seed Job, Dockerfile.migrator, and bootstrap runner."""

from __future__ import annotations

import shutil
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
import yaml
from scripts.run_db_bootstrap import (
    BootstrapConfig,
    load_config_from_env,
    parse_bool_env,
    run_bootstrap,
    wait_for_database,
)
from scripts.seed import SeedSummary

ROOT_DIR = Path(__file__).resolve().parents[2]
JOB_MANIFEST_PATH = ROOT_DIR / "k8s" / "base" / "db-migrate-job.yaml"
MIGRATOR_DOCKERFILE_PATH = ROOT_DIR / "infra" / "docker" / "Dockerfile.migrator"


def test_k8s_db_migrate_job_manifest_hardening_and_secrets_contract() -> None:
    """Validate namespace, lifecycle, non-root security context, limits, and secret refs."""
    doc = yaml.safe_load(JOB_MANIFEST_PATH.read_text(encoding="utf-8"))
    assert doc["apiVersion"] == "batch/v1"
    assert doc["kind"] == "Job"
    assert doc["metadata"]["name"] == "db-migrate-seed"
    assert doc["metadata"]["namespace"] == "restaurant-saas"
    labels = doc["metadata"]["labels"]
    assert labels["app.kubernetes.io/name"] == "db-migrate-seed"
    assert labels["app.kubernetes.io/component"] == "database-bootstrap"
    assert labels["app.kubernetes.io/part-of"] == "cloud-restaurant-management"

    spec = doc["spec"]
    assert spec["backoffLimit"] == 4
    assert spec["activeDeadlineSeconds"] == 600
    assert spec["ttlSecondsAfterFinished"] == 3600

    pod_spec = spec["template"]["spec"]
    assert pod_spec["restartPolicy"] == "OnFailure"
    assert pod_spec["automountServiceAccountToken"] is False
    pod_sec = pod_spec["securityContext"]
    assert pod_sec["runAsNonRoot"] is True
    assert pod_sec["runAsUser"] == 10001
    assert pod_sec["runAsGroup"] == 10001
    assert pod_sec["fsGroup"] == 10001
    assert pod_sec["seccompProfile"]["type"] == "RuntimeDefault"

    containers = pod_spec["containers"]
    assert len(containers) == 1
    container = containers[0]
    assert container["name"] == "db-migrate-seed"
    assert container["image"] == "restaurant-db-migrator:dev"
    assert container["command"] == ["python", "/app/scripts/run_db_bootstrap.py"]

    sec = container["securityContext"]
    assert sec["allowPrivilegeEscalation"] is False
    assert sec["readOnlyRootFilesystem"] is True
    assert sec["runAsNonRoot"] is True
    assert sec["runAsUser"] == 10001
    assert sec["runAsGroup"] == 10001
    assert sec["capabilities"]["drop"] == ["ALL"]

    resources = container["resources"]
    assert resources["requests"] == {"cpu": "100m", "memory": "128Mi"}
    assert resources["limits"] == {"cpu": "500m", "memory": "512Mi"}

    env_by_name = {entry["name"]: entry for entry in container["env"]}
    for cfg_key in ("APP_ENV", "LOG_LEVEL", "RUN_DEMO_SEED", "ALLOW_PRODUCTION_SEED"):
        ref = env_by_name[cfg_key]["valueFrom"]["configMapKeyRef"]
        assert ref["name"] == "restaurant-config"
        assert ref["key"] == cfg_key
        assert ref["optional"] is True

    db_secret_ref = env_by_name["DATABASE_ADMIN_URL"]["valueFrom"]["secretKeyRef"]
    assert db_secret_ref == {"name": "restaurant-secrets", "key": "DATABASE_ADMIN_URL"}
    seed_pw_ref = env_by_name["SEED_DEFAULT_PASSWORD"]["valueFrom"]["secretKeyRef"]
    assert seed_pw_ref == {
        "name": "restaurant-secrets",
        "key": "SEED_DEFAULT_PASSWORD",
        "optional": True,
    }

    # Ensure no plaintext URLs or demo passwords leak into manifest
    raw_text = JOB_MANIFEST_PATH.read_text(encoding="utf-8")
    assert "postgresql+asyncpg://" not in raw_text
    assert "DemoPass123!" not in raw_text

    # Writable /tmp emptyDir mount for readOnlyRootFilesystem
    assert container["volumeMounts"] == [{"name": "tmp-dir", "mountPath": "/tmp"}]
    assert pod_spec["volumes"] == [{"name": "tmp-dir", "emptyDir": {"sizeLimit": "64Mi"}}]


def test_migrator_dockerfile_multistage_nonroot_contract() -> None:
    """Validate Dockerfile.migrator follows Day 22 multi-stage non-root UID 10001 pattern."""
    src = MIGRATOR_DOCKERFILE_PATH.read_text(encoding="utf-8")
    assert "FROM python:3.12-slim AS source" in src
    assert "FROM ${BASE_IMAGE} AS runtime" in src
    assert "COPY alembic.ini /app/alembic.ini" in src
    assert "COPY alembic /app/alembic" in src
    assert "COPY services/shared /app/services/shared" in src
    assert "COPY scripts/seed.py /app/scripts/seed.py" in src
    assert "COPY scripts/run_db_bootstrap.py /app/scripts/run_db_bootstrap.py" in src
    assert "--chown=appuser:appgroup /app /app" in src
    assert "USER appuser" in src
    assert 'ENTRYPOINT ["python", "/app/scripts/run_db_bootstrap.py"]' in src


def test_kustomize_and_kubectl_client_dry_run(tmp_path: Path) -> None:
    """Render db-migrate-job.yaml via kustomize and validate with kubectl client dry-run."""
    kubectl = shutil.which("kubectl")
    if kubectl is None:
        pytest.skip("kubectl binary is not installed in this environment.")

    staged_job = tmp_path / "db-migrate-job.yaml"
    staged_job.write_text(JOB_MANIFEST_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "kustomization.yaml").write_text(
        "apiVersion: kustomize.config.k8s.io/v1beta1\n"
        "kind: Kustomization\n"
        "resources:\n"
        "  - db-migrate-job.yaml\n",
        encoding="utf-8",
    )

    kustomize_res = subprocess.run(
        [kubectl, "kustomize", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert kustomize_res.returncode == 0, kustomize_res.stderr
    assert kustomize_res.stderr.strip() == ""

    rendered = yaml.safe_load(kustomize_res.stdout)
    assert rendered["apiVersion"] == "batch/v1"
    assert rendered["kind"] == "Job"
    assert rendered["metadata"]["name"] == "db-migrate-seed"
    assert rendered["metadata"]["namespace"] == "restaurant-saas"

    # Run `kubectl apply --dry-run=client` only when a cluster API endpoint is reachable.
    cluster_check = subprocess.run(
        [kubectl, "cluster-info", "--request-timeout=2s"],
        capture_output=True,
        text=True,
        check=False,
    )
    if cluster_check.returncode == 0:
        dry_run_res = subprocess.run(
            [kubectl, "apply", "--dry-run=client", "-f", "-"],
            input=kustomize_res.stdout,
            capture_output=True,
            text=True,
            check=False,
        )
        assert dry_run_res.returncode == 0, dry_run_res.stderr
        assert "warning" not in dry_run_res.stderr.lower()


def test_bootstrap_config_parsing_and_production_seed_guard() -> None:
    """Validate strict boolean parsing, required DB URL, and production demo-seed block."""
    assert parse_bool_env("RUN_DEMO_SEED", None) is False
    assert parse_bool_env("RUN_DEMO_SEED", "true") is True
    assert parse_bool_env("RUN_DEMO_SEED", "1") is True
    assert parse_bool_env("RUN_DEMO_SEED", "yes") is True
    assert parse_bool_env("RUN_DEMO_SEED", "ON") is True
    assert parse_bool_env("RUN_DEMO_SEED", "false") is False
    assert parse_bool_env("RUN_DEMO_SEED", "0") is False
    assert parse_bool_env("RUN_DEMO_SEED", "") is False

    with pytest.raises(ValueError, match="Invalid boolean value"):
        parse_bool_env("RUN_DEMO_SEED", "maybe")

    with pytest.raises(ValueError, match="DATABASE_ADMIN_URL is required"):
        load_config_from_env({})

    with pytest.raises(ValueError, match="ALLOW_PRODUCTION_SEED=true"):
        load_config_from_env(
            {
                "DATABASE_ADMIN_URL": "postgresql+asyncpg://postgres:pw@postgres:5432/db",
                "APP_ENV": "production",
                "RUN_DEMO_SEED": "true",
            }
        )

    allowed = load_config_from_env(
        {
            "DATABASE_ADMIN_URL": "postgresql+asyncpg://postgres:pw@postgres:5432/db",
            "APP_ENV": "production",
            "RUN_DEMO_SEED": "true",
            "ALLOW_PRODUCTION_SEED": "true",
            "DB_WAIT_TIMEOUT_SECONDS": "30",
            "DB_WAIT_INTERVAL_SECONDS": "1.5",
        }
    )
    assert allowed.run_demo_seed is True
    assert allowed.allow_production_seed is True
    assert allowed.wait_timeout_seconds == 30.0
    assert allowed.wait_interval_seconds == 1.5

    staging = load_config_from_env(
        {
            "DATABASE_ADMIN_URL": "postgresql+asyncpg://postgres:pw@postgres:5432/db",
            "APP_ENV": "staging",
            "RUN_DEMO_SEED": "true",
        }
    )
    assert staging.app_env == "staging"
    assert staging.run_demo_seed is True


@pytest.mark.asyncio
async def test_wait_for_database_retries_and_times_out() -> None:
    """Ensure readiness polling retries transient failures and raises TimeoutError cleanly."""
    calls = 0

    async def flaky_probe(_url: str) -> None:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise ConnectionRefusedError("starting up")

    attempts = await wait_for_database(
        "postgresql+asyncpg://postgres:pw@postgres:5432/db",
        timeout_seconds=2.0,
        interval_seconds=0.01,
        probe_fn=flaky_probe,
    )
    assert attempts == 3

    async def always_down(_url: str) -> None:
        raise OSError("db unreachable")

    with pytest.raises(TimeoutError, match="PostgreSQL was not ready"):
        await wait_for_database(
            "postgresql+asyncpg://postgres:pw@postgres:5432/db",
            timeout_seconds=0.03,
            interval_seconds=0.01,
            probe_fn=always_down,
        )


@pytest.mark.asyncio
async def test_run_bootstrap_orchestration_lock_release_and_no_secret_logs(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify wait -> lock -> migrate -> optional seed order, unlock on error, and clean logs."""
    secret_pw = "SuperSecretPgPass_Day23!"
    secret_url = f"postgresql+asyncpg://postgres:{secret_pw}@postgres:5432/restaurant_saas"
    trace: list[str] = []

    async def fake_wait(_cfg: BootstrapConfig) -> None:
        trace.append("wait")

    @asynccontextmanager
    async def fake_lock(_url: str) -> Any:
        trace.append("lock_acquire")
        try:
            yield
        finally:
            trace.append("lock_release")

    def fake_migrate(_path: Path, _url: str) -> None:
        trace.append("migrate")

    async def fake_seed(_url: str) -> SeedSummary:
        trace.append("seed")
        return SeedSummary(
            tenants_created=2,
            tenants_existing=0,
            users_created=8,
            users_existing=0,
            tables_created=24,
            tables_existing=0,
            menu_items_created=30,
            menu_items_existing=0,
        )

    # 1. Migrate only
    res_no_seed = await run_bootstrap(
        BootstrapConfig(database_admin_url=secret_url, run_demo_seed=False, app_env="production"),
        wait_fn=fake_wait,
        lock_ctx=fake_lock,
        migrate_fn=fake_migrate,
        seed_fn=fake_seed,
    )
    assert res_no_seed.migrated is True
    assert res_no_seed.seeded is False
    assert res_no_seed.seed_summary is None
    assert trace == ["wait", "lock_acquire", "migrate", "lock_release"]

    # 2. Migrate + seed
    trace.clear()
    res_seed = await run_bootstrap(
        BootstrapConfig(database_admin_url=secret_url, run_demo_seed=True, app_env="staging"),
        wait_fn=fake_wait,
        lock_ctx=fake_lock,
        migrate_fn=fake_migrate,
        seed_fn=fake_seed,
    )
    assert res_seed.migrated is True
    assert res_seed.seeded is True
    assert res_seed.seed_summary is not None
    assert res_seed.seed_summary.tenants_created == 2
    assert trace == ["wait", "lock_acquire", "migrate", "seed", "lock_release"]

    # 3. Advisory lock still released when migration fails
    trace.clear()

    def failing_migrate(_path: Path, _url: str) -> None:
        trace.append("migrate_fail")
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await run_bootstrap(
            BootstrapConfig(database_admin_url=secret_url, run_demo_seed=True, app_env="staging"),
            wait_fn=fake_wait,
            lock_ctx=fake_lock,
            migrate_fn=failing_migrate,
            seed_fn=fake_seed,
        )
    assert trace == ["wait", "lock_acquire", "migrate_fail", "lock_release"]

    # 4. Zero secret leakage in stdout/stderr JSON logs
    captured = capsys.readouterr()
    assert secret_pw not in captured.out
    assert secret_pw not in captured.err
    assert secret_url not in captured.out
    assert secret_url not in captured.err
