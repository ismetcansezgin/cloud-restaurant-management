"""Day 25 unit tests: Kind cluster bootstrap, preStop drain, and zero-downtime rolling update.

Validates `@aydin-eng`'s Day 25 deliverables (`NFR-3`, `NFR-5`, `NFR-6`, `NFR-13`):
1. `k8s/kind/cluster-config.yaml`, `scripts/k8s_bootstrap_kind.sh`, `preStop` hooks on
   `k8s/overlays/local/patches/rolling-update-and-replicas.yaml`, and CI `k8s-kind-rolling-update`.
2. `summarize_poll_samples` exact counts, percentiles, and zero-downtime pass/fail verdict.
3. `build_rolling_update_command` and `render_verification_markdown` evidence formatting.
"""

from __future__ import annotations

from pathlib import Path

from scripts.verify_k8s_rolling_update import (
    PollSample,
    audit_k8s_day25_static_contracts,
    build_rolling_update_command,
    render_verification_markdown,
    summarize_poll_samples,
)

ROOT_DIR = Path(__file__).resolve().parents[2]


def test_day25_kind_cluster_bootstrap_and_prestop_contracts() -> None:
    summary = audit_k8s_day25_static_contracts(ROOT_DIR)
    assert summary["cluster_name"] == "restaurant-saas"
    assert (80, 80) in summary["mapped_ports"]
    assert (443, 443) in summary["mapped_ports"]
    assert "menu-stock-service" in summary["prestop_patched_services"]


def test_rolling_update_metrics_summarizer_and_zero_downtime_verdict() -> None:
    clean_samples = [
        PollSample(status_code=200, latency_ms=10.0),
        PollSample(status_code=200, latency_ms=20.0),
        PollSample(status_code=200, latency_ms=30.0),
        PollSample(status_code=200, latency_ms=40.0),
    ]
    metrics = summarize_poll_samples(
        clean_samples,
        rollout_duration_seconds=18.42,
        target_image="restaurant-menu-stock-service:rolling-v2",
        tls_version="TLSv1.3",
    )
    assert metrics.total_requests == 4
    assert metrics.succeeded_requests == 4
    assert metrics.failed_requests == 0
    assert metrics.status_counts == {"200": 4}
    assert metrics.p50_ms == 20.0
    assert metrics.p95_ms == 40.0
    assert metrics.max_ms == 40.0
    assert metrics.zero_downtime_passed is True

    # Any single 502 or network error must fail zero-downtime check
    degraded = [
        *clean_samples,
        PollSample(status_code=502, latency_ms=55.0),
        PollSample(status_code=0, latency_ms=100.0, error="ConnectError"),
    ]
    bad_metrics = summarize_poll_samples(
        degraded,
        rollout_duration_seconds=19.0,
        target_image="restaurant-menu-stock-service:rolling-v2",
        tls_version="TLSv1.3",
    )
    assert bad_metrics.total_requests == 6
    assert bad_metrics.succeeded_requests == 4
    assert bad_metrics.failed_requests == 2
    assert bad_metrics.status_counts == {"200": 4, "502": 1, "ERR:ConnectError": 1}
    assert bad_metrics.zero_downtime_passed is False


def test_rolling_update_command_and_markdown_evidence_rendering() -> None:
    cmd = build_rolling_update_command(
        namespace="restaurant-saas",
        deployment="menu-stock-service",
        container="menu-stock-service",
        image="restaurant-menu-stock-service:rolling-v2",
    )
    assert cmd == [
        "kubectl",
        "set",
        "image",
        "deployment/menu-stock-service",
        "menu-stock-service=restaurant-menu-stock-service:rolling-v2",
        "-n",
        "restaurant-saas",
    ]

    metrics = summarize_poll_samples(
        [PollSample(status_code=200, latency_ms=14.5) for _ in range(25)],
        rollout_duration_seconds=21.5,
        target_image="restaurant-menu-stock-service:rolling-v2",
        tls_version="TLSv1.3",
    )
    md = render_verification_markdown(
        metrics,
        cluster_name="restaurant-saas",
        namespace="restaurant-saas",
        deployment="menu-stock-service",
        pods_output="menu-stock-service-abc   1/1   Running",
        hpa_output="order-service-hpa   2/10",
        pdb_output="menu-stock-service-pdb   1",
    )
    assert "PASS (Zero Downtime)" in md
    assert "`0` failed" in md
    assert "`TLSv1.3`" in md
    assert "restaurant-menu-stock-service:rolling-v2" in md
