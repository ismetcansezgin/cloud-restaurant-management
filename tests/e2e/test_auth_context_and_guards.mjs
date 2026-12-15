import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import {
  authReducer,
  createInitialAuthState,
  evaluateProtectedRoute,
  hasAnyRole,
} from "../../frontend/src/lib/authState.ts";
import { STAFF_ROUTE_ROLES } from "../../frontend/src/lib/routeAccess.ts";

const __dirname = dirname(fileURLToPath(import.meta.url));
const repoRoot = resolve(__dirname, "../..");

function makeUser(role) {
  return {
    id: `user-${role}`,
    tenant_id: "tenant-1",
    tenant_slug: "bistro-istanbul",
    tenant_name: "Bistro Istanbul",
    full_name: `Test ${role}`,
    email: `${role}@bistro.local`,
    role,
    is_active: true,
  };
}

test("createInitialAuthState derives initializing vs unauthenticated from token presence", () => {
  const cachedWaiter = makeUser("waiter");
  assert.deepEqual(createInitialAuthState(cachedWaiter, true), {
    status: "initializing",
    user: cachedWaiter,
  });
  assert.deepEqual(createInitialAuthState(null, true), {
    status: "initializing",
    user: null,
  });
  assert.deepEqual(createInitialAuthState(cachedWaiter, false), {
    status: "unauthenticated",
    user: null,
  });
});

test("authReducer handles BOOTSTRAP_COMPLETE, LOGIN_SUCCESS, PROFILE_UPDATED, and LOGOUT", () => {
  const waiter = makeUser("waiter");
  const manager = makeUser("manager");
  let state = createInitialAuthState(null, true);

  state = authReducer(state, { type: "LOGIN_SUCCESS", user: waiter });
  assert.deepEqual(state, { status: "authenticated", user: waiter });

  state = authReducer(state, { type: "PROFILE_UPDATED", user: manager });
  assert.deepEqual(state, { status: "authenticated", user: manager });

  state = authReducer(state, { type: "LOGOUT" });
  assert.deepEqual(state, { status: "unauthenticated", user: null });

  state = authReducer(state, { type: "BOOTSTRAP_COMPLETE", user: waiter });
  assert.deepEqual(state, { status: "authenticated", user: waiter });

  state = authReducer(state, { type: "BOOTSTRAP_COMPLETE", user: null });
  assert.deepEqual(state, { status: "unauthenticated", user: null });
});

test("hasAnyRole checks user presence and role membership", () => {
  const chef = makeUser("chef");
  assert.equal(hasAnyRole(null, ["chef", "manager"]), false);
  assert.equal(hasAnyRole(chef, ["chef", "manager"]), true);
  assert.equal(hasAnyRole(chef, ["waiter", "cashier"]), false);
});

test("evaluateProtectedRoute returns loading, redirect_login, redirect_home, and allow across all 4 roles", () => {
  assert.deepEqual(
    evaluateProtectedRoute(
      { status: "initializing", user: null },
      STAFF_ROUTE_ROLES["/waiter"],
      "/waiter",
    ),
    { decision: "loading" },
  );

  assert.deepEqual(
    evaluateProtectedRoute(
      { status: "unauthenticated", user: null },
      STAFF_ROUTE_ROLES["/cashier"],
      "/cashier",
    ),
    { decision: "redirect_login", from: "/cashier" },
  );

  const chef = makeUser("chef");
  assert.deepEqual(
    evaluateProtectedRoute(
      { status: "authenticated", user: chef },
      STAFF_ROUTE_ROLES["/manager"],
      "/manager",
    ),
    {
      decision: "redirect_home",
      target: "/kds",
      notice: 'Redirected to /kds: role "chef" cannot access /manager.',
    },
  );
  assert.deepEqual(
    evaluateProtectedRoute(
      { status: "authenticated", user: chef },
      STAFF_ROUTE_ROLES["/kds"],
      "/kds",
    ),
    { decision: "allow" },
  );

  const waiter = makeUser("waiter");
  assert.deepEqual(
    evaluateProtectedRoute(
      { status: "authenticated", user: waiter },
      STAFF_ROUTE_ROLES["/waiter"],
      "/waiter",
    ),
    { decision: "allow" },
  );
  assert.deepEqual(
    evaluateProtectedRoute(
      { status: "authenticated", user: waiter },
      STAFF_ROUTE_ROLES["/cashier"],
      "/cashier",
    ),
    {
      decision: "redirect_home",
      target: "/waiter",
      notice: 'Redirected to /waiter: role "waiter" cannot access /cashier.',
    },
  );

  const cashier = makeUser("cashier");
  assert.deepEqual(
    evaluateProtectedRoute(
      { status: "authenticated", user: cashier },
      STAFF_ROUTE_ROLES["/cashier"],
      "/cashier",
    ),
    { decision: "allow" },
  );
  assert.deepEqual(
    evaluateProtectedRoute(
      { status: "authenticated", user: cashier },
      STAFF_ROUTE_ROLES["/kds"],
      "/kds",
    ),
    {
      decision: "redirect_home",
      target: "/cashier",
      notice: 'Redirected to /cashier: role "cashier" cannot access /kds.',
    },
  );

  const manager = makeUser("manager");
  for (const [route, roles] of Object.entries(STAFF_ROUTE_ROLES)) {
    assert.deepEqual(
      evaluateProtectedRoute(
        { status: "authenticated", user: manager },
        roles,
        route,
      ),
      { decision: "allow" },
    );
  }
});

test("AuthContext and ProtectedRoute expose and consume useAuth", () => {
  const authContextSource = readFileSync(
    resolve(repoRoot, "frontend/src/context/AuthContext.tsx"),
    "utf8",
  );
  assert.match(authContextSource, /export\s+const\s+AuthContext\b/);
  assert.match(authContextSource, /export\s+function\s+AuthProvider\b/);
  assert.match(authContextSource, /export\s+function\s+useAuth\b/);

  const protectedRouteSource = readFileSync(
    resolve(repoRoot, "frontend/src/components/ProtectedRoute.tsx"),
    "utf8",
  );
  assert.match(protectedRouteSource, /\buseAuth\b/);
  assert.match(protectedRouteSource, /\bevaluateProtectedRoute\b/);
});
