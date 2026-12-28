"""Day 25 Chaos Failover verifier for Kubernetes (`NFR-6`, `NFR-5`, `NFR-13`).

Kills active `order-service` and `realtime-gateway` pods (`kubectl delete pod`) during
an active `POST /api/v1/orders` stream against a live Kind/Minikube cluster, then proves:
1. Both deployments recover to `>= 2` Ready pods in `<= 60 s`.
2. **Zero lost confirmed orders**: every `201 Created` order appears in `GET /api/v1/orders/kds`.
3. Chef WebSocket reconnects cleanly and receives live post-failover `new_order` in `< 1000 ms`.

Usage:
    python scripts/verify_k8s_chaos_failover.py --static-only
    python scripts/verify_k8s_chaos_failover.py \
        --base-url https://localhost \
        --namespace restaurant-saas \
        --max-recovery-seconds 60 \
        --report-out /tmp/k8s-chaos-failover-evidence.md
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import ssl
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

import yaml

ROOT_DIR = Path(__file__).resolve().parents[1]
DEFAULT_DEMO_PASSWORD = "DemoPass123!"
REQUIRED_VERIFICATION_MARKERS: tuple[str, ...] = (
    "Rolling Update",
    "NFR-13",
    "Chaos Failover",
    "NFR-6",
    "TLS 1.3",
    "NFR-5",
    "Frontend",
)


@dataclass(frozen=True, slots=True)
class OrderSubmissionSample:
    """Single HTTP order submission recorded during chaos failover."""

    idempotency_key: str
    status_code: int
    order_id: str | None
    latency_ms: float
    error: str | None = None


@dataclass(frozen=True, slots=True)
class PodFailoverRecord:
    """Measured recovery metadata after deleting one active pod."""

    deployment: str
    deleted_pod: str
    recovery_seconds: float
    pods_ready_after: int
    replacement_pod: str | None


@dataclass(frozen=True, slots=True)
class ChaosFailoverReport:
    """Aggregated Day 25 Chaos Failover result and NFR-6 compliance verdict."""

    base_url: str
    namespace: str
    order_failover: PodFailoverRecord
    ws_failover: PodFailoverRecord
    confirmed_order_ids: list[str]
    persisted_order_ids: list[str]
    missing_order_ids: list[str]
    total_attempts: int
    transient_errors: int
    ws_reconnect_seconds: float
    post_failover_ws_event_ms: float
    tls_version: str
    max_recovery_seconds: float = 60.0

    @property
    def passed(self) -> bool:
        return (
            self.order_failover.recovery_seconds <= self.max_recovery_seconds
            and self.ws_failover.recovery_seconds <= self.max_recovery_seconds
            and self.order_failover.pods_ready_after >= 2
            and self.ws_failover.pods_ready_after >= 2
            and len(self.confirmed_order_ids) > 0
            and len(self.missing_order_ids) == 0
            and self.ws_reconnect_seconds <= self.max_recovery_seconds
            and self.post_failover_ws_event_ms < 1000.0
        )


def build_delete_pod_command(namespace: str, pod_name: str) -> list[str]:
    """Return the exact non-blocking `kubectl delete pod` command list."""
    return ["kubectl", "delete", "pod", pod_name, "-n", namespace, "--wait=false"]


def select_target_pod(pod_names: list[str], *, preferred_index: int = 0) -> str:
    """Select a target pod name deterministically for chaos deletion."""
    if not pod_names:
        raise ValueError("Cannot select target pod from an empty list of Ready pods.")
    idx = preferred_index % len(pod_names)
    return pod_names[idx]


def evaluate_confirmed_orders(
    samples: list[OrderSubmissionSample],
    persisted_ids: set[str],
) -> tuple[list[str], list[str]]:
    """Return `(confirmed_order_ids, missing_order_ids)` deduplicated in submission order."""
    confirmed: list[str] = []
    seen: set[str] = set()
    for sample in samples:
        if sample.status_code == 201 and sample.order_id and sample.order_id not in seen:
            seen.add(sample.order_id)
            confirmed.append(sample.order_id)
    missing = [order_id for order_id in confirmed if order_id not in persisted_ids]
    return confirmed, missing


def render_chaos_markdown_report(
    report: ChaosFailoverReport,
    *,
    pods_output: str = "",
    hpa_output: str = "",
    pdb_output: str = "",
) -> str:
    """Format chaos failover results as a clean Markdown evidence block."""
    verdict = "PASS (NFR-6 Chaos Failover)" if report.passed else "FAIL"
    now_z = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    lines = [
        f"## Chaos Failover Verification — {verdict}",
        "",
        f"- **Timestamp:** `{now_z}`",
        f"- **Endpoint:** `{report.base_url}` (`{report.tls_version}`)",
        f"- **Namespace:** `{report.namespace}`",
        f"- **Max Recovery Budget:** `{report.max_recovery_seconds:.1f} s`",
        f"- **order-service failover:** deleted `{report.order_failover.deleted_pod}` "
        f"-> replacement `{report.order_failover.replacement_pod or 'n/a'}` "
        f"in `{report.order_failover.recovery_seconds:.2f} s` "
        f"(`{report.order_failover.pods_ready_after}` Ready)",
        f"- **realtime-gateway failover:** deleted `{report.ws_failover.deleted_pod}` "
        f"-> replacement `{report.ws_failover.replacement_pod or 'n/a'}` "
        f"in `{report.ws_failover.recovery_seconds:.2f} s` "
        f"(`{report.ws_failover.pods_ready_after}` Ready)",
        f"- **Order Stream:** `{report.total_attempts}` attempts, "
        f"`{len(report.confirmed_order_ids)}` confirmed (`201 Created`), "
        f"`{report.transient_errors}` transient errors, "
        f"`{len(report.missing_order_ids)}` lost confirmed orders",
        f"- **WebSocket Reconnect:** `{report.ws_reconnect_seconds:.2f} s`",
        f"- **Post-Failover Live WSS `new_order` Latency:** "
        f"`{report.post_failover_ws_event_ms:.1f} ms`",
    ]
    if report.missing_order_ids:
        lines.append(f"- **Missing Order IDs:** `{', '.join(report.missing_order_ids)}`")

    if pods_output.strip():
        lines.extend(["", "### Pods After Failover", "```text", pods_output.strip(), "```"])
    if hpa_output.strip():
        lines.extend(["", "### HPA Status", "```text", hpa_output.strip(), "```"])
    if pdb_output.strip():
        lines.extend(["", "### PDB Status", "```text", pdb_output.strip(), "```"])
    return "\n".join(lines) + "\n"


def _load_yaml_docs(path: Path) -> list[dict[str, Any]]:
    return [doc for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")) if doc]


def audit_static_chaos_contracts(root_dir: Path = ROOT_DIR) -> dict[str, Any]:
    """Validate K8s graceful shutdown, HA replicas, HPA, PDB, and verification doc offline."""
    targets = ("order-service", "realtime-gateway")
    grace_periods: dict[str, int] = {}

    for svc in targets:
        base_docs = _load_yaml_docs(root_dir / "k8s" / "base" / f"{svc}.yaml")
        dep = next((d for d in base_docs if d.get("kind") == "Deployment"), None)
        if dep is None:
            raise AssertionError(f"Missing Deployment in k8s/base/{svc}.yaml")
        pod_spec = dep["spec"]["template"]["spec"]
        grace = int(pod_spec["terminationGracePeriodSeconds"])
        if grace != 45:
            raise AssertionError(f"{svc} terminationGracePeriodSeconds={grace}, expected 45")
        pre_stop = pod_spec["containers"][0]["lifecycle"]["preStop"]["exec"]["command"]
        if pre_stop != ["/bin/sh", "-c", "sleep 5"]:
            raise AssertionError(f"{svc} unexpected preStop command: {pre_stop}")
        grace_periods[svc] = grace

    overlay_dir = root_dir / "k8s" / "overlays" / "local"
    patch_docs = _load_yaml_docs(overlay_dir / "patches" / "rolling-update-and-replicas.yaml")
    replicas_map: dict[str, int] = {}
    for svc in targets:
        patch = next((d for d in patch_docs if d["metadata"]["name"] == svc), None)
        if patch is None:
            raise AssertionError(f"Missing RollingUpdate patch for {svc}")
        replicas = int(patch["spec"]["replicas"])
        max_unavail = int(patch["spec"]["strategy"]["rollingUpdate"]["maxUnavailable"])
        if replicas < 2 or max_unavail != 0:
            raise AssertionError(f"{svc} patch invalid: replicas={replicas}, maxUnav={max_unavail}")
        replicas_map[svc] = replicas

    pdb_docs = _load_yaml_docs(overlay_dir / "pdb.yaml")
    for svc in targets:
        pdb = next((d for d in pdb_docs if d["metadata"]["name"] == f"{svc}-pdb"), None)
        if pdb is None or int(pdb["spec"]["minAvailable"]) < 1:
            raise AssertionError(f"Missing or invalid PodDisruptionBudget for {svc}")

    hpa_docs = _load_yaml_docs(overlay_dir / "hpa.yaml")
    for svc in targets:
        hpa = next((d for d in hpa_docs if d["metadata"]["name"] == f"{svc}-hpa"), None)
        if (
            hpa is None
            or int(hpa["spec"]["minReplicas"]) < 2
            or int(hpa["spec"]["maxReplicas"]) < 10
        ):
            raise AssertionError(f"Missing or invalid HPA for {svc}")

    report_path = root_dir / "tests" / "load" / "k8s-verification.md"
    if not report_path.is_file():
        raise AssertionError(f"Missing verification evidence file: {report_path}")
    report_text = report_path.read_text(encoding="utf-8")
    for marker in REQUIRED_VERIFICATION_MARKERS:
        if marker not in report_text:
            raise AssertionError(f"{report_path} missing required section marker {marker!r}")

    return {
        "grace_periods": grace_periods,
        "replicas": replicas_map,
        "verification_doc": str(report_path.relative_to(root_dir)),
    }


def _probe_tls13(host: str, port: int) -> str:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    with socket.create_connection((host, port), timeout=5.0) as sock:
        with ctx.wrap_socket(sock, server_hostname=host) as tls_sock:
            return tls_sock.version() or ""


def _strict_tls13_ctx() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    return ctx


def _run_cmd(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def _extract_ready_pods(pods_json: dict[str, Any]) -> list[str]:
    ready: list[str] = []
    for item in pods_json.get("items", []):
        meta = item.get("metadata", {})
        if meta.get("deletionTimestamp"):
            continue
        conditions = item.get("status", {}).get("conditions", [])
        is_ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions)
        if is_ready and meta.get("name"):
            ready.append(str(meta["name"]))
    return sorted(ready)


async def _get_ready_pods(namespace: str, deployment: str) -> list[str]:
    proc = await asyncio.to_thread(
        _run_cmd,
        [
            "kubectl",
            "get",
            "pods",
            "-n",
            namespace,
            "-l",
            f"app.kubernetes.io/name={deployment}",
            "-o",
            "json",
        ],
    )
    if proc.returncode != 0:
        raise RuntimeError(f"kubectl get pods failed for {deployment}: {proc.stderr}")
    return _extract_ready_pods(json.loads(proc.stdout))


async def _kill_and_wait_recovery(
    *,
    namespace: str,
    deployment: str,
    max_wait_seconds: float,
) -> PodFailoverRecord:
    initial_ready = await _get_ready_pods(namespace, deployment)
    target_pod = select_target_pod(initial_ready, preferred_index=0)
    print(f"[chaos] Deleting {deployment} pod: {target_pod}")

    started = time.monotonic()
    del_proc = await asyncio.to_thread(_run_cmd, build_delete_pod_command(namespace, target_pod))
    if del_proc.returncode != 0:
        raise RuntimeError(f"kubectl delete pod {target_pod} failed: {del_proc.stderr}")

    deadline = started + max_wait_seconds
    current_ready: list[str] = []
    replacement: str | None = None
    while time.monotonic() < deadline:
        await asyncio.sleep(1.0)
        current_ready = await _get_ready_pods(namespace, deployment)
        replacements = [name for name in current_ready if name not in set(initial_ready)]
        if len(current_ready) >= 2 and replacements:
            replacement = replacements[0]
            recovery_seconds = round(time.monotonic() - started, 2)
            print(
                f"[chaos] {deployment} recovered in {recovery_seconds:.2f}s "
                f"(replacement={replacement}, ready={len(current_ready)})"
            )
            return PodFailoverRecord(
                deployment=deployment,
                deleted_pod=target_pod,
                recovery_seconds=recovery_seconds,
                pods_ready_after=len(current_ready),
                replacement_pod=replacement,
            )

    elapsed = round(time.monotonic() - started, 2)
    return PodFailoverRecord(
        deployment=deployment,
        deleted_pod=target_pod,
        recovery_seconds=elapsed,
        pods_ready_after=len(current_ready),
        replacement_pod=replacement,
    )


async def run_live_chaos_failover(
    *,
    base_url: str,
    namespace: str,
    max_recovery_seconds: float,
    report_out: Path | None,
) -> int:
    import httpx
    import websockets

    parsed = urlparse(base_url)
    host = parsed.hostname or "localhost"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    tls_version = await asyncio.to_thread(_probe_tls13, host, port)
    wss_base = f"wss://{parsed.netloc}"
    password = os.getenv("SEED_DEFAULT_PASSWORD", DEFAULT_DEMO_PASSWORD)

    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        w_login = await client.post(
            f"{base_url}/api/v1/auth/login",
            json={
                "tenant_slug": "bistro-istanbul",
                "email": "waiter@bistro.local",
                "password": password,
            },
        )
        w_login.raise_for_status()
        waiter_token = w_login.json()["access_token"]
        waiter_headers = {"Authorization": f"Bearer {waiter_token}"}

        c_login = await client.post(
            f"{base_url}/api/v1/auth/login",
            json={
                "tenant_slug": "bistro-istanbul",
                "email": "chef@bistro.local",
                "password": password,
            },
        )
        c_login.raise_for_status()
        chef_token = c_login.json()["access_token"]
        chef_headers = {"Authorization": f"Bearer {chef_token}"}

        snap = (
            await client.get(
                f"{base_url}/api/v1/orders/snapshot?channels=tables,kds",
                headers=waiter_headers,
            )
        ).json()
        table = next((t for t in snap["tables"] if int(t["table_number"]) == 1), snap["tables"][0])
        table_id = str(table["id"])

        menu_body = (await client.get(f"{base_url}/api/v1/menu", headers=waiter_headers)).json()
        available_items = [
            item
            for item in menu_body["items"]
            if item.get("is_available") and int(item.get("stock_qty", 0)) >= 10
        ]
        available_items.sort(key=lambda item: int(item["stock_qty"]), reverse=True)
        if not available_items:
            raise RuntimeError("No high-stock seeded menu item available for chaos order stream.")
        chosen_item_id = str(available_items[0]["id"])

        samples: list[OrderSubmissionSample] = []
        stop_stream = asyncio.Event()
        two_confirmed = asyncio.Event()
        max_stream_orders = 24

        async def _submit_one_order() -> OrderSubmissionSample:
            idem_key = str(uuid4())
            t0 = time.monotonic()
            try:
                resp = await client.post(
                    f"{base_url}/api/v1/orders",
                    headers={**waiter_headers, "Idempotency-Key": idem_key},
                    json={
                        "table_id": table_id,
                        "items": [{"menu_item_id": chosen_item_id, "quantity": 1}],
                    },
                )
                latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                order_id = str(resp.json()["order_id"]) if resp.status_code == 201 else None
                return OrderSubmissionSample(
                    idempotency_key=idem_key,
                    status_code=resp.status_code,
                    order_id=order_id,
                    latency_ms=latency_ms,
                )
            except Exception as exc:
                latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                return OrderSubmissionSample(
                    idempotency_key=idem_key,
                    status_code=0,
                    order_id=None,
                    latency_ms=latency_ms,
                    error=type(exc).__name__,
                )

        async def _order_stream() -> None:
            confirmed_so_far = 0
            while not stop_stream.is_set() and len(samples) < max_stream_orders:
                sample = await _submit_one_order()
                samples.append(sample)
                if sample.status_code == 201:
                    confirmed_so_far += 1
                    if confirmed_so_far >= 2:
                        two_confirmed.set()
                await asyncio.sleep(0.4)

        ssl_ctx = _strict_tls13_ctx()
        ws_url = f"{wss_base}/ws?token={chef_token}&channels=kds"
        initial_ws = await websockets.connect(ws_url, ssl=ssl_ctx, open_timeout=10)
        connected_msg = json.loads(await asyncio.wait_for(initial_ws.recv(), timeout=5.0))
        if connected_msg.get("type") != "connected":
            raise RuntimeError(f"Expected initial WS connected frame, got {connected_msg}")

        stream_task = asyncio.create_task(_order_stream())
        try:
            await asyncio.wait_for(two_confirmed.wait(), timeout=15.0)
            order_failover = await _kill_and_wait_recovery(
                namespace=namespace,
                deployment="order-service",
                max_wait_seconds=max_recovery_seconds,
            )
            ws_failover = await _kill_and_wait_recovery(
                namespace=namespace,
                deployment="realtime-gateway",
                max_wait_seconds=max_recovery_seconds,
            )
        finally:
            stop_stream.set()
            await stream_task
            try:
                await initial_ws.close()
            except Exception:
                pass

        # Measure clean WebSocket reconnect and live post-failover event latency (< 1000 ms).
        reconnect_started = time.monotonic()
        reconnected_ws = await websockets.connect(ws_url, ssl=ssl_ctx, open_timeout=10)
        try:
            hello = json.loads(await asyncio.wait_for(reconnected_ws.recv(), timeout=5.0))
            if hello.get("type") != "connected":
                raise RuntimeError(f"Unexpected post-failover WS greeting: {hello}")
            ws_reconnect_seconds = round(time.monotonic() - reconnect_started, 2)

            probe_sample = await _submit_one_order()
            samples.append(probe_sample)
            if probe_sample.status_code != 201 or not probe_sample.order_id:
                raise RuntimeError(
                    f"Post-failover verification order failed: status={probe_sample.status_code}"
                )
            t_event_start = time.monotonic()
            event_deadline = t_event_start + 5.0
            post_failover_ws_event_ms = 5000.0
            while time.monotonic() < event_deadline:
                remaining = max(0.1, event_deadline - time.monotonic())
                raw = await asyncio.wait_for(reconnected_ws.recv(), timeout=remaining)
                evt = json.loads(raw)
                if (
                    evt.get("event") == "new_order"
                    and str(evt.get("order_id")) == probe_sample.order_id
                ):
                    post_failover_ws_event_ms = round(
                        (time.monotonic() - t_event_start) * 1000.0, 2
                    )
                    break
        finally:
            await reconnected_ws.close()

        kds_resp = await client.get(f"{base_url}/api/v1/orders/kds", headers=chef_headers)
        kds_resp.raise_for_status()
        persisted_ids = {str(order["order_id"]) for order in kds_resp.json()["orders"]}

    confirmed_ids, missing_ids = evaluate_confirmed_orders(samples, persisted_ids)
    transient_errors = sum(1 for sample in samples if sample.status_code != 201)

    pods_out = (
        await asyncio.to_thread(_run_cmd, ["kubectl", "get", "pods", "-n", namespace, "-o", "wide"])
    ).stdout
    hpa_out = (
        await asyncio.to_thread(_run_cmd, ["kubectl", "get", "hpa", "-n", namespace])
    ).stdout
    pdb_out = (
        await asyncio.to_thread(_run_cmd, ["kubectl", "get", "pdb", "-n", namespace])
    ).stdout

    report = ChaosFailoverReport(
        base_url=base_url,
        namespace=namespace,
        order_failover=order_failover,
        ws_failover=ws_failover,
        confirmed_order_ids=confirmed_ids,
        persisted_order_ids=sorted(persisted_ids),
        missing_order_ids=missing_ids,
        total_attempts=len(samples),
        transient_errors=transient_errors,
        ws_reconnect_seconds=ws_reconnect_seconds,
        post_failover_ws_event_ms=post_failover_ws_event_ms,
        tls_version=tls_version,
        max_recovery_seconds=max_recovery_seconds,
    )
    markdown = render_chaos_markdown_report(
        report,
        pods_output=pods_out,
        hpa_output=hpa_out,
        pdb_output=pdb_out,
    )
    if report_out is not None:
        def _write_report() -> None:
            report_out.parent.mkdir(parents=True, exist_ok=True)
            report_out.write_text(markdown, encoding="utf-8")

        await asyncio.to_thread(_write_report)
    print(markdown)
    return 0 if report.passed else 1


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Day 25 Kubernetes Chaos Failover verifier (NFR-6).",
    )
    parser.add_argument("--static-only", action="store_true")
    parser.add_argument("--base-url", default="https://localhost")
    parser.add_argument("--namespace", default="restaurant-saas")
    parser.add_argument("--max-recovery-seconds", type=float, default=60.0)
    parser.add_argument("--report-out", type=Path, default=None)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.static_only:
        summary = audit_static_chaos_contracts(ROOT_DIR)
        print(f"[chaos-static] PASS: {summary}")
        return 0
    return asyncio.run(
        run_live_chaos_failover(
            base_url=args.base_url.rstrip("/"),
            namespace=args.namespace,
            max_recovery_seconds=args.max_recovery_seconds,
            report_out=args.report_out,
        )
    )


if __name__ == "__main__":
    sys.exit(main())
