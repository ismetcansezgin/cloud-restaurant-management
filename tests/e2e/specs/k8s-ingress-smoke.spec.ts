import {
  E2E_K8S_INGRESS_ENABLED,
  E2E_K8S_INGRESS_HEALTH_PATHS,
  E2E_SECURITY_HEADERS,
  expect,
  test,
  type StaffRole,
} from "../fixtures/index.js";

test("frontend root, /login, and /qr/demo-token load via Ingress SPA fallback with valid /assets/* bundles and zero uncaught errors", async ({
  page,
}) => {
  const pageErrors: string[] = [];
  const assetResponses: { url: string; status: number }[] = [];

  page.on("pageerror", (error) => {
    pageErrors.push(error.message);
  });
  page.on("response", (response) => {
    const url = response.url();
    if (url.includes("/assets/")) {
      assetResponses.push({ url, status: response.status() });
    }
  });

  const rootRes = await page.goto("/");
  expect(rootRes?.status()).toBe(200);
  const rootMetrics = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth,
    innerWidth: window.innerWidth,
  }));
  expect(rootMetrics.scrollWidth).toBeLessThanOrEqual(rootMetrics.innerWidth);

  const loginRes = await page.goto("/login");
  expect(loginRes?.status()).toBe(200);
  await expect(
    page.getByRole("heading", { name: "Staff Sign-In" }),
  ).toBeVisible();
  await expect(page.locator("#tenant-preset")).toBeVisible();
  const loginMetrics = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth,
    innerWidth: window.innerWidth,
  }));
  expect(loginMetrics.scrollWidth).toBeLessThanOrEqual(loginMetrics.innerWidth);

  const qrRes = await page.goto("/qr/demo-token");
  expect(qrRes?.status()).toBe(200);
  await expect(page.locator('[role="tablist"]')).toBeVisible();
  await expect(page.locator('[role="list"] article').first()).toBeVisible();
  const qrMetrics = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth,
    innerWidth: window.innerWidth,
  }));
  expect(qrMetrics.scrollWidth).toBeLessThanOrEqual(qrMetrics.innerWidth);

  expect(pageErrors).toEqual([]);
  expect(assetResponses.length).toBeGreaterThan(0);
  expect(assetResponses.some((entry) => entry.status === 200)).toBe(true);
  expect(assetResponses.filter((entry) => entry.status >= 400)).toEqual([]);
});

test("unauthenticated deep links to staff portals return HTTP 200 SPA fallback and redirect cleanly to /login", async ({
  page,
}) => {
  for (const route of ["/waiter", "/kds", "/cashier", "/manager"]) {
    const res = await page.goto(route);
    expect(res?.status()).toBe(200);
    await expect(page).toHaveURL(/\/login$/);
    await expect(page.locator("form")).toBeVisible();
  }
});

test("missing /assets/* chunk returns 404 instead of SPA fallback index.html", async ({
  request,
}) => {
  const response = await request.get("/assets/non-existent-k8s-smoke.js");
  expect(response.status()).toBe(404);
});

test("live K8s Ingress serves /healthz, /readyz, security headers, and backend health routes", async ({
  request,
  baseURL,
}) => {
  test.skip(
    !E2E_K8S_INGRESS_ENABLED,
    "Set E2E_K8S_INGRESS=true or E2E_K8S_INGRESS_URL to probe live Kubernetes Ingress",
  );

  const healthRes = await request.get("/healthz");
  expect(healthRes.status()).toBe(200);
  const healthJson = (await healthRes.json()) as { status?: string };
  expect(healthJson.status).toBe("ok");

  const readyRes = await request.get("/readyz");
  expect(readyRes.status()).toBe(200);
  const readyJson = (await readyRes.json()) as {
    status?: string;
    service?: string;
    checks?: { bundle?: boolean };
  };
  expect(readyJson.status).toBe("ok");
  if (readyJson.service === "frontend") {
    expect(readyJson.checks?.bundle).toBe(true);
  }

  const rootRes = await request.get("/");
  expect(rootRes.status()).toBe(200);
  const headers = rootRes.headers();
  expect(headers["x-content-type-options"]?.toLowerCase()).toBe(
    E2E_SECURITY_HEADERS.contentTypeOptions,
  );
  expect(headers["x-frame-options"]?.toUpperCase()).toBe(
    E2E_SECURITY_HEADERS.frameOptions,
  );
  expect(headers["referrer-policy"]?.toLowerCase()).toBe(
    E2E_SECURITY_HEADERS.referrerPolicy,
  );
  if (baseURL?.startsWith("https://")) {
    expect(headers["strict-transport-security"]).toBeTruthy();
  }

  for (const healthPath of E2E_K8S_INGRESS_HEALTH_PATHS) {
    const res = await request.get(healthPath);
    expect(res.status(), `Expected 200 OK for ${healthPath}`).toBe(200);
  }
});

test("live K8s Ingress authenticates all 4 staff roles and loads each portal without runtime errors", async ({
  openRolePage,
}) => {
  test.skip(
    !E2E_K8S_INGRESS_ENABLED,
    "Set E2E_K8S_INGRESS=true or E2E_K8S_INGRESS_URL to verify live multi-role Ingress portals",
  );

  const roles: StaffRole[] = ["waiter", "chef", "cashier", "manager"];
  for (const role of roles) {
    const handle = await openRolePage(role);
    const pageErrors: string[] = [];
    handle.page.on("pageerror", (error) => {
      pageErrors.push(error.message);
    });

    await expect(handle.page).toHaveURL(
      new RegExp(`${handle.session.account.homeRoute}$`),
    );
    await expect(
      handle.page.locator(`[data-role-shell="${role}"]`),
    ).toBeVisible();
    await expect(
      handle.page
        .locator("main")
        .getByText(`Signed in as ${handle.session.user.full_name} (${role})`),
    ).toBeVisible();
    expect(pageErrors).toEqual([]);
  }
});
