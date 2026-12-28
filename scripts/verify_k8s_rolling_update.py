"""Day 25 verifier: live Kubernetes zero-downtime RollingUpdate probe (`NFR-13`, `NFR-5`).

Executes a real `kubectl set image` rolling update against `deployment/menu-stock-service`
in a live Kind/Minikube cluster while continuously polling `GET /api/v1/menu` through the
TLS 1.3 NGINX Ingress Controller (`https://localhost`) to prove **0 failed HTTP requests**
and zero downtime (`maxUnavailable: 0`, `maxSurge: 1`, `preStop` drain).

Usage:
    python scripts/verify_k8s_rolling_update.py --static-only
    python scripts/verify_k8s_rolling_update.py \
        --base-url https://localhost \
        --target-image restaurant-menu-stock-service:rolling-v2 \
        --report-out docs/k8s-rolling-update-evidence.md
"""

from __future__ import annotations

import argparse
import asyncio
import math
import os
import socket
import ssl
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ROOT_DIR = Path(__file__).resolve().parents[1]


@dataclass(frozen=True, slots=True)
class PollSample:
    """Single HTTP poll observation recorded during a rolling update."""

    status_code: int
    latency_ms: float
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.status_code == 200 and self.error is None


@dataclass(frozen=True, slots=True)
class RollingUpdateMetrics:
    """Aggregated zero-downtime verification metrics for a live rolling update."""

    total_requests: int
    succeeded_requests: int
    failed_requests: int
    status_counts: dict[str, int]
    p50_ms: float
    p95_ms: float
    max_ms: float
    rollout_duration_seconds: float
    target_image: str
    tls_version: str

    @property
    def zero_downtime_passed(self) -> bool:
        return self.failed_requests == 0 and self.succeeded_requests > 0


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    idx = min(len(sorted_values) - 1, max(0, math.ceil((pct / 100.0) * len(sorted_values)) - 1))
    return round(sorted_values[idx], 2)


def summarize_poll_samples(
    samples: list[PollSample],
    *,
    rollout_duration_seconds: float,
    target_image: str,
    tls_version: str,
) -> RollingUpdateMetrics:
    """Compute exact request counts, HTTP status distribution, and latency percentiles."""
    status_counts: dict[str, int] = {}
    latencies: list[float] = []
    succeeded = 0
    failed = 0

    for sample in samples:
        key = str(sample.status_code) if sample.error is None else f"ERR:{sample.error}"
        status_counts[key] = status_counts.get(key, 0) + 1
        latencies.append(sample.latency_ms)
        if sample.ok:
            succeeded += 1
        else:
            failed += 1

    latencies.sort()
    return RollingUpdateMetrics(
        total_requests=len(samples),
        succeeded_requests=succeeded,
        failed_requests=failed,
        status_counts=status_counts,
        p50_ms=_percentile(latencies, 50.0),
        p95_ms=_percentile(latencies, 95.0),
        max_ms=round(latencies[-1], 2) if latencies else 0.0,
        rollout_duration_seconds=round(rollout_duration_seconds, 2),
        target_image=target_image,
        tls_version=tls_version,
    )


def build_rolling_update_command(
    *,
    namespace: str,
    deployment: str,
    container: str,
    image: str,
) -> list[str]:
    """Return the exact `kubectl set image` command list."""
    return [
        "kubectl",
        "set",
        "image",
        f"deployment/{deployment}",
        f"{container}={image}",
        "-n",
        namespace,
    ]


