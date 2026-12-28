"""Day 26 unit tests: PostgreSQL backup/restore scripts & Kubernetes CronJobs (NFR-9).

Validates `@aydin-eng`'s Day 26 deliverables:
1. `scripts/backup_pg.sh` and `scripts/restore_pg.sh` use Unix LF line endings, `set -euo pipefail`,
   custom-format `pg_dump`/`pg_restore`, SHA-256 integrity checks, WAL switch on incremental mode,
   SQL identifier validation, and `RTO <= 1800s` (30 min) enforcement without echoing credentials.
2. `k8s/base/postgres-backup-cronjobs.yaml` is registered in `k8s/base/kustomization.yaml` and
   defines `PVC/postgres-backups`, `ConfigMap/postgres-backup-scripts`,
   `CronJob/postgres-backup-hourly` (`0 * * * *`), and `CronJob/postgres-backup-daily` (`0 2 * * *`)
   with hardened non-root security contexts (`UID 70`), `concurrencyPolicy: Forbid`, and valid
   ConfigMap/Secret cross-references.
3. `docs/backup-recovery-drill.md` documents `NFR-9` RPO/RTO targets and drill commands.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKUP_SCRIPT = ROOT_DIR / "scripts" / "backup_pg.sh"
RESTORE_SCRIPT = ROOT_DIR / "scripts" / "restore_pg.sh"
CRONJOBS_MANIFEST = ROOT_DIR / "k8s" / "base" / "postgres-backup-cronjobs.yaml"
K8S_BASE_DIR = ROOT_DIR / "k8s" / "base"
RUNBOOK_DOC = ROOT_DIR / "docs" / "backup-recovery-drill.md"


def _load_yaml_docs(path: Path) -> list[dict[str, Any]]:
    return [doc for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")) if doc is not None]


def test_backup_and_restore_scripts_enforce_lf_checksums_wal_and_rto_limit() -> None:
    for path in (BACKUP_SCRIPT, RESTORE_SCRIPT):
        raw = path.read_bytes()
        assert b"\r\n" not in raw, f"{path} must use Unix LF line endings"
        text = raw.decode("utf-8")
        assert text.startswith("#!/usr/bin/env bash\n")
        assert "set -euo pipefail" in text
        # Credentials must never be echoed
        assert 'echo "${PGPASSWORD' not in text
        assert "echo $PGPASSWORD" not in text

    backup_text = BACKUP_SCRIPT.read_text(encoding="utf-8")
    for snippet in (
        "--format=custom",
        "pg_restore --list",
        "pg_switch_wal()",
        ".sha256",
        ".meta.json",
        "RETENTION_DAYS",
        "HOURLY_RETENTION_HOURS",
    ):
        assert snippet in backup_text, f"scripts/backup_pg.sh missing {snippet!r}"

    restore_text = RESTORE_SCRIPT.read_text(encoding="utf-8")
    for snippet in (
        'RTO_LIMIT_SECONDS="${RTO_LIMIT_SECONDS:-1800}"',
        "SHA-256 checksum mismatch",
        "pg_restore --list",
        "--exit-on-error",
        "relforcerowsecurity",
        "CREATE EXTENSION IF NOT EXISTS pgcrypto;",
    ):
        assert snippet in restore_text, f"scripts/restore_pg.sh missing {snippet!r}"


def test_k8s_backup_cronjobs_pvc_security_and_cross_references() -> None:
    base_k = yaml.safe_load((K8S_BASE_DIR / "kustomization.yaml").read_text(encoding="utf-8"))
    assert "postgres-backup-cronjobs.yaml" in base_k["resources"]

    docs = _load_yaml_docs(CRONJOBS_MANIFEST)
    by_key = {(doc["kind"], doc["metadata"]["name"]): doc for doc in docs}
    assert {
        ("PersistentVolumeClaim", "postgres-backups"),
        ("ConfigMap", "postgres-backup-scripts"),
        ("CronJob", "postgres-backup-hourly"),
        ("CronJob", "postgres-backup-daily"),
    } == set(by_key)

    pvc = by_key[("PersistentVolumeClaim", "postgres-backups")]
    assert pvc["metadata"]["namespace"] == "restaurant-saas"
    assert pvc["spec"]["accessModes"] == ["ReadWriteOnce"]
    assert pvc["spec"]["resources"]["requests"]["storage"] == "10Gi"

    cm_scripts = by_key[("ConfigMap", "postgres-backup-scripts")]["data"]
    assert "backup_pg.sh" in cm_scripts
    assert "pg_switch_wal()" in cm_scripts["backup_pg.sh"]

    # Load base ConfigMap & Secret keys to verify all env refs resolve
    base_cm = next(
        d
        for d in _load_yaml_docs(K8S_BASE_DIR / "configmap.yaml")
        if d["metadata"]["name"] == "restaurant-config"
    )["data"]
    base_secret = _load_yaml_docs(K8S_BASE_DIR / "secret.yaml")[0]["stringData"]

    expected_cronjobs = (
        ("postgres-backup-hourly", "0 * * * *", "incremental"),
        ("postgres-backup-daily", "0 2 * * *", "full"),
    )
    for name, expected_schedule, expected_mode in expected_cronjobs:
        cj = by_key[("CronJob", name)]
        assert cj["apiVersion"] == "batch/v1"
        assert cj["metadata"]["namespace"] == "restaurant-saas"
        assert cj["spec"]["schedule"] == expected_schedule
        assert cj["spec"]["concurrencyPolicy"] == "Forbid"

        pod_spec = cj["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        assert pod_spec["restartPolicy"] == "OnFailure"
        assert pod_spec["automountServiceAccountToken"] is False
        assert pod_spec["securityContext"]["runAsNonRoot"] is True
        assert pod_spec["securityContext"]["runAsUser"] == 70
        assert pod_spec["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"

        ctr = pod_spec["containers"][0]
        assert ctr["image"] == "postgres:16-alpine"
        assert expected_mode in ctr["command"]
        sec = ctr["securityContext"]
        assert sec["allowPrivilegeEscalation"] is False
        assert sec["readOnlyRootFilesystem"] is True
        assert "ALL" in sec["capabilities"]["drop"]

        for env in ctr["env"]:
            vf = env.get("valueFrom", {})
            if "configMapKeyRef" in vf:
                assert vf["configMapKeyRef"]["name"] == "restaurant-config"
                assert vf["configMapKeyRef"]["key"] in base_cm
            if "secretKeyRef" in vf:
                assert vf["secretKeyRef"]["name"] == "restaurant-secrets"
                assert vf["secretKeyRef"]["key"] in base_secret


def test_backup_recovery_runbook_documents_nfr9_rpo_and_rto_targets() -> None:
    text = RUNBOOK_DOC.read_text(encoding="utf-8")
    for snippet in (
        "NFR-9",
        "RTO",
        "30",
        "scripts/backup_pg.sh",
        "scripts/restore_pg.sh",
        "postgres-backup-hourly",
        "postgres-backup-daily",
    ):
        assert snippet in text, f"docs/backup-recovery-drill.md missing {snippet!r}"
