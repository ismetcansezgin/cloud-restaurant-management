#!/usr/bin/env bash
set -euo pipefail

# =============================================================================
# Day 25 Local Kind Cluster Bootstrap & Full-Stack Deployment (NFR-3/5/6/13)
#
# Creates a local Kind cluster (`restaurant-saas`), installs NGINX Ingress
# (enforcing strict TLS 1.3) and metrics-server, builds and loads all service
# images (+ rolling-v2 tag for zero-downtime update tests), creates the local
# TLS Secret, deploys `k8s/overlays/local/`, runs `db-migrate-seed` Job, and
# waits until every pod and deployment is Ready.
#
# Usage:
#   bash scripts/k8s_bootstrap_kind.sh
#   SKIP_IMAGE_BUILD=true bash scripts/k8s_bootstrap_kind.sh
# =============================================================================

CLUSTER_NAME="${KIND_CLUSTER_NAME:-restaurant-saas}"
NAMESPACE="restaurant-saas"
INGRESS_NGINX_VERSION="${INGRESS_NGINX_VERSION:-controller-v1.11.3}"
METRICS_SERVER_VERSION="${METRICS_SERVER_VERSION:-v0.7.2}"
ROLLING_IMAGE_TAG="${ROLLING_IMAGE_TAG:-rolling-v2}"

echo "[k8s-bootstrap] Step 1/7: Ensuring Kind cluster '${CLUSTER_NAME}'..."
if ! kind get clusters | grep -qx "${CLUSTER_NAME}"; then
    kind create cluster --config k8s/kind/cluster-config.yaml
else
    echo "[k8s-bootstrap] Cluster '${CLUSTER_NAME}' already exists; reusing."
fi
kubectl cluster-info --context "kind-${CLUSTER_NAME}"

echo "[k8s-bootstrap] Step 2/7: Installing NGINX Ingress Controller (${INGRESS_NGINX_VERSION}) + TLS 1.3 patch..."
kubectl apply -f "https://raw.githubusercontent.com/kubernetes/ingress-nginx/${INGRESS_NGINX_VERSION}/deploy/static/provider/kind/deploy.yaml"
kubectl wait --namespace ingress-nginx \
    --for=condition=ready pod \
    --selector=app.kubernetes.io/component=controller \
    --timeout=180s

kubectl patch configmap ingress-nginx-controller -n ingress-nginx \
    --patch-file k8s/overlays/local/ingress-nginx-tls13-patch.yaml
kubectl rollout restart deployment/ingress-nginx-controller -n ingress-nginx
kubectl rollout status deployment/ingress-nginx-controller -n ingress-nginx --timeout=180s
kubectl wait --namespace ingress-nginx \
    --for=condition=ready pod \
    --selector=app.kubernetes.io/component=controller \
    --timeout=180s

echo "[k8s-bootstrap] Step 3/7: Installing metrics-server (${METRICS_SERVER_VERSION}) for HPA..."
kubectl apply -f "https://github.com/kubernetes-sigs/metrics-server/releases/download/${METRICS_SERVER_VERSION}/components.yaml"
kubectl patch deployment metrics-server -n kube-system --type=json \
    -p='[{"op":"add","path":"/spec/template/spec/containers/0/args/-","value":"--kubelet-insecure-tls"}]'
kubectl rollout status deployment/metrics-server -n kube-system --timeout=180s

if [ "${SKIP_IMAGE_BUILD:-false}" != "true" ]; then
    echo "[k8s-bootstrap] Step 4/7: Building all production multi-stage Docker images..."
    docker build -f Dockerfile.base -t restaurant-saas-base:dev .
    docker build -f services/auth-service/Dockerfile -t restaurant-auth-service:dev .
    docker build -f services/menu-stock-service/Dockerfile -t restaurant-menu-stock-service:dev .
    docker tag restaurant-menu-stock-service:dev "restaurant-menu-stock-service:${ROLLING_IMAGE_TAG}"
    docker build -f services/order-service/Dockerfile -t restaurant-order-service:dev .
    docker build -f services/billing-reports-service/Dockerfile -t restaurant-billing-reports-service:dev .
    docker build -f services/realtime-gateway/Dockerfile -t restaurant-realtime-gateway:dev .
    docker build -f infra/docker/Dockerfile.worker -t restaurant-stock-worker:dev .
    docker build -f infra/docker/Dockerfile.migrator -t restaurant-db-migrator:dev .
    docker build -f infra/nginx/Dockerfile --target frontend-production -t restaurant-frontend:prod .
