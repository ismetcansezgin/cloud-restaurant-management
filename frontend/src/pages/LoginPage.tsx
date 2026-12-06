import { useRef, useState, type FormEvent } from "react";
import { Navigate, useNavigate } from "react-router-dom";
import {
  TENANT_PRESETS,
  formatLoginError,
  getAuthenticatedUser,
  getRoleHomeRoute,
  loginStaff,
  normalizeTenantSlug,
  validateLoginForm,
  type LoginFieldErrors,
} from "@/lib/auth";
import { ENV } from "@/lib/env";

type TenantSelection = (typeof TENANT_PRESETS)[number]["slug"] | "custom";

const ROLE_ROUTE_BADGES = [
  { role: "Waiter", route: "/waiter" },
  { role: "Chef", route: "/kds" },
  { role: "Cashier", route: "/cashier" },
  { role: "Manager", route: "/manager" },
] as const;

/**
 * Staff authentication screen (`FR-8`, `NFR-4`) with tenant selector,
 * inline validation/server error feedback, and role-based redirect.
 */
export function LoginPage() {
  const navigate = useNavigate();
  const existingUser = getAuthenticatedUser();

  const [selectedPreset, setSelectedPreset] = useState<TenantSelection>(
    TENANT_PRESETS[0].slug,
  );
  const [customSlug, setCustomSlug] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [fieldErrors, setFieldErrors] = useState<LoginFieldErrors>({});
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [isSubmitting, setIsSubmitting] = useState(false);

  const customSlugRef = useRef<HTMLInputElement>(null);
  const emailRef = useRef<HTMLInputElement>(null);
  const passwordRef = useRef<HTMLInputElement>(null);

  if (existingUser) {
    return <Navigate to={getRoleHomeRoute(existingUser.role)} replace />;
  }

  const activeTenantSlug =
    selectedPreset === "custom" ? customSlug : selectedPreset;

  const clearFieldError = (field: keyof LoginFieldErrors) => {
    setFieldErrors((prev) =>
      prev[field] ? { ...prev, [field]: undefined } : prev,
    );
  };

  const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setSubmitError(null);

    const validationErrors = validateLoginForm({
      tenant_slug: activeTenantSlug,
      email,
      password,
    });

    if (
      validationErrors.tenant_slug ||
      validationErrors.email ||
      validationErrors.password
    ) {
      setFieldErrors(validationErrors);
      if (validationErrors.tenant_slug) {
        customSlugRef.current?.focus();
      } else if (validationErrors.email) {
        emailRef.current?.focus();
      } else {
        passwordRef.current?.focus();
      }
      return;
    }

    setFieldErrors({});
    setIsSubmitting(true);

    try {
      const response = await loginStaff({
        tenant_slug: activeTenantSlug,
        email,
        password,
      });
      navigate(getRoleHomeRoute(response.user.role), { replace: true });
    } catch (error: unknown) {
      setSubmitError(formatLoginError(error));
    } finally {
      setIsSubmitting(false);
    }
  };

  return (
    <section className="mx-auto max-w-md py-4 sm:py-8">
      <div className="rounded-xl border border-line-subtle bg-surface-elevated p-6 shadow-sm sm:p-8">
        <div className="border-b border-line-subtle pb-4">
          <p className="text-xs font-semibold uppercase tracking-wider text-brand-primary">
            /login · FR-8 · NFR-4
          </p>
          <h1 className="mt-1 text-2xl font-bold tracking-tight">
            Staff Sign-In
          </h1>
          <p className="mt-1 text-sm text-ink-secondary">
            Select your restaurant and sign in with your staff credentials.
          </p>
        </div>

        {submitError && (
          <div
            role="alert"
            className="mt-5 rounded-lg border border-red-300 bg-red-50 px-4 py-3 text-sm font-medium text-red-900 dark:border-red-700/80 dark:bg-red-950/60 dark:text-red-200"
          >
            {submitError}
          </div>
        )}

        <form noValidate onSubmit={handleSubmit} className="mt-5 space-y-4">
          <div>
            <label
              htmlFor="tenant-preset"
              className="block text-sm font-medium text-ink-primary"
            >
              Restaurant
            </label>
            <select
              id="tenant-preset"
              value={selectedPreset}
              onChange={(e) => {
                setSelectedPreset(e.target.value as TenantSelection);
                clearFieldError("tenant_slug");
                setSubmitError(null);
              }}
              className="mt-1.5 w-full rounded-lg border border-line-subtle bg-surface-base px-3 py-2 text-sm text-ink-primary focus:border-brand-primary focus:outline-none focus:ring-2 focus:ring-brand-primary/25"
            >
              {TENANT_PRESETS.map((tenant) => (
                <option key={tenant.slug} value={tenant.slug}>
                  {tenant.name} ({tenant.slug})
                </option>
              ))}
              <option value="custom">Other restaurant code...</option>
            </select>

            {selectedPreset === "custom" ? (
              <div className="mt-2.5">
                <label
                  htmlFor="tenant-slug"
                  className="block text-xs font-medium text-ink-secondary"
                >
                  Restaurant Code (Slug)
                </label>
                <input
                  ref={customSlugRef}
                  id="tenant-slug"
                  name="tenant_slug"
                  type="text"
                  autoComplete="organization"
                  placeholder="e.g. my-restaurant"
                  value={customSlug}
                  onChange={(e) => {
                    setCustomSlug(e.target.value);
                    clearFieldError("tenant_slug");
                  }}
                  aria-invalid={Boolean(fieldErrors.tenant_slug)}
                  aria-describedby={
                    fieldErrors.tenant_slug ? "tenant-slug-error" : undefined
                  }
                  className="mt-1 w-full rounded-lg border border-line-subtle bg-surface-base px-3 py-2 text-sm text-ink-primary placeholder:text-ink-secondary/70 focus:border-brand-primary focus:outline-none focus:ring-2 focus:ring-brand-primary/25"
                />
                {fieldErrors.tenant_slug && (
                  <p
                    id="tenant-slug-error"
                    className="mt-1 text-xs font-medium text-red-600 dark:text-red-400"
                  >
                    {fieldErrors.tenant_slug}
                  </p>
                )}
              </div>
            ) : (
              <p className="mt-1.5 text-xs text-ink-secondary">
                Active slug:{" "}
                <code className="font-mono text-ink-primary">
                  {normalizeTenantSlug(selectedPreset)}
                </code>
              </p>
            )}
          </div>

          <div>
            <label
              htmlFor="email"
              className="block text-sm font-medium text-ink-primary"
            >
              Email
            </label>
            <input
              ref={emailRef}
              id="email"
              name="email"
              type="email"
              autoComplete="username"
              placeholder="staff@bistro.local"
              value={email}
              onChange={(e) => {
                setEmail(e.target.value);
                clearFieldError("email");
              }}
              aria-invalid={Boolean(fieldErrors.email)}
              aria-describedby={fieldErrors.email ? "email-error" : undefined}
              className="mt-1.5 w-full rounded-lg border border-line-subtle bg-surface-base px-3 py-2 text-sm text-ink-primary placeholder:text-ink-secondary/70 focus:border-brand-primary focus:outline-none focus:ring-2 focus:ring-brand-primary/25"
            />
            {fieldErrors.email && (
              <p
                id="email-error"
                className="mt-1 text-xs font-medium text-red-600 dark:text-red-400"
              >
                {fieldErrors.email}
              </p>
            )}
          </div>

          <div>
            <label
              htmlFor="password"
              className="block text-sm font-medium text-ink-primary"
            >
              Password
            </label>
            <div className="relative mt-1.5">
              <input
                ref={passwordRef}
                id="password"
                name="password"
                type={showPassword ? "text" : "password"}
                autoComplete="current-password"
                placeholder="Enter your password"
                value={password}
                onChange={(e) => {
                  setPassword(e.target.value);
                  clearFieldError("password");
                }}
                aria-invalid={Boolean(fieldErrors.password)}
                aria-describedby={
                  fieldErrors.password ? "password-error" : undefined
                }
                className="w-full rounded-lg border border-line-subtle bg-surface-base py-2 pl-3 pr-16 text-sm text-ink-primary placeholder:text-ink-secondary/70 focus:border-brand-primary focus:outline-none focus:ring-2 focus:ring-brand-primary/25"
              />
              <button
                type="button"
                onClick={() => setShowPassword((prev) => !prev)}
                aria-label={showPassword ? "Hide password" : "Show password"}
                className="absolute inset-y-1 right-1 rounded-md px-2.5 text-xs font-medium text-ink-secondary hover:bg-surface-muted hover:text-ink-primary"
              >
                {showPassword ? "Hide" : "Show"}
              </button>
            </div>
            {fieldErrors.password && (
              <p
                id="password-error"
                className="mt-1 text-xs font-medium text-red-600 dark:text-red-400"
              >
                {fieldErrors.password}
              </p>
            )}
          </div>

          <button
            type="submit"
            disabled={isSubmitting}
            className="w-full rounded-lg bg-brand-primary px-4 py-2.5 text-sm font-semibold text-brand-contrast transition-opacity hover:opacity-95 disabled:cursor-not-allowed disabled:opacity-60"
          >
            {isSubmitting ? "Signing in..." : "Sign In"}
          </button>
        </form>

        <div className="mt-6 border-t border-line-subtle pt-4">
          <p className="text-xs font-medium text-ink-secondary">
            Role Landing Redirects
          </p>
          <div className="mt-2 grid grid-cols-2 gap-1.5 text-xs">
            {ROLE_ROUTE_BADGES.map((item) => (
              <div
                key={item.role}
                className="flex items-center justify-between rounded-md border border-line-subtle bg-surface-muted px-2.5 py-1.5"
              >
                <span className="font-medium text-ink-primary">
                  {item.role}
                </span>
                <code className="font-mono text-ink-secondary">
                  {item.route}
                </code>
              </div>
            ))}
          </div>
          <p className="mt-3 text-[11px] text-ink-secondary">
            Endpoint:{" "}
            <code className="font-mono text-ink-primary">
              {ENV.apiBaseUrl}/auth/login
            </code>
          </p>
        </div>
      </div>
    </section>
  );
}
