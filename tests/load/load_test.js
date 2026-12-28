// Day 27 k6 Load & WebSocket Latency Benchmark (NFR-1: p95 <= 1.0 s, NFR-2: 100 concurrent tenants)
//
// Usage:
//   k6 run tests/load/load_test.js
//   BASE_URL=https://localhost LOAD_VUS=100 LOAD_DURATION=30s k6 run tests/load/load_test.js
//
// Pre-requisites:
//   Provisioned tenants (`TENANT_SLUGS` CSV env var or default seeded `bistro-istanbul,aegean-kitchen`).
//   For automated CI execution without installing k6, see `scripts/run_load_benchmark.py`.

import { check } from "k6";
import http from "k6/http";
import { Trend, Counter } from "k6/metrics";
import ws from "k6/ws";

const BASE_URL = (__ENV.BASE_URL || "https://localhost").replace(/\/+$/, "");
const WS_BASE_URL = BASE_URL.replace(/^https:/, "wss:").replace(/^http:/, "ws:");
const LOAD_VUS = Number(__ENV.LOAD_VUS || "100");
const LOAD_DURATION = __ENV.LOAD_DURATION || "30s";
const DEMO_PASSWORD = __ENV.LOAD_PASSWORD || "DemoPass123!";
const TENANT_CONFIGS = [
  {
    slug: "bistro-istanbul",
    waiterEmail: "waiter@bistro.local",
    chefEmail: "chef@bistro.local",
  },
  {
    slug: "aegean-kitchen",
    waiterEmail: "waiter@aegean.local",
    chefEmail: "chef@aegean.local",
  },
];

export const orderToKdsLatencyMs = new Trend("order_to_kds_latency_ms", true);
export const ordersDeliveredCount = new Counter("orders_delivered_kds");
export const ordersFailedCount = new Counter("orders_failed");

export const options = {
  insecureSkipTLSVerify: true,
  scenarios: {
    hundred_tenants: {
      executor: "constant-vus",
      vus: LOAD_VUS,
      duration: LOAD_DURATION,
    },
  },
  thresholds: {
    order_to_kds_latency_ms: ["p(95)<=1000"],
    http_req_failed: ["rate<0.01"],
  },
};

function uuidv4() {
  return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (ch) => {
    const r = (Math.random() * 16) | 0;
    const v = ch === "x" ? r : (r & 0x3) | 0x8;
    return v.toString(16);
  });
}

function login(tenantSlug, email) {
  const res = http.post(
    `${BASE_URL}/api/v1/auth/login`,
    JSON.stringify({
      tenant_slug: tenantSlug,
      email,
      password: DEMO_PASSWORD,
    }),
    { headers: { "Content-Type": "application/json" } },
  );
  if (res.status !== 200) {
    return null;
  }
  return res.json("access_token");
}

export function setup() {
  const sessions = TENANT_CONFIGS.map((cfg) => {
    const waiterToken = login(cfg.slug, cfg.waiterEmail);
    const chefToken = login(cfg.slug, cfg.chefEmail);
    if (!waiterToken || !chefToken) {
      throw new Error(`Failed to authenticate seeded users for ${cfg.slug}`);
    }
    const headers = { Authorization: `Bearer ${waiterToken}` };
    const tablesRes = http.get(`${BASE_URL}/api/v1/tables`, { headers });
    const menuRes = http.get(`${BASE_URL}/api/v1/menu`, { headers });
    const tables = tablesRes.json("items") || [];
    const items = (menuRes.json("items") || []).filter(
      (item) => item.is_available && item.stock_qty > 5,
    );
    if (tables.length === 0 || items.length === 0) {
      throw new Error(`No tables or in-stock menu items found for ${cfg.slug}`);
    }
    return {
      slug: cfg.slug,
      waiterToken,
      chefToken,
      tableIds: tables.map((t) => t.id),
      menuItemId: items[0].id,
    };
  });
  return { sessions };
}

export default function (data) {
  const tenant = data.sessions[(__VU - 1) % data.sessions.length];
  const tableId = tenant.tableIds[(__VU - 1) % tenant.tableIds.length];
  const idempotencyKey = uuidv4();
  const wsUrl = `${WS_BASE_URL}/ws?token=${encodeURIComponent(tenant.chefToken)}&channels=kds`;

  let orderId = null;
  let startedAt = 0;
  let delivered = false;

  const wsRes = ws.connect(wsUrl, {}, (socket) => {
    socket.on("open", () => {
      startedAt = Date.now();
      const postRes = http.post(
        `${BASE_URL}/api/v1/orders`,
        JSON.stringify({
          table_id: tableId,
          items: [{ menu_item_id: tenant.menuItemId, quantity: 1 }],
        }),
        {
          headers: {
            "Content-Type": "application/json",
            Authorization: `Bearer ${tenant.waiterToken}`,
            "Idempotency-Key": idempotencyKey,
          },
        },
      );
      const ok = check(postRes, {
        "order created (201)": (r) => r.status === 201,
      });
      if (!ok) {
        ordersFailedCount.add(1);
        socket.close();
        return;
      }
      orderId = postRes.json("order_id");
    });

    socket.on("message", (raw) => {
      let msg;
      try {
        msg = JSON.parse(raw);
      } catch {
        return;
      }
      if (msg.event === "new_order" && orderId && msg.order_id === orderId) {
        const latencyMs = Date.now() - startedAt;
        orderToKdsLatencyMs.add(latencyMs);
        ordersDeliveredCount.add(1);
        delivered = true;
        socket.close();
      }
    });

    socket.setTimeout(() => {
      if (!delivered) {
        ordersFailedCount.add(1);
      }
      socket.close();
    }, 3000);
  });

  check(wsRes, { "ws upgrade (101)": (r) => r && r.status === 101 });
}
