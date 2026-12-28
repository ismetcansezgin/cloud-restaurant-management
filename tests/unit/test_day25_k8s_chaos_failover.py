"""Day 25 unit tests: Kubernetes Chaos Failover verifier contracts and verdict logic (NFR-6)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from scripts.verify_k8s_chaos_failover import (
    ChaosFailoverReport,
    OrderSubmissionSample,
    PodFailoverRecord,
    audit_static_chaos_contracts,
    build_delete_pod_command,
    evaluate_confirmed_orders,
    render_chaos_markdown_report,
    select_target_pod,
)

ROOT_DIR = Path(__file__).resolve().parents[2]


def test_static_chaos_failover_contracts_pass() -> None:
    summary = audit_static_chaos_contracts(ROOT_DIR)
    assert summary["grace_periods"] == {"order-service": 45, "realtime-gateway": 45}
    assert summary["replicas"]["order-service"] >= 2
    assert summary["replicas"]["realtime-gateway"] >= 2
    assert summary["verification_doc"].replace("\\", "/") == "tests/load/k8s-verification.md"


def test_delete_pod_command_and_target_selection() -> None:
    cmd = build_delete_pod_command("restaurant-saas", "order-service-abc12")
    assert cmd == [
        "kubectl",
        "delete",
        "pod",
        "order-service-abc12",
        "-n",
        "restaurant-saas",
        "--wait=false",
    ]
    assert select_target_pod(["pod-a", "pod-b"]) == "pod-a"
    assert select_target_pod(["pod-a", "pod-b"], preferred_index=1) == "pod-b"
    with pytest.raises(ValueError, match="empty"):
        select_target_pod([])


def test_evaluate_confirmed_orders_deduplicates_and_detects_missing() -> None:
    samples = [
        OrderSubmissionSample("k1", 201, "ord-1", 12.0),
        OrderSubmissionSample("k2", 503, None, 15.0),
        OrderSubmissionSample("k1", 201, "ord-1", 11.0),
        OrderSubmissionSample("k3", 201, "ord-2", 18.0),
        OrderSubmissionSample("k4", 0, None, 20.0, error="ConnectError"),
    ]
    confirmed, missing = evaluate_confirmed_orders(samples, {"ord-1", "ord-2"})
    assert confirmed == ["ord-1", "ord-2"]
    assert missing == []

    confirmed_bad, missing_bad = evaluate_confirmed_orders(samples, {"ord-1"})
    assert confirmed_bad == ["ord-1", "ord-2"]
    assert missing_bad == ["ord-2"]


def test_chaos_failover_report_verdict_and_markdown_rendering() -> None:
    order_rec = PodFailoverRecord("order-service", "order-pod-1", 14.2, 2, "order-pod-3")
    ws_rec = PodFailoverRecord("realtime-gateway", "ws-pod-1", 12.8, 2, "ws-pod-3")

    passing = ChaosFailoverReport(
        base_url="https://localhost",
        namespace="restaurant-saas",
        order_failover=order_rec,
        ws_failover=ws_rec,
        confirmed_order_ids=["ord-1", "ord-2"],
        persisted_order_ids=["ord-1", "ord-2"],
        missing_order_ids=[],
        total_attempts=4,
        transient_errors=2,
        ws_reconnect_seconds=1.1,
        post_failover_ws_event_ms=145.5,
        tls_version="TLSv1.3",
    )
    assert passing.passed is True

    md = render_chaos_markdown_report(
        passing,
        pods_output="order-pod-3  1/1  Running",
        hpa_output="order-service-hpa  2/10",
        pdb_output="order-service-pdb  1",
    )
    assert "PASS (NFR-6 Chaos Failover)" in md
    assert "`0` lost confirmed orders" in md
    assert "order-pod-1" in md and "order-pod-3" in md
    assert "ws-pod-1" in md and "ws-pod-3" in md
    assert "`TLSv1.3`" in md

    # Slow recovery (> 60s), dropped order, or slow WS delivery (>= 1000ms) must fail.
    slow_recovery = replace(
        passing,
        order_failover=PodFailoverRecord(
            "order-service", "order-pod-1", 61.5, 2, "order-pod-3"
        ),
    )
    assert slow_recovery.passed is False

    dropped_order = replace(passing, missing_order_ids=["ord-2"])
    assert dropped_order.passed is False

    slow_ws = replace(passing, post_failover_ws_event_ms=1250.0)
    assert slow_ws.passed is False
