"""Unit tests for Day 27-28 load benchmark math, k6 contracts, and report markers."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parents[2]
BENCHMARK_SCRIPT = ROOT_DIR / "scripts" / "run_load_benchmark.py"
K6_SCRIPT = ROOT_DIR / "tests" / "load" / "load_test.js"
REPORT_DOC = ROOT_DIR / "tests" / "load" / "benchmark-report.md"


def _load_benchmark_module():
    spec = importlib.util.spec_from_file_location("run_load_benchmark", BENCHMARK_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_compute_latency_stats_and_empty_guard() -> None:
    mod = _load_benchmark_module()
    stats = mod.compute_latency_stats([100.0, 20.0, 50.0, 80.0, 200.0])
    assert stats.count == 5
    assert stats.min_ms == 20.0
    assert stats.p50_ms == 80.0
    assert stats.max_ms == 200.0
    assert stats.p95_ms >= stats.p50_ms
    assert stats.p99_ms >= stats.p95_ms
    assert stats.mean_ms == pytest.approx(90.0)

    single = mod.compute_latency_stats([42.5])
    assert single.min_ms == single.p50_ms == single.p95_ms == single.max_ms == 42.5

    with pytest.raises(ValueError, match="must not be empty"):
        mod.compute_latency_stats([])


def test_evaluate_benchmark_passes_and_enforces_nfr1_nfr2_thresholds() -> None:
    mod = _load_benchmark_module()

    passing = mod.evaluate_benchmark(
        base_url="https://localhost",
        tenant_count=100,
        concurrency=25,
        orders_attempted=100,
        latencies_ms=[float(i) for i in range(1, 101)],
        error_count=0,
        total_duration_seconds=2.5,
        max_p95_ms=1000.0,
        query_profiles=(
            mod.QueryProfileResult(
                name="kds_queue_by_tenant_status",
                execution_time_ms=0.12,
                planning_time_ms=0.05,
                top_node_type="Sort",
            ),
        ),
    )
    assert passing.passed is True
    assert passing.violations == ()
    md = passing.to_markdown()
    assert "**PASS**" in md
    assert "kds_queue_by_tenant_status" in md

    slow = mod.evaluate_benchmark(
        base_url="https://localhost",
        tenant_count=100,
        concurrency=25,
        orders_attempted=100,
        latencies_ms=[1200.0] * 100,
        error_count=0,
        total_duration_seconds=5.0,
        max_p95_ms=1000.0,
    )
    assert slow.passed is False
    assert any("nfr1_p95_exceeded" in v for v in slow.violations)

    errored = mod.evaluate_benchmark(
        base_url="https://localhost",
        tenant_count=100,
        concurrency=25,
        orders_attempted=100,
        latencies_ms=[50.0] * 98,
        error_count=2,
        total_duration_seconds=3.0,
        max_p95_ms=1000.0,
    )
    assert errored.passed is False
    joined = "\n".join(errored.violations)
    assert "order_errors" in joined
    assert "incomplete_delivery" in joined


def test_k6_script_and_benchmark_report_static_audit() -> None:
    mod = _load_benchmark_module()
    assert mod.run_static_audit() == 0

    k6_text = K6_SCRIPT.read_text(encoding="utf-8")
    assert "vus: LOAD_VUS" in k6_text
    assert 'LOAD_VUS = Number(__ENV.LOAD_VUS || "100")' in k6_text
    assert "p(95)<=1000" in k6_text
    assert "Idempotency-Key" in k6_text

    report_text = REPORT_DOC.read_text(encoding="utf-8")
    for marker in ("NFR-1", "NFR-2", "NFR-4", "NFR-5", "NFR-7", "NFR-8", "Last-1-Unit"):
        assert marker in report_text
