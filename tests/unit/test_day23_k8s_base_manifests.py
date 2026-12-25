"""Day 23 unit tests: Kubernetes base manifests (`k8s/base/`) schema, security & cross-refs.

Validates `@aydin-eng`'s Day 23 Kubernetes base manifests (`NFR-2`, `NFR-3`, `NFR-13`):
1. `k8s/base/kustomization.yaml` uses `kustomize.config.k8s.io/v1beta1`, targets
   `namespace: restaurant-saas`, avoids deprecated `commonLabels`, and lists valid YAML files.
2. `Namespace/restaurant-saas`, `ConfigMap/restaurant-config`, `ConfigMap/postgres-init-scripts`,
   and `Secret/restaurant-secrets` template define all keys required by backend services,
   StatefulSets, and the Day 23 DB migration/seed Job.
3. PostgreSQL 16 and Redis 7 StatefulSets define PVCs (`volumeClaimTemplates`), headless +
   ClusterIP Services, non-root security contexts (`70` and `999`), and readiness/liveness probes.
4. All 6 backend microservice Deployments + Frontend Deployment enforce non-root execution,
   `readOnlyRootFilesystem: true`, `allowPrivilegeEscalation: false`, `capabilities.drop: [ALL]`,
   `seccompProfile: RuntimeDefault`, resource requests/limits, least-privilege `DATABASE_URL`
   (never `DATABASE_ADMIN_URL`), matching `ClusterIP` Services, and `/healthz` + `/readyz` probes.
5. Every `configMapRef`, `configMapKeyRef`, and `secretKeyRef` cross-references an existing key.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

ROOT_DIR = Path(__file__).resolve().parents[2]
K8S_BASE_DIR = ROOT_DIR / "k8s" / "base"
KUSTOMIZATION_FILE = K8S_BASE_DIR / "kustomization.yaml"
CI_FILE = ROOT_DIR / ".github" / "workflows" / "ci.yml"

EXPECTED_NAMESPACE = "restaurant-saas"
EXPECTED_HTTP_SERVICES: dict[str, tuple[int, int, str, str, int]] = {
    # name: (service_port, container_port, healthz_path, readyz_path, uid)
    "auth-service": (8001, 8001, "/api/v1/auth/healthz", "/api/v1/auth/readyz", 10001),
    "menu-stock-service": (8002, 8002, "/api/v1/menu/healthz", "/api/v1/menu/readyz", 10001),
    "order-service": (8003, 8003, "/api/v1/orders/healthz", "/api/v1/orders/readyz", 10001),
    "billing-reports-service": (8004, 8004, "/api/v1/bills/healthz", "/api/v1/bills/readyz", 10001),
    "realtime-gateway": (8005, 8005, "/ws/healthz", "/ws/readyz", 10001),
    "frontend": (80, 8080, "/healthz", "/readyz", 101),
}


def _load_all_base_documents() -> list[dict[str, Any]]:
    kustomization = yaml.safe_load(KUSTOMIZATION_FILE.read_text(encoding="utf-8"))
    docs: list[dict[str, Any]] = []
    for rel_path in kustomization["resources"]:
        manifest_path = K8S_BASE_DIR / rel_path
        assert manifest_path.is_file(), f"Missing kustomization resource: {manifest_path}"
        parsed = [
            doc
            for doc in yaml.safe_load_all(manifest_path.read_text(encoding="utf-8"))
            if doc is not None
        ]
        assert parsed, f"Manifest {manifest_path} contains no YAML documents"
        docs.extend(parsed)
    return docs


def _index_by_kind_and_name(docs: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    indexed: dict[tuple[str, str], dict[str, Any]] = {}
    for doc in docs:
        key = (str(doc["kind"]), str(doc["metadata"]["name"]))
        assert key not in indexed, f"Duplicate K8s resource {key}"
        indexed[key] = doc
    return indexed


def test_kustomization_structure_and_zero_deprecation_fields() -> None:
    kustomization = yaml.safe_load(KUSTOMIZATION_FILE.read_text(encoding="utf-8"))
    assert kustomization["apiVersion"] == "kustomize.config.k8s.io/v1beta1"
    assert kustomization["kind"] == "Kustomization"
    assert kustomization["namespace"] == EXPECTED_NAMESPACE
    # Avoid deprecated commonLabels field that emits Kustomize warnings
    assert "commonLabels" not in kustomization
    assert "bases" not in kustomization

    expected_files = {
        "namespace.yaml",
        "configmap.yaml",
        "secret.yaml",
        "postgres.yaml",
        "redis.yaml",
        "auth-service.yaml",
        "menu-stock-service.yaml",
        "order-service.yaml",
        "billing-reports-service.yaml",
        "realtime-gateway.yaml",
        "stock-worker.yaml",
        "frontend.yaml",
    }
    assert expected_files.issubset(set(kustomization["resources"]))


def test_namespace_configmaps_and_secrets_template_contracts() -> None:
    docs = _load_all_base_documents()
    resources = _index_by_kind_and_name(docs)

    # Namespace
    ns = resources[("Namespace", EXPECTED_NAMESPACE)]
    assert ns["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] == "baseline"

    # All namespaced objects must explicitly target restaurant-saas
    for (kind, name), doc in resources.items():
        if kind == "Namespace":
            continue
        assert doc["metadata"].get("namespace") == EXPECTED_NAMESPACE, (
            f"{kind}/{name} must declare namespace={EXPECTED_NAMESPACE}"
        )

    # ConfigMap: restaurant-config
    cfg = resources[("ConfigMap", "restaurant-config")]["data"]
    for required_key in (
        "APP_ENV",
        "LOG_LEVEL",
        "DEBUG",
        "SQL_ECHO",
        "UVICORN_RELOAD",
        "CORS_ORIGINS",
        "POSTGRES_DB",
        "POSTGRES_ADMIN_USER",
        "POSTGRES_APP_USER",
        "REDIS_URL",
        "JWT_ALGORITHM",
        "DEFAULT_TAX_RATE",
        "DEFAULT_CURRENCY",
        "WORKER_HEARTBEAT_PATH",
        "WORKER_REQUIRE_HEARTBEAT",
        "RUN_DEMO_SEED",
        "ALLOW_PRODUCTION_SEED",
    ):
        assert required_key in cfg, f"ConfigMap/restaurant-config missing {required_key!r}"
    assert cfg["DEBUG"] == "false"
    assert cfg["SQL_ECHO"] == "false"
    assert cfg["UVICORN_RELOAD"] == "false"
    assert cfg["POSTGRES_APP_USER"] == "restaurant_app"
    # Secrets must never leak into ConfigMap
    for forbidden in ("JWT_SECRET_KEY", "QR_TOKEN_SECRET_KEY", "POSTGRES_PASSWORD", "DATABASE_URL"):
        assert forbidden not in cfg, f"Secret key {forbidden!r} must not be in ConfigMap"

    # ConfigMap: postgres-init-scripts
    init_cm = resources[("ConfigMap", "postgres-init-scripts")]["data"]
    assert "01_init_app_role.sh" in init_cm
    assert "NOSUPERUSER NOBYPASSRLS" in init_cm["01_init_app_role.sh"]

    # Secret template: restaurant-secrets
    secret = resources[("Secret", "restaurant-secrets")]
    assert secret["type"] == "Opaque"
    secret_data = secret["stringData"]
    for secret_key in (
        "POSTGRES_PASSWORD",
        "POSTGRES_APP_PASSWORD",
        "DATABASE_URL",
        "DATABASE_ADMIN_URL",
        "JWT_SECRET_KEY",
        "QR_TOKEN_SECRET_KEY",
        "SEED_DEFAULT_PASSWORD",
    ):
        assert secret_key in secret_data, f"Secret/restaurant-secrets missing {secret_key!r}"
    assert "restaurant_app:" in secret_data["DATABASE_URL"]


def test_postgres_and_redis_statefulsets_pvcs_and_services() -> None:
    docs = _load_all_base_documents()
    resources = _index_by_kind_and_name(docs)

    for db_name, expected_port, expected_uid, expected_pvc, expected_storage in (
        ("postgres", 5432, 70, "postgres-data", "5Gi"),
        ("redis", 6379, 999, "redis-data", "1Gi"),
    ):
        svc = resources[("Service", db_name)]
        assert svc["spec"]["type"] == "ClusterIP"
        assert svc["spec"]["ports"][0]["port"] == expected_port
        assert svc["spec"]["selector"] == {"app.kubernetes.io/name": db_name}

        headless = resources[("Service", f"{db_name}-headless")]
        assert headless["spec"]["clusterIP"] == "None"

        sts = resources[("StatefulSet", db_name)]
        assert sts["spec"]["serviceName"] == f"{db_name}-headless"
        pod_spec = sts["spec"]["template"]["spec"]
        assert pod_spec["automountServiceAccountToken"] is False
        assert pod_spec["securityContext"]["runAsNonRoot"] is True
        assert pod_spec["securityContext"]["runAsUser"] == expected_uid

        container = pod_spec["containers"][0]
        assert container["securityContext"]["allowPrivilegeEscalation"] is False
        assert "ALL" in container["securityContext"]["capabilities"]["drop"]
        assert "readinessProbe" in container
        assert "livenessProbe" in container
        assert "requests" in container["resources"]
        assert "limits" in container["resources"]

        pvcs = sts["spec"]["volumeClaimTemplates"]
        assert len(pvcs) == 1
        assert pvcs[0]["metadata"]["name"] == expected_pvc
        assert pvcs[0]["spec"]["accessModes"] == ["ReadWriteOnce"]
        assert pvcs[0]["spec"]["resources"]["requests"]["storage"] == expected_storage


def test_all_seven_workload_deployments_services_security_probes_and_rls() -> None:
    docs = _load_all_base_documents()
    resources = _index_by_kind_and_name(docs)

    # 1. Verify all 6 HTTP workloads (5 backend HTTP services + frontend)
    for name, (svc_port, ctr_port, healthz, readyz, uid) in EXPECTED_HTTP_SERVICES.items():
        svc = resources[("Service", name)]
        assert svc["spec"]["type"] == "ClusterIP"
        assert svc["spec"]["selector"] == {"app.kubernetes.io/name": name}
        assert svc["spec"]["ports"][0]["port"] == svc_port

        dep = resources[("Deployment", name)]
        assert dep["spec"]["selector"]["matchLabels"] == {"app.kubernetes.io/name": name}
        pod_spec = dep["spec"]["template"]["spec"]
        assert pod_spec["automountServiceAccountToken"] is False
        assert pod_spec["securityContext"]["runAsNonRoot"] is True
        assert pod_spec["securityContext"]["runAsUser"] == uid
        assert pod_spec["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"

        container = pod_spec["containers"][0]
        assert container["ports"][0]["containerPort"] == ctr_port
        sec = container["securityContext"]
        assert sec["allowPrivilegeEscalation"] is False
        assert sec["readOnlyRootFilesystem"] is True
        assert sec["runAsNonRoot"] is True
        assert "ALL" in sec["capabilities"]["drop"]
        assert container["livenessProbe"]["httpGet"]["path"] == healthz
        assert container["readinessProbe"]["httpGet"]["path"] == readyz
        assert "requests" in container["resources"] and "limits" in container["resources"]
        assert any(m["mountPath"] == "/tmp" for m in container.get("volumeMounts", []))

        # Least-privilege RLS guard: runtime pods never receive DATABASE_ADMIN_URL
        env_names = {e["name"] for e in container.get("env", [])}
        assert "DATABASE_ADMIN_URL" not in env_names, f"{name} must not mount DATABASE_ADMIN_URL"
        if name == "realtime-gateway":
            assert "DATABASE_URL" not in env_names

    # 2. Verify stock-worker background Deployment (no Service, exec heartbeat probes)
    assert ("Service", "stock-worker") not in resources
    worker = resources[("Deployment", "stock-worker")]
    w_spec = worker["spec"]["template"]["spec"]
    assert w_spec["automountServiceAccountToken"] is False
    assert w_spec["securityContext"]["runAsNonRoot"] is True
    assert w_spec["securityContext"]["runAsUser"] == 10001
    w_ctr = w_spec["containers"][0]
    assert w_ctr["securityContext"]["readOnlyRootFilesystem"] is True
    assert w_ctr["securityContext"]["allowPrivilegeEscalation"] is False
    assert "DATABASE_ADMIN_URL" not in {e["name"] for e in w_ctr.get("env", [])}
    assert w_ctr["livenessProbe"]["exec"]["command"] == [
        "python",
        "/usr/local/bin/worker_healthcheck.py",
        "--mode",
        "liveness",
    ]
    assert w_ctr["readinessProbe"]["exec"]["command"] == [
        "python",
        "/usr/local/bin/worker_healthcheck.py",
        "--mode",
        "readiness",
        "--require-heartbeat",
    ]


def test_all_configmap_and_secret_references_resolve_and_ci_validates_k8s_base() -> None:
    docs = _load_all_base_documents()
    resources = _index_by_kind_and_name(docs)

    configmaps = {
        name: set(doc.get("data", {}).keys())
        for (kind, name), doc in resources.items()
        if kind == "ConfigMap"
    }
    secrets = {
        name: set(doc.get("stringData", {}).keys()) | set(doc.get("data", {}).keys())
        for (kind, name), doc in resources.items()
        if kind == "Secret"
    }

    for (kind, name), doc in resources.items():
        if kind not in {"Deployment", "StatefulSet", "Job"}:
            continue
        pod_spec = doc["spec"]["template"]["spec"]
        for container in pod_spec["containers"]:
            for env_from in container.get("envFrom", []):
                if "configMapRef" in env_from:
                    cm_name = env_from["configMapRef"]["name"]
                    assert cm_name in configmaps, f"{kind}/{name} references missing CM {cm_name}"
                if "secretRef" in env_from:
                    sec_name = env_from["secretRef"]["name"]
                    assert sec_name in secrets, f"{kind}/{name} missing Secret {sec_name}"
            for env in container.get("env", []):
                val_from = env.get("valueFrom", {})
                if "configMapKeyRef" in val_from:
                    ref = val_from["configMapKeyRef"]
                    assert ref["name"] in configmaps, f"{kind}/{name} missing CM {ref['name']}"
                    assert ref["key"] in configmaps[ref["name"]], (
                        f"{kind}/{name} missing key {ref['key']} in CM {ref['name']}"
                    )
                if "secretKeyRef" in val_from:
                    ref = val_from["secretKeyRef"]
                    assert ref["name"] in secrets, f"{kind}/{name} missing Secret {ref['name']}"
                    assert ref["key"] in secrets[ref["name"]], (
                        f"{kind}/{name} missing key {ref['key']} in Secret {ref['name']}"
                    )

    ci_text = CI_FILE.read_text(encoding="utf-8")
    assert "kubectl kustomize k8s/base/" in ci_text
    assert "kubectl apply --dry-run=client" in ci_text
