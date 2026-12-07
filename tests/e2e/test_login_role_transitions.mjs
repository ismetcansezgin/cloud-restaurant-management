import assert from "node:assert/strict";
import test from "node:test";
import {
  ROLE_HOME_ROUTES,
  STAFF_ROUTE_ROLES,
  canRoleAccessRoute,
  getAllowedStaffRoutes,
  resolvePostLoginRedirect,
} from "../../frontend/src/lib/routeAccess.ts";

test("maps each staff role to its canonical Day 05 placeholder landing route", () => {
  assert.deepEqual(ROLE_HOME_ROUTES, {
    waiter: "/waiter",
    chef: "/kds",
    cashier: "/cashier",
    manager: "/manager",
  });
});

test("enforces role access matrix across Waiter, Chef, Cashier, and Manager routes", () => {
  assert.deepEqual(getAllowedStaffRoutes("waiter"), ["/waiter"]);
  assert.equal(canRoleAccessRoute("waiter", "/waiter"), true);
  assert.equal(canRoleAccessRoute("waiter", "/kds"), false);
  assert.equal(canRoleAccessRoute("waiter", "/cashier"), false);
  assert.equal(canRoleAccessRoute("waiter", "/manager"), false);

  assert.deepEqual(getAllowedStaffRoutes("chef"), ["/kds"]);
  assert.equal(canRoleAccessRoute("chef", "/kds"), true);
  assert.equal(canRoleAccessRoute("chef", "/waiter"), false);
  assert.equal(canRoleAccessRoute("chef", "/cashier"), false);
  assert.equal(canRoleAccessRoute("chef", "/manager"), false);

  assert.deepEqual(getAllowedStaffRoutes("cashier"), ["/cashier"]);
  assert.equal(canRoleAccessRoute("cashier", "/cashier"), true);
  assert.equal(canRoleAccessRoute("cashier", "/waiter"), false);
  assert.equal(canRoleAccessRoute("cashier", "/kds"), false);
  assert.equal(canRoleAccessRoute("cashier", "/manager"), false);

  assert.deepEqual(getAllowedStaffRoutes("manager"), [
    "/waiter",
    "/kds",
    "/cashier",
    "/manager",
  ]);
  for (const route of Object.keys(STAFF_ROUTE_ROLES)) {
    assert.equal(canRoleAccessRoute("manager", route), true);
  }
});

test("resolvePostLoginRedirect preserves authorized deep links and falls back safely", () => {
  assert.equal(resolvePostLoginRedirect("manager", "/cashier"), "/cashier");
  assert.equal(
    resolvePostLoginRedirect("waiter", "/waiter?table=5"),
    "/waiter?table=5",
  );
  assert.equal(resolvePostLoginRedirect("chef", "/manager"), "/kds");
  assert.equal(resolvePostLoginRedirect("waiter", "/login"), "/waiter");
  assert.equal(resolvePostLoginRedirect("cashier", null), "/cashier");
  assert.equal(resolvePostLoginRedirect("waiter", "/unknown"), "/waiter");
});

const liveTlsBaseUrl = process.env.LIVE_TLS_BASE_URL?.replace(/\/$/, "");

test(
  "live Nginx TLS 1.3 login smoke test across all 4 seeded roles",
  { skip: !liveTlsBaseUrl },
  async () => {
    const apiBase = `${liveTlsBaseUrl}/api/v1`;
    const password = process.env.SEED_DEFAULT_PASSWORD || "DemoPass123!";

    const healthRes = await fetch(`${apiBase}/auth/healthz`);
    assert.equal(healthRes.status, 200);
    const healthJson = await healthRes.json();
    assert.equal(healthJson.status, "ok");

    const invalidRes = await fetch(`${apiBase}/auth/login`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        tenant_slug: "bistro-istanbul",
        email: "waiter@bistro.local",
        password: "wrong-password",
      }),
    });
    assert.equal(invalidRes.status, 401);
    const invalidJson = await invalidRes.json();
    assert.equal(typeof invalidJson.detail, "string");

    const seededAccounts = [
      { email: "waiter@bistro.local", role: "waiter", route: "/waiter" },
      { email: "chef@bistro.local", role: "chef", route: "/kds" },
      { email: "cashier@bistro.local", role: "cashier", route: "/cashier" },
      { email: "manager@bistro.local", role: "manager", route: "/manager" },
    ];

    for (const account of seededAccounts) {
      const loginRes = await fetch(`${apiBase}/auth/login`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          tenant_slug: "bistro-istanbul",
          email: account.email,
          password,
        }),
      });
      assert.equal(loginRes.status, 200);
      const loginJson = await loginRes.json();
      assert.ok(loginJson.access_token);
      assert.equal(loginJson.user.role, account.role);
      assert.equal(
        resolvePostLoginRedirect(loginJson.user.role),
        account.route,
      );

      const meRes = await fetch(`${apiBase}/auth/me`, {
        headers: { Authorization: `Bearer ${loginJson.access_token}` },
      });
      assert.equal(meRes.status, 200);
      const meJson = await meRes.json();
      assert.equal(meJson.email, account.email);

      const logoutRes = await fetch(`${apiBase}/auth/logout`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${loginJson.access_token}`,
        },
        body: JSON.stringify({ refresh_token: loginJson.refresh_token }),
      });
      assert.equal(logoutRes.status, 204);
    }
  },
);
