"""Day 27 load & KDS WebSocket latency benchmark runner (NFR-1 <= 1.0 s, NFR-2 100 tenants).

Provisions N isolated ephemeral tenants in PostgreSQL, opens concurrent Chef KDS WebSockets,
submits Waiter `POST /api/v1/orders` requests with unique UUID `Idempotency-Key`s, measures
end-to-end **Order POST -> KDS WSS `new_order`** latency (`p50`/`p95`/`p99`), profiles hot
PostgreSQL queries via `EXPLAIN (ANALYZE, FORMAT JSON)`, and cleans up all ephemeral tenants.

Usage:
    python scripts/run_load_benchmark.py --static-only
    python scripts/run_load_benchmark.py \
        --base-url https://localhost \
        --admin-dsn "$DATABASE_ADMIN_URL" \
        --tenants 100 \
        --concurrency 25 \
        --max-p95-ms 1000 \
        --report-out /tmp/benchmark-report.md
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import ssl
import statistics
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from uuid import UUID, uuid4

ROOT_DIR = Path(__file__).resolve().parents[1]
K6_SCRIPT_PATH = ROOT_DIR / "tests" / "load" / "load_test.js"
REPORT_DOC_PATH = ROOT_DIR / "tests" / "load" / "benchmark-report.md"


@dataclass(frozen=True, slots=True)
class LatencyStats:
    """Summary percentiles computed from latency samples in milliseconds."""

    count: int
    min_ms: float
    p50_ms: float
    p95_ms: float
    p99_ms: float
    max_ms: float
    mean_ms: float


@dataclass(frozen=True, slots=True)
class QueryProfileResult:
    """EXPLAIN (ANALYZE, FORMAT JSON) summary for a hot tenant-scoped SQL query."""

    name: str
    execution_time_ms: float
    planning_time_ms: float
    top_node_type: str


@dataclass(frozen=True, slots=True)
class BenchmarkReport:
    """Structured Day 27 100-tenant benchmark result and NFR-1/NFR-2 verdict."""

    passed: bool
    base_url: str
    tenant_count: int
    concurrency: int
    orders_attempted: int
    orders_delivered: int
    error_count: int
    total_duration_seconds: float
    throughput_rps: float
    max_p95_ms: float
    latency: LatencyStats | None
    query_profiles: tuple[QueryProfileResult, ...]
    violations: tuple[str, ...]

    def to_markdown(self) -> str:
        """Render the benchmark report as concise Markdown."""
        timestamp = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        verdict = "PASS" if self.passed else "FAIL"
        lines = [
            "# Day 27 Live 100-Tenant Load & KDS Latency Report (NFR-1, NFR-2)",
            "",
            f"- **Timestamp (UTC):** {timestamp}",
            f"- **Target:** `{self.base_url}`",
            f"- **Concurrent Tenants Simulated:** `{self.tenant_count}` "
            f"(wave concurrency: `{self.concurrency}`)",
            f"- **Orders Delivered (POST -> KDS WSS):** "
            f"`{self.orders_delivered}/{self.orders_attempted}`",
            f"- **Errors:** `{self.error_count}`",
            f"- **Wall Duration:** `{self.total_duration_seconds:.2f} s` "
            f"(throughput: `{self.throughput_rps:.2f} orders/s`)",
            f"- **NFR-1 Threshold:** `p95 <= {self.max_p95_ms:.1f} ms`",
            f"- **Verdict:** **{verdict}**",
            "",
        ]
        if self.latency is not None:
            lines.extend(
                [
                    "## Order POST -> KDS WebSocket Latency",
                    "",
                    "| Metric | Latency (ms) |",
                    "| :--- | ---: |",
                    f"| `min` | {self.latency.min_ms:.2f} |",
                    f"| `p50` | {self.latency.p50_ms:.2f} |",
                    f"| `mean` | {self.latency.mean_ms:.2f} |",
                    f"| `p95` | {self.latency.p95_ms:.2f} |",
                    f"| `p99` | {self.latency.p99_ms:.2f} |",
                    f"| `max` | {self.latency.max_ms:.2f} |",
                    "",
                ]
            )
        if self.query_profiles:
            lines.extend(
                [
                    "## PostgreSQL Query Profiles (`EXPLAIN ANALYZE`)",
                    "",
                    "| Query | Execution (ms) | Planning (ms) | Plan Node |",
                    "| :--- | ---: | ---: | :--- |",
                ]
            )
            for qp in self.query_profiles:
                lines.append(
                    f"| `{qp.name}` | {qp.execution_time_ms:.3f} | "
                    f"{qp.planning_time_ms:.3f} | `{qp.top_node_type}` |"
                )
            lines.append("")

        if self.violations:
            lines.extend(["## Violations", ""])
            for violation in self.violations:
                lines.append(f"- {violation}")

        return "\n".join(lines) + "\n"


def _percentile(sorted_vals: Sequence[float], pct: float) -> float:
    if not sorted_vals:
        raise ValueError("Cannot compute percentile of an empty sequence.")
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    rank = (pct / 100.0) * (len(sorted_vals) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return float(sorted_vals[low])
    weight = rank - low
    return float(sorted_vals[low] * (1.0 - weight) + sorted_vals[high] * weight)


def compute_latency_stats(samples_ms: Sequence[float]) -> LatencyStats:
    """Compute min, p50, p95, p99, max, and mean over latency samples (ms)."""
    if not samples_ms:
        raise ValueError("samples_ms must not be empty.")
    ordered = sorted(float(v) for v in samples_ms)
    return LatencyStats(
        count=len(ordered),
        min_ms=ordered[0],
        p50_ms=_percentile(ordered, 50.0),
        p95_ms=_percentile(ordered, 95.0),
        p99_ms=_percentile(ordered, 99.0),
        max_ms=ordered[-1],
        mean_ms=float(statistics.fmean(ordered)),
    )


def evaluate_benchmark(
    *,
    base_url: str,
    tenant_count: int,
    concurrency: int,
    orders_attempted: int,
    latencies_ms: Sequence[float],
    error_count: int,
    total_duration_seconds: float,
    max_p95_ms: float = 1000.0,
    query_profiles: Sequence[QueryProfileResult] = (),
) -> BenchmarkReport:
    """Evaluate benchmark outcomes against NFR-1 (p95 <= 1s) and NFR-2 (100 tenants)."""
    violations: list[str] = []
    latency = compute_latency_stats(latencies_ms) if latencies_ms else None
    delivered = len(latencies_ms)

    if error_count > 0:
        violations.append(f"order_errors: {error_count} failed request(s)/delivery timeout(s)")
    if delivered != orders_attempted:
        violations.append(
            f"incomplete_delivery: delivered={delivered} != attempted={orders_attempted}"
        )
    if latency is None:
        violations.append("no_latency_samples_recorded")
    elif latency.p95_ms > max_p95_ms:
        violations.append(
            f"nfr1_p95_exceeded: p95={latency.p95_ms:.2f}ms > limit={max_p95_ms:.2f}ms"
        )

    safe_duration = max(total_duration_seconds, 0.001)
    return BenchmarkReport(
        passed=len(violations) == 0,
        base_url=base_url,
        tenant_count=tenant_count,
        concurrency=concurrency,
        orders_attempted=orders_attempted,
        orders_delivered=delivered,
        error_count=error_count,
        total_duration_seconds=total_duration_seconds,
        throughput_rps=delivered / safe_duration,
        max_p95_ms=max_p95_ms,
        latency=latency,
        query_profiles=tuple(query_profiles),
        violations=tuple(violations),
    )


def _to_asyncpg_dsn(url: str) -> str:
    cleaned = url.strip()
    if cleaned.startswith("postgresql+asyncpg://"):
        return "postgresql://" + cleaned.removeprefix("postgresql+asyncpg://")
    return cleaned


def _to_ws_base_url(base_url: str) -> str:
    parsed = urlparse(base_url)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return f"{scheme}://{parsed.netloc}"


def _insecure_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


@dataclass(frozen=True, slots=True)
class _ProvisionedTenant:
    tenant_id: UUID
    slug: str
    waiter_email: str
    chef_email: str
    table_id: UUID
    menu_item_id: UUID


async def _provision_tenants(
    conn: Any,
    *,
    prefix: str,
    count: int,
    password_hash: str,
) -> list[_ProvisionedTenant]:
    tenants: list[_ProvisionedTenant] = []
    for idx in range(1, count + 1):
        tenant_id = uuid4()
        waiter_id = uuid4()
        chef_id = uuid4()
        table_id = uuid4()
        menu_item_id = uuid4()
        slug = f"{prefix}-{idx:03d}"
        waiter_email = f"waiter@{slug}.local"
        chef_email = f"chef@{slug}.local"

        await conn.execute(
            """
            INSERT INTO tenants (id, slug, name, currency, tax_rate, is_active)
            VALUES ($1, $2, $3, 'TRY', 0.1000, true)
            """,
            tenant_id,
            slug,
            f"Bench Tenant {idx:03d}",
        )
        await conn.execute(
            """
            INSERT INTO users (id, tenant_id, full_name, email, password_hash, role, is_active)
            VALUES
                ($1, $3, 'Bench Waiter', $4, $5, 'waiter', true),
                ($2, $3, 'Bench Chef', $6, $5, 'chef', true)
            """,
            waiter_id,
            chef_id,
            tenant_id,
            waiter_email,
            password_hash,
            chef_email,
        )
        await conn.execute(
            """
            INSERT INTO tables (id, tenant_id, table_number, name, capacity, status, qr_version)
            VALUES ($1, $2, 1, 'Bench Table 1', 4, 'empty', 1)
            """,
            table_id,
            tenant_id,
        )
        await conn.execute(
            """
            INSERT INTO menu_items (
                id, tenant_id, name, category, description, price, stock_qty, is_available
            )
            VALUES ($1, $2, 'Bench Kebap', 'Mains', 'Load test item', $3, 1000, true)
            """,
            menu_item_id,
            tenant_id,
            Decimal("150.00"),
        )
        tenants.append(
            _ProvisionedTenant(
                tenant_id=tenant_id,
                slug=slug,
                waiter_email=waiter_email,
                chef_email=chef_email,
                table_id=table_id,
                menu_item_id=menu_item_id,
            )
        )
    return tenants


async def _profile_hot_queries(conn: Any, sample_tenant_id: UUID) -> list[QueryProfileResult]:
    queries = (
        (
            "kds_queue_by_tenant_status",
            """
            EXPLAIN (ANALYZE, FORMAT JSON)
            SELECT id, table_id, status, created_at
            FROM orders
            WHERE tenant_id = $1::uuid
              AND status IN ('pending', 'preparing')
            ORDER BY created_at ASC
            """,
        ),
        (
            "menu_by_tenant_category",
            """
            EXPLAIN (ANALYZE, FORMAT JSON)
            SELECT id, name, category, price, stock_qty, is_available
            FROM menu_items
            WHERE tenant_id = $1::uuid
              AND is_available = true
            ORDER BY category ASC, name ASC
            """,
        ),
    )
    results: list[QueryProfileResult] = []
    for name, sql in queries:
        raw = await conn.fetchval(sql, str(sample_tenant_id))
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        root_plan = parsed[0]
        results.append(
            QueryProfileResult(
                name=name,
                execution_time_ms=float(root_plan.get("Execution Time", 0.0)),
                planning_time_ms=float(root_plan.get("Planning Time", 0.0)),
                top_node_type=str(root_plan.get("Plan", {}).get("Node Type", "unknown")),
            )
        )
    return results


async def _purge_ephemeral_redis_jobs(
    redis_url: str,
    tenant_ids: set[str],
) -> None:
    """Remove any leftover benchmark jobs from stock queues before deleting ephemeral tenants."""
    if not tenant_ids:
        return
    try:
        from redis.asyncio import from_url
    except ImportError:
        return

    client = from_url(redis_url, decode_responses=True)
    try:
        for queue_key in ("queue:stock_deduction", "queue:stock_deduction:dlq"):
            entries = await client.lrange(queue_key, 0, -1)
            for raw in entries:
                try:
                    payload = json.loads(raw)
                except Exception:
                    continue
                if str(payload.get("tenant_id", "")) in tenant_ids:
                    await client.lrem(queue_key, 0, raw)
    finally:
        await client.aclose()


async def run_100_tenant_benchmark(
    *,
    base_url: str,
    admin_dsn: str,
    tenant_count: int = 100,
    concurrency: int = 25,
    max_p95_ms: float = 1000.0,
    ws_timeout_seconds: float = 5.0,
    redis_url: str | None = None,
) -> BenchmarkReport:
    """Provision N ephemeral tenants and measure live Order POST -> KDS WSS latency."""
    import asyncpg
    import httpx
    import websockets

    sys.path.insert(0, str(ROOT_DIR / "services"))
    from shared.security import hash_password

    normalized_base = base_url.rstrip("/")
    ws_base = _to_ws_base_url(normalized_base)
    ssl_ctx = _insecure_ssl_context() if normalized_base.startswith("https://") else None
    prefix = f"bench-{uuid4().hex[:6]}"
    password = f"Bench!{uuid4().hex[:10]}"
    password_hash = hash_password(password)
    dsn = _to_asyncpg_dsn(admin_dsn)

    conn = await asyncpg.connect(dsn=dsn, timeout=10.0)
    tenants: list[_ProvisionedTenant] = []
    effective_redis_url = redis_url or os.getenv("REDIS_URL")
    try:
        tenants = await _provision_tenants(
            conn,
            prefix=prefix,
            count=tenant_count,
            password_hash=password_hash,
        )

        # Authenticate Waiter & Chef sessions with bounded concurrency to avoid Argon2id saturation.
        auth_sem = asyncio.Semaphore(10)
        tokens: dict[UUID, tuple[str, str]] = {}

        async with httpx.AsyncClient(
            base_url=normalized_base,
            verify=False,
            timeout=20.0,
            limits=httpx.Limits(max_connections=max(20, concurrency * 2)),
        ) as client:

            async def _auth_pair(tenant: _ProvisionedTenant) -> None:
                async with auth_sem:
                    w_resp = await client.post(
                        "/api/v1/auth/login",
                        json={
                            "tenant_slug": tenant.slug,
                            "email": tenant.waiter_email,
                            "password": password,
                        },
                    )
                    c_resp = await client.post(
                        "/api/v1/auth/login",
                        json={
                            "tenant_slug": tenant.slug,
                            "email": tenant.chef_email,
                            "password": password,
                        },
                    )
                    if w_resp.status_code != 200 or c_resp.status_code != 200:
                        raise RuntimeError(
                            f"Login failed for {tenant.slug}: "
                            f"waiter={w_resp.status_code}, chef={c_resp.status_code}"
                        )
                    tokens[tenant.tenant_id] = (
                        str(w_resp.json()["access_token"]),
                        str(c_resp.json()["access_token"]),
                    )

            await asyncio.gather(*(_auth_pair(t) for t in tenants))

            latencies_ms: list[float] = []
            errors = 0
            wave_sem = asyncio.Semaphore(max(1, concurrency))

            async def _execute_tenant_order(tenant: _ProvisionedTenant) -> None:
                nonlocal errors
                waiter_tok, chef_tok = tokens[tenant.tenant_id]
                ws_url = f"{ws_base}/ws?token={chef_tok}&channels=kds"
                async with wave_sem:
                    try:
                        async with websockets.connect(
                            ws_url,
                            ssl=ssl_ctx,
                            open_timeout=10.0,
                            close_timeout=3.0,
                        ) as ws:
                            t0 = time.perf_counter()
                            resp = await client.post(
                                "/api/v1/orders",
                                headers={
                                    "Authorization": f"Bearer {waiter_tok}",
                                    "Idempotency-Key": str(uuid4()),
                                },
                                json={
                                    "table_id": str(tenant.table_id),
                                    "items": [
                                        {"menu_item_id": str(tenant.menu_item_id), "quantity": 1}
                                    ],
                                },
                            )
                            if resp.status_code != 201:
                                errors += 1
                                return
                            order_id = str(resp.json()["order_id"])

                            deadline = t0 + ws_timeout_seconds
                            while True:
                                remaining = deadline - time.perf_counter()
                                if remaining <= 0:
                                    errors += 1
                                    return
                                raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
                                msg = json.loads(raw)
                                if (
                                    msg.get("event") == "new_order"
                                    and str(msg.get("order_id")) == order_id
                                ):
                                    latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                                    return
                    except Exception:
                        errors += 1

            wall_start = time.perf_counter()
            await asyncio.gather(*(_execute_tenant_order(t) for t in tenants))
            total_duration = time.perf_counter() - wall_start

        query_profiles = await _profile_hot_queries(conn, tenants[0].tenant_id)
    finally:
        tenant_ids = [t.tenant_id for t in tenants]
        if effective_redis_url and tenant_ids:
            await _purge_ephemeral_redis_jobs(
                effective_redis_url,
                {str(tid) for tid in tenant_ids},
            )
            # Briefly allow any single in-flight worker pop to settle before deleting tenants.
            await asyncio.sleep(0.25)
            await _purge_ephemeral_redis_jobs(
                effective_redis_url,
                {str(tid) for tid in tenant_ids},
            )
        await conn.execute("DELETE FROM tenants WHERE slug LIKE $1", f"{prefix}-%")
        await conn.close()

    return evaluate_benchmark(
        base_url=normalized_base,
        tenant_count=tenant_count,
        concurrency=concurrency,
        orders_attempted=tenant_count,
        latencies_ms=latencies_ms,
        error_count=errors,
        total_duration_seconds=total_duration,
        max_p95_ms=max_p95_ms,
        query_profiles=query_profiles,
    )


def run_static_audit() -> int:
    """Validate k6 script, benchmark report template, and percentile math offline."""
    if not K6_SCRIPT_PATH.is_file():
        print(f"ERROR: Missing {K6_SCRIPT_PATH}", file=sys.stderr)
        return 1
    k6_text = K6_SCRIPT_PATH.read_text(encoding="utf-8")
    for token in ("order_to_kds_latency_ms", "p(95)<=1000", "Idempotency-Key", "/ws?token=", "100"):
        if token not in k6_text:
            print(f"ERROR: Missing '{token}' in {K6_SCRIPT_PATH}", file=sys.stderr)
            return 1

    if not REPORT_DOC_PATH.is_file():
        print(f"ERROR: Missing {REPORT_DOC_PATH}", file=sys.stderr)
        return 1
    report_text = REPORT_DOC_PATH.read_text(encoding="utf-8")
    for marker in ("NFR-1", "NFR-2", "NFR-4", "NFR-5", "NFR-7", "NFR-8"):
        if marker not in report_text:
            print(f"ERROR: Missing '{marker}' in {REPORT_DOC_PATH}", file=sys.stderr)
            return 1

    stats = compute_latency_stats([10.0, 20.0, 30.0, 40.0, 100.0])
    assert stats.count == 5 and stats.p50_ms == 30.0 and stats.max_ms == 100.0
    print("[load-benchmark] static audit PASS: load_test.js, benchmark-report.md, percentile math.")
    return 0


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Day 27 100-tenant load & KDS WebSocket latency benchmark (NFR-1, NFR-2)."
    )
    parser.add_argument("--static-only", action="store_true", help="Run offline contract audit.")
    parser.add_argument(
        "--base-url",
        default=os.getenv("LIVE_TLS_BASE_URL", "https://localhost"),
        help="Target HTTPS gateway URL.",
    )
    parser.add_argument(
        "--admin-dsn",
        default=os.getenv(
            "DATABASE_ADMIN_URL",
            "postgresql://postgres:change_me_admin_local_only@127.0.0.1:5432/restaurant_saas",
        ),
        help="Admin PostgreSQL DSN for ephemeral tenant setup/cleanup and EXPLAIN ANALYZE.",
    )
    parser.add_argument("--tenants", type=int, default=100, help="Number of tenants to simulate.")
    parser.add_argument("--concurrency", type=int, default=25, help="Concurrent order/WSS wave.")
    parser.add_argument("--max-p95-ms", type=float, default=1000.0, help="NFR-1 p95 limit (ms).")
    parser.add_argument("--report-out", type=Path, default=None, help="Optional Markdown path.")
    parser.add_argument(
        "--redis-url",
        default=os.getenv("REDIS_URL"),
        help="Optional Redis URL to purge ephemeral stock jobs before tenant cleanup.",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.static_only:
        return run_static_audit()

    report = asyncio.run(
        run_100_tenant_benchmark(
            base_url=args.base_url,
            admin_dsn=args.admin_dsn,
            tenant_count=args.tenants,
            concurrency=args.concurrency,
            max_p95_ms=args.max_p95_ms,
            redis_url=args.redis_url,
        )
    )
    markdown = report.to_markdown()
    if args.report_out is not None:
        args.report_out.parent.mkdir(parents=True, exist_ok=True)
        args.report_out.write_text(markdown, encoding="utf-8")
    print(markdown, end="")
    return 0 if report.passed else 1


if __name__ == "__main__":
    sys.exit(main())