else
    echo "[k8s-bootstrap] Step 4/7: SKIP_IMAGE_BUILD=true; skipping docker build."
fi

echo "[k8s-bootstrap] Step 5/7: Loading built images into Kind cluster '${CLUSTER_NAME}'..."
for image in \
    restaurant-auth-service:dev \
    restaurant-menu-stock-service:dev \
    "restaurant-menu-stock-service:${ROLLING_IMAGE_TAG}" \
    restaurant-order-service:dev \
    restaurant-billing-reports-service:dev \
    restaurant-realtime-gateway:dev \
    restaurant-stock-worker:dev \
    restaurant-db-migrator:dev \
    restaurant-frontend:prod; do
    kind load docker-image "${image}" --name "${CLUSTER_NAME}"
done

echo "[k8s-bootstrap] Step 6/7: Creating namespace + TLS 1.3 Ingress secret + deploying k8s/overlays/local/..."
kubectl apply -f k8s/base/namespace.yaml

CERT_TMP_DIR="$(mktemp -d)"
trap 'rm -rf "${CERT_TMP_DIR}"' EXIT
openssl req -x509 -nodes -newkey rsa:2048 -sha256 -days 30 \
    -keyout "${CERT_TMP_DIR}/tls.key" \
    -out "${CERT_TMP_DIR}/tls.crt" \
    -subj "/CN=localhost/O=RestaurantSaaS-Kind" \
    -addext "subjectAltName=DNS:localhost,IP:127.0.0.1" \
    -addext "basicConstraints=critical,CA:FALSE" \
    -addext "keyUsage=digitalSignature,keyEncipherment" \
    -addext "extendedKeyUsage=serverAuth"
kubectl create secret tls restaurant-tls-cert \
    --cert="${CERT_TMP_DIR}/tls.crt" \
    --key="${CERT_TMP_DIR}/tls.key" \
    -n "${NAMESPACE}" \
    --dry-run=client -o yaml | kubectl apply -f -

# Retry once if ingress-nginx admission webhook endpoints are still converging
for attempt in 1 2 3 4 5; do
    if kubectl apply -k k8s/overlays/local/; then
        break
    fi
    if [ "${attempt}" -eq 5 ]; then
        echo "[k8s-bootstrap] ERROR: kubectl apply -k k8s/overlays/local/ failed after 5 attempts." >&2
        exit 1
    fi
    echo "[k8s-bootstrap] Waiting for ingress-nginx admission webhook (attempt ${attempt}/5)..."
    sleep 4
done

echo "[k8s-bootstrap] Waiting for PostgreSQL and Redis StatefulSets..."
kubectl rollout status statefulset/postgres -n "${NAMESPACE}" --timeout=180s
kubectl rollout status statefulset/redis -n "${NAMESPACE}" --timeout=180s

echo "[k8s-bootstrap] Running Alembic migration & demo seed bootstrap Job..."
kubectl delete job db-migrate-seed -n "${NAMESPACE}" --ignore-not-found=true
kubectl apply -f k8s/base/db-migrate-job.yaml
kubectl wait --for=condition=complete job/db-migrate-seed -n "${NAMESPACE}" --timeout=180s

echo "[k8s-bootstrap] Step 7/7: Waiting for all 7 application Deployments to become Ready..."
for dep in \
    auth-service \
    menu-stock-service \
    order-service \
    billing-reports-service \
    realtime-gateway \
    stock-worker \
    frontend; do
    kubectl rollout status "deployment/${dep}" -n "${NAMESPACE}" --timeout=180s
done

echo "[k8s-bootstrap] Cluster deployment summary:"
kubectl get pods,svc,ingress,hpa,pdb -n "${NAMESPACE}" -o wide