def probe_tls13_negotiation(host: str, port: int, *, timeout_seconds: float = 5.0) -> str:
    """Verify the Ingress endpoint negotiates strict TLSv1.3."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    with socket.create_connection((host, port), timeout=timeout_seconds) as sock:
        with ctx.wrap_socket(sock, server_hostname=host) as tls_sock:
            version = tls_sock.version() or ""
            if version != "TLSv1.3":
                raise RuntimeError(f"Expected TLSv1.3 on {host}:{port}, got {version!r}")
            return version


def render_verification_markdown(
    metrics: RollingUpdateMetrics,
    *,
    cluster_name: str,
    namespace: str,
    deployment: str,
    pods_output: str,
    hpa_output: str,
    pdb_output: str,
) -> str:
    """Format live Kind rolling-update verification evidence as Markdown."""
    ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    verdict = "PASS (Zero Downtime)" if metrics.zero_downtime_passed else "FAIL"
    return (
        f"# Kubernetes Zero-Downtime Rolling Update Evidence (Day 25 — NFR-13)\n\n"
        f"- **Timestamp (UTC):** `{ts}`\n"
        f"- **Cluster:** `kind-{cluster_name}` (Namespace: `{namespace}`)\n"
        f"- **Target Deployment:** `deployment/{deployment}` -> `{metrics.target_image}`\n"
        f"- **Ingress TLS Protocol:** `{metrics.tls_version}`\n"
        f"- **Rollout Duration:** `{metrics.rollout_duration_seconds}s`\n"
        f"- **HTTP `/api/v1/menu` Requests Polled:** `{metrics.total_requests}` "
        f"(`{metrics.succeeded_requests}` HTTP 200, **`{metrics.failed_requests}` failed**)\n"
        f"- **Latency:** `p50={metrics.p50_ms}ms`, `p95={metrics.p95_ms}ms`, "
        f"`max={metrics.max_ms}ms`\n"
        f"- **Result:** **{verdict}**\n\n"
        f"## Pods (`kubectl get pods -n {namespace}`)\n```text\n{pods_output.strip()}\n```\n\n"
        f"## HPA (`kubectl get hpa -n {namespace}`)\n```text\n{hpa_output.strip()}\n```\n\n"
        f"## PDB (`kubectl get pdb -n {namespace}`)\n```text\n{pdb_output.strip()}\n```\n"
    )


def audit_k8s_day25_static_contracts(root_dir: Path = ROOT_DIR) -> dict[str, Any]:
    """Static verification of Kind cluster config, bootstrap script, and preStop hooks."""
    kind_cfg_path = root_dir / "k8s" / "kind" / "cluster-config.yaml"
    bootstrap_path = root_dir / "scripts" / "k8s_bootstrap_kind.sh"
    patch_path = (
        root_dir / "k8s" / "overlays" / "local" / "patches" / "rolling-update-and-replicas.yaml"
    )
    ci_path = root_dir / ".github" / "workflows" / "ci.yml"

    kind_text = kind_cfg_path.read_text(encoding="utf-8")
    for snippet in (
        "kind: Cluster",
        "apiVersion: kind.x-k8s.io/v1alpha4",
        "name: restaurant-saas",
        'node-labels: "ingress-ready=true"',
        "containerPort: 80",
        "hostPort: 80",
        "containerPort: 443",
        "hostPort: 443",
    ):
        assert snippet in kind_text, f"Kind cluster config missing {snippet!r}"

    raw_bootstrap = bootstrap_path.read_bytes()
    assert b"\r\n" not in raw_bootstrap, "scripts/k8s_bootstrap_kind.sh must use Unix LF endings"
    bootstrap_text = raw_bootstrap.decode("utf-8")
    for snippet in (
        "kind create cluster --config k8s/kind/cluster-config.yaml",
        "ingress-nginx-tls13-patch.yaml",
        "metrics-server",
        "--kubelet-insecure-tls",
        "kind load docker-image",
        "kubectl apply -k k8s/overlays/local/",
        "k8s/base/db-migrate-job.yaml",
        "kubectl rollout status",
    ):
        assert snippet in bootstrap_text, f"Bootstrap script missing {snippet!r}"

    patch_text = patch_path.read_text(encoding="utf-8")
    assert patch_text.count("preStop:") >= 4, (
        "Expected preStop drain hooks on auth, menu-stock, billing-reports, and frontend patches"
    )
    assert "sleep 5" in patch_text
    assert "maxUnavailable: 0" in patch_text
    assert "maxSurge: 1" in patch_text

    ci_text = ci_path.read_text(encoding="utf-8")
    assert "k8s_bootstrap_kind.sh" in ci_text
    assert "verify_k8s_rolling_update.py" in ci_text

    return {
        "cluster_name": "restaurant-saas",
        "mapped_ports": [(80, 80), (443, 443)],
        "prestop_patched_services": [
            "auth-service",
            "menu-stock-service",
            "billing-reports-service",
            "frontend",
        ],
    }


async def _run_kubectl(args: list[str], *, timeout_seconds: float = 180.0) -> str:
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout_bytes, stderr_bytes = await asyncio.wait_for(
        proc.communicate(),
        timeout=timeout_seconds,
    )
    stdout = stdout_bytes.decode("utf-8", errors="replace")
    stderr = stderr_bytes.decode("utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(f"Command {args!r} exited {proc.returncode}: {stderr or stdout}")
    return stdout


async def run_live_rolling_update_verification(
    *,
    base_url: str,
    namespace: str,
    deployment: str,
    container: str,
    target_image: str,
    cluster_name: str,
    concurrency: int = 4,
    poll_interval_seconds: float = 0.15,
    report_out: Path | None = None,
) -> int:
    """Execute live `kubectl set image` while polling `/api/v1/menu` over TLS 1.3 Ingress."""
    import httpx

    parsed = urlparse(base_url)
    host = parsed.hostname or "localhost"
    port = parsed.port or 443
    password = os.getenv("SEED_DEFAULT_PASSWORD", "DemoPass123!")

    tls_version = probe_tls13_negotiation(host, port)
    print(f"[k8s-rolling] Verified Ingress TLS handshake: {tls_version} on {host}:{port}")

    samples: list[PollSample] = []
    stop_event = asyncio.Event()

    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        # Verify Frontend SPA root responds 200 over Ingress
        spa_res = await client.get(f"{base_url}/")
        if spa_res.status_code != 200 or "<!doctype html" not in spa_res.text.lower():
            print(f"[FAIL] Ingress SPA root failed: {spa_res.status_code}", file=sys.stderr)
            return 1

        # Authenticate as Waiter via Ingress -> auth-service
        login_res = await client.post(
            f"{base_url}/api/v1/auth/login",
            json={
                "tenant_slug": "bistro-istanbul",
                "email": "waiter@bistro.local",
                "password": password,
            },
        )
        if login_res.status_code != 200:
            print(
                f"[FAIL] Waiter login failed via Ingress: {login_res.status_code} {login_res.text}",
                file=sys.stderr,
            )
            return 1
        token = login_res.json()["access_token"]
        auth_headers = {"Authorization": f"Bearer {token}"}

        async def _poll_worker() -> None:
            while not stop_event.is_set():
                t0 = time.perf_counter()
                try:
                    res = await client.get(f"{base_url}/api/v1/menu", headers=auth_headers)
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    samples.append(PollSample(status_code=res.status_code, latency_ms=elapsed_ms))
                except httpx.HTTPError as exc:
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    samples.append(
                        PollSample(
                            status_code=0,
                            latency_ms=elapsed_ms,
                            error=type(exc).__name__,
                        )
                    )
                await asyncio.sleep(poll_interval_seconds)

        workers = [asyncio.create_task(_poll_worker()) for _ in range(concurrency)]
        try:
            # 2s baseline traffic before triggering rollout
            await asyncio.sleep(2.0)

            rollout_started = time.perf_counter()
            set_img_cmd = build_rolling_update_command(
                namespace=namespace,
                deployment=deployment,
                container=container,
                image=target_image,
            )
            print(f"[k8s-rolling] Triggering live rolling update: {' '.join(set_img_cmd)}")
            await _run_kubectl(set_img_cmd, timeout_seconds=30.0)
            await _run_kubectl(
                [
                    "kubectl",
                    "rollout",
                    "status",
                    f"deployment/{deployment}",
                    "-n",
                    namespace,
                    "--timeout=180s",
                ],
                timeout_seconds=190.0,
            )
            rollout_duration = time.perf_counter() - rollout_started

            # 3s post-rollout soak to ensure newly rolled pods serve cleanly
            await asyncio.sleep(3.0)
        finally:
            stop_event.set()
            await asyncio.gather(*workers)

    metrics = summarize_poll_samples(
        samples,
        rollout_duration_seconds=rollout_duration,
        target_image=target_image,
        tls_version=tls_version,
    )

    pods_out = await _run_kubectl(["kubectl", "get", "pods", "-n", namespace, "-o", "wide"])
    hpa_out = await _run_kubectl(["kubectl", "get", "hpa", "-n", namespace])
    pdb_out = await _run_kubectl(["kubectl", "get", "pdb", "-n", namespace])

    print(
        f"[k8s-rolling] Completed in {metrics.rollout_duration_seconds}s: "
        f"total={metrics.total_requests}, ok={metrics.succeeded_requests}, "
        f"failed={metrics.failed_requests}, p50={metrics.p50_ms}ms, p95={metrics.p95_ms}ms, "
        f"statuses={metrics.status_counts}"
    )

    if report_out is not None:
        report_content = render_verification_markdown(
            metrics,
            cluster_name=cluster_name,
            namespace=namespace,
            deployment=deployment,
            pods_output=pods_out,
            hpa_output=hpa_out,
            pdb_output=pdb_out,
        )

        def _save_report() -> None:
            report_out.parent.mkdir(parents=True, exist_ok=True)
            report_out.write_text(report_content, encoding="utf-8")

        await asyncio.to_thread(_save_report)
        print(f"[k8s-rolling] Evidence report saved to {report_out}")

    if not metrics.zero_downtime_passed or metrics.succeeded_requests < 20:
        print(
            f"[FAIL] Zero-downtime rolling update check failed: {metrics}",
            file=sys.stderr,
        )
        return 1

    print("[PASS] Zero-downtime Kubernetes rolling update verified (0 failed HTTP requests).")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Verify zero-downtime Kubernetes rolling update via NGINX Ingress (Day 25)."
    )
    parser.add_argument("--static-only", action="store_true", help="Run static K8s contract audit.")
    parser.add_argument("--base-url", default="https://localhost")
    parser.add_argument("--namespace", default="restaurant-saas")
    parser.add_argument("--deployment", default="menu-stock-service")
    parser.add_argument("--container", default="menu-stock-service")
    parser.add_argument("--target-image", default="restaurant-menu-stock-service:rolling-v2")
    parser.add_argument("--cluster-name", default="restaurant-saas")
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--report-out", type=Path, default=None)
    args = parser.parse_args()

    if args.static_only:
        summary = audit_k8s_day25_static_contracts(ROOT_DIR)
        print(f"[PASS] Day 25 Kind & rolling-update static contracts verified: {summary}")
        return 0

    return asyncio.run(
        run_live_rolling_update_verification(
            base_url=args.base_url,
            namespace=args.namespace,
            deployment=args.deployment,
            container=args.container,
            target_image=args.target_image,
            cluster_name=args.cluster_name,
            concurrency=args.concurrency,
            report_out=args.report_out,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
