"""Day 24 unit tests: Kubernetes local overlay (`k8s/overlays/local/`) contracts.

Validates `@aydin-eng`'s Day 24 deliverables (`NFR-2`, `NFR-5`, `NFR-6`, `NFR-13`):
1. `k8s/overlays/local/kustomization.yaml` uses modern Kustomize v1beta1 (`resources` + `patches`,
   zero deprecated `bases`/`patchesStrategicMerge`/`commonLabels`) referencing `../../base`.
2. NGINX Ingress (`ingress.yaml` + `ingress-nginx-tls13-patch.yaml`) enforces strict TLS 1.3,
   HSTS, HTTPS + WSS (`/ws` with 3600s timeouts and `proxy-buffering: off`), and routes every
   contract path (`/api/v1/auth`, `menu`, `tables`, `audit-logs`, `orders`, `qr`, `bills`,
   `reports`, `/ws`, `/`) to an existing base ClusterIP Service and exact port.
3. `HorizontalPodAutoscaler` (`autoscaling/v2`) configures `minReplicas: 2`, `maxReplicas: 10`,
   and CPU `averageUtilization: 70` for `order-service` and `realtime-gateway` (`NFR-2`).
4. Zero-downtime `RollingUpdate` (`maxUnavailable: 0`, `maxSurge: 1`, `minReadySeconds: 5`)
   patches all 7 application Deployments (`NFR-13`), with `replicas: 2` on all 6 stateless
   user-facing services so `PodDisruptionBudget` (`minAvailable: 1`) never blocks rollouts.
5. CI validates both `k8s/base/` and `k8s/overlays/local/` via `kubectl kustomize` + `kubeconform`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

ROOT_DIR = Path(__file__).resolve().parents[2]
K8S_BASE_DIR = ROOT_DIR / "k8s" / "base"
K8S_LOCAL_DIR = ROOT_DIR / "k8s" / "overlays" / "local"
CI_FILE = ROOT_DIR / ".github" / "workflows" / "ci.yml"

EXPECTED_NAMESPACE = "restaurant-saas"
ALL_SEVEN_DEPLOYMENTS = (
    "auth-service",
    "menu-stock-service",
    "order-service",
    "billing-reports-service",
    "realtime-gateway",
    "frontend",
    "stock-worker",
)
MULTI_REPLICA_SERVICES = (
    "auth-service",
    "menu-stock-service",
    "order-service",
    "billing-reports-service",
    "realtime-gateway",
    "frontend",
)


def _load_yaml_docs(path: Path) -> list[dict[str, Any]]:
    return [doc for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")) if doc is not None]


def _load_base_services() -> dict[str, int]:
    base_k = yaml.safe_load((K8S_BASE_DIR / "kustomization.yaml").read_text(encoding="utf-8"))
    services: dict[str, int] = {}
    for rel in base_k["resources"]:
        for doc in _load_yaml_docs(K8S_BASE_DIR / rel):
            if doc.get("kind") == "Service" and doc.get("spec", {}).get("type") == "ClusterIP":
                services[doc["metadata"]["name"]] = int(doc["spec"]["ports"][0]["port"])
    return services


def test_local_overlay_kustomization_uses_modern_non_deprecated_syntax() -> None:
    k = yaml.safe_load((K8S_LOCAL_DIR / "kustomization.yaml").read_text(encoding="utf-8"))
    assert k["apiVersion"] == "kustomize.config.k8s.io/v1beta1"
    assert k["kind"] == "Kustomization"
    assert k["namespace"] == EXPECTED_NAMESPACE

    # No deprecated Kustomize fields that emit warnings
    for deprecated in ("bases", "patchesStrategicMerge", "commonLabels"):
        assert deprecated not in k, f"Deprecated field {deprecated!r} in kustomization.yaml"

    assert "../../base" in k["resources"]
    for resource in ("ingress.yaml", "hpa.yaml", "pdb.yaml"):
        assert resource in k["resources"]
        assert (K8S_LOCAL_DIR / resource).is_file()

    patch_paths = [p["path"] for p in k["patches"]]
    assert "patches/rolling-update-and-replicas.yaml" in patch_paths
    assert (K8S_LOCAL_DIR / "patches" / "rolling-update-and-replicas.yaml").is_file()


def test_local_ingress_enforces_tls13_wss_and_matches_all_base_services() -> None:
    base_services = _load_base_services()
    ingresses = _load_yaml_docs(K8S_LOCAL_DIR / "ingress.yaml")
    by_name = {doc["metadata"]["name"]: doc for doc in ingresses}
    assert set(by_name) == {"restaurant-api-spa-ingress", "restaurant-ws-ingress"}

    routed_paths: dict[str, tuple[str, int]] = {}
    for name, ing in by_name.items():
        assert ing["apiVersion"] == "networking.k8s.io/v1"
        assert ing["kind"] == "Ingress"
        assert ing["metadata"]["namespace"] == EXPECTED_NAMESPACE
        assert ing["spec"]["ingressClassName"] == "nginx"

        ann = ing["metadata"]["annotations"]
        assert ann["nginx.ingress.kubernetes.io/ssl-redirect"] == "true"
        assert ann["nginx.ingress.kubernetes.io/force-ssl-redirect"] == "true"
        assert ann["nginx.ingress.kubernetes.io/ssl-protocols"] == "TLSv1.3"
        assert ann["nginx.ingress.kubernetes.io/hsts"] == "true"
        assert ann["nginx.ingress.kubernetes.io/proxy-buffering"] == "off"

        tls = ing["spec"]["tls"]
        assert tls == [{"hosts": ["localhost"], "secretName": "restaurant-tls-cert"}]

        for path_entry in ing["spec"]["rules"][0]["http"]["paths"]:
            svc_name = path_entry["backend"]["service"]["name"]
            svc_port = int(path_entry["backend"]["service"]["port"]["number"])
            assert svc_name in base_services, f"Ingress {name} unknown Service {svc_name}"
            assert base_services[svc_name] == svc_port, (
                f"Ingress {name} port mismatch for {svc_name}: "
                f"{svc_port} != {base_services[svc_name]}"
            )
            routed_paths[path_entry["path"]] = (svc_name, svc_port)

    assert routed_paths == {
        "/api/v1/auth": ("auth-service", 8001),
        "/api/v1/menu": ("menu-stock-service", 8002),
        "/api/v1/tables": ("menu-stock-service", 8002),
        "/api/v1/audit-logs": ("menu-stock-service", 8002),
        "/api/v1/orders": ("order-service", 8003),
        "/api/v1/qr": ("order-service", 8003),
        "/api/v1/bills": ("billing-reports-service", 8004),
        "/api/v1/reports": ("billing-reports-service", 8004),
        "/ws": ("realtime-gateway", 8005),
        "/": ("frontend", 80),
    }

    # WSS Ingress must preserve long-lived WebSocket timeouts and HTTP/1.1 upgrade
    ws_ann = by_name["restaurant-ws-ingress"]["metadata"]["annotations"]
    assert ws_ann["nginx.ingress.kubernetes.io/proxy-http-version"] == "1.1"
    assert ws_ann["nginx.ingress.kubernetes.io/proxy-read-timeout"] == "3600"
    assert ws_ann["nginx.ingress.kubernetes.io/proxy-send-timeout"] == "3600"
    assert ws_ann["nginx.ingress.kubernetes.io/websocket-services"] == "realtime-gateway"

    # Global controller ConfigMap patch must enforce strict TLSv1.3
    cm_patch = yaml.safe_load(
        (K8S_LOCAL_DIR / "ingress-nginx-tls13-patch.yaml").read_text(encoding="utf-8")
    )
    assert cm_patch["data"]["ssl-protocols"] == "TLSv1.3"
    assert cm_patch["data"]["hsts"] == "true"


def test_hpa_specs_target_order_service_and_realtime_gateway_cpu_70() -> None:
    hpas = _load_yaml_docs(K8S_LOCAL_DIR / "hpa.yaml")
    by_target = {doc["spec"]["scaleTargetRef"]["name"]: doc for doc in hpas}
    assert set(by_target) == {"order-service", "realtime-gateway"}

    for target_name, hpa in by_target.items():
        assert hpa["apiVersion"] == "autoscaling/v2"
        assert hpa["kind"] == "HorizontalPodAutoscaler"
        assert hpa["metadata"]["namespace"] == EXPECTED_NAMESPACE
        spec = hpa["spec"]
        assert spec["scaleTargetRef"] == {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "name": target_name,
        }
        assert spec["minReplicas"] == 2
        assert spec["maxReplicas"] == 10
        cpu_metric = spec["metrics"][0]
        assert cpu_metric["type"] == "Resource"
        assert cpu_metric["resource"]["name"] == "cpu"
        assert cpu_metric["resource"]["target"] == {
            "type": "Utilization",
            "averageUtilization": 70,
        }


def test_rolling_update_zero_downtime_and_pdbs_align_without_deadlock() -> None:
    patches = _load_yaml_docs(K8S_LOCAL_DIR / "patches" / "rolling-update-and-replicas.yaml")
    patch_by_name = {doc["metadata"]["name"]: doc for doc in patches}
    assert set(patch_by_name) == set(ALL_SEVEN_DEPLOYMENTS)

    for name, patch in patch_by_name.items():
        assert patch["apiVersion"] == "apps/v1"
        assert patch["kind"] == "Deployment"
        assert patch["metadata"]["namespace"] == EXPECTED_NAMESPACE
        spec = patch["spec"]
        assert spec["minReadySeconds"] >= 5
        assert spec["strategy"] == {
            "type": "RollingUpdate",
            "rollingUpdate": {"maxUnavailable": 0, "maxSurge": 1},
        }
        if name in MULTI_REPLICA_SERVICES:
            assert spec["replicas"] >= 2, f"{name} needs >= 2 replicas for minAvailable=1 PDB"

    pdbs = _load_yaml_docs(K8S_LOCAL_DIR / "pdb.yaml")
    pdb_by_label = {
        doc["spec"]["selector"]["matchLabels"]["app.kubernetes.io/name"]: doc for doc in pdbs
    }
    assert set(pdb_by_label) == set(MULTI_REPLICA_SERVICES)

    for svc_name, pdb in pdb_by_label.items():
        assert pdb["apiVersion"] == "policy/v1"
        assert pdb["kind"] == "PodDisruptionBudget"
        assert pdb["metadata"]["namespace"] == EXPECTED_NAMESPACE
        assert pdb["spec"]["minAvailable"] == 1
        assert patch_by_name[svc_name]["spec"]["replicas"] > pdb["spec"]["minAvailable"]


def test_ci_validates_both_base_and_local_overlay_with_kustomize_and_kubeconform() -> None:
    ci_text = CI_FILE.read_text(encoding="utf-8")
    assert "k8s/overlays/local" in ci_text
    assert "kubectl kustomize" in ci_text
    assert "kubeconform -strict" in ci_text
    assert "kind: HorizontalPodAutoscaler" in ci_text
    assert "kind: PodDisruptionBudget" in ci_text
    assert "maxUnavailable: 0" in ci_text
