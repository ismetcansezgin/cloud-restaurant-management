import { useParams } from "react-router-dom";
import { TableStatusBadge } from "@/components/TableStatusBadge";
import { Badge, EmptyState, TableGridSkeleton } from "@/components/ui";
import { useAuth } from "@/context/AuthContext";
import { ENV } from "@/lib/env";

interface PortalShellCardProps {
  title: string;
  route: string;
  roles: string;
  requirements: string;
  description: string;
  showSession?: boolean;
  children?: React.ReactNode;
}

function PortalShellCard({
  title,
  route,
  roles,
  requirements,
  description,
  showSession = true,
  children,
}: PortalShellCardProps) {
  const { user } = useAuth();
  const currentUser = showSession ? user : null;

  return (
    <section className="rounded-xl border border-line-subtle bg-surface-elevated p-6 shadow-sm">
      <div className="flex flex-wrap items-start justify-between gap-4 border-b border-line-subtle pb-4">
        <div>
          <p className="text-xs font-semibold uppercase tracking-wider text-brand-primary">
            {route}
          </p>
          <h1 className="mt-1 text-2xl font-bold tracking-tight">{title}</h1>
          <p className="mt-1 text-sm text-ink-secondary">{description}</p>
        </div>
        <div className="flex flex-wrap items-center gap-2 sm:justify-end">
          <Badge variant="neutral" size="sm">
            Roles: {roles}
          </Badge>
          <Badge variant="brand" size="sm">
            {requirements}
          </Badge>
        </div>
      </div>

      {currentUser && (
        <div className="mt-4 rounded-lg border border-line-subtle bg-surface-muted px-4 py-2.5 text-xs text-ink-secondary">
          Signed in as{" "}
          <strong className="text-ink-primary">{currentUser.full_name}</strong>{" "}
          ({currentUser.role}) — {currentUser.tenant_name}
        </div>
      )}

      <div className="mt-5">{children}</div>
    </section>
  );
}

export function WaiterView() {
  return (
    <PortalShellCard
      title="Waiter Tablet Floor Plan"
      route="/waiter"
      roles="waiter, manager"
      requirements="US-1, FR-1, FR-5, NFR-7, NFR-8"
      description="Live color-coded table grid and idempotent order entry drawer."
    >
      <div className="space-y-4">
        <div className="flex flex-wrap items-center gap-3">
          <TableStatusBadge status="empty" />
          <TableStatusBadge status="occupied" />
          <TableStatusBadge status="awaiting_order" />
        </div>
        <TableGridSkeleton count={4} />
      </div>
    </PortalShellCard>
  );
}

export function KdsView() {
  return (
    <PortalShellCard
      title="Kitchen Display System (KDS)"
      route="/kds"
      roles="chef, manager"
      requirements="US-2, FR-3, NFR-1"
      description="Real-time FIFO ticket queue subscribed to WSS /ws channel tenant:{id}:kds."
    >
      <div className="rounded-lg border border-dashed border-line-subtle bg-surface-muted p-4 text-sm text-ink-secondary">
        WebSocket endpoint:{" "}
        <code className="font-mono text-ink-primary">{ENV.wsUrl}</code>
      </div>
    </PortalShellCard>
  );
}

export function QrOrderView() {
  const { token } = useParams<{ token: string }>();

  return (
    <PortalShellCard
      title="Customer QR Self-Ordering"
      route="/qr/:token"
      roles="Anonymous Customer (Signed Table QR)"
      requirements="US-3, FR-4, NFR-12"
      description="Zero-login mobile-first ordering menu scoped to signed table token."
      showSession={false}
    >
      <div className="rounded-lg border border-dashed border-line-subtle bg-surface-muted p-4 text-sm text-ink-secondary">
        Active table token param:{" "}
        <code className="font-mono text-ink-primary">{token ?? "none"}</code>
      </div>
    </PortalShellCard>
  );
}

export function CashierView() {
  return (
    <PortalShellCard
      title="Cashier Billing & Checkout"
      route="/cashier"
      roles="cashier, manager (close: cashier only)"
      requirements="US-4, FR-2, Scenario 2"
      description="Digital check preview, unready-order guard, and atomic Close Bill workflow."
    >
      <div className="flex flex-wrap items-center gap-3">
        <TableStatusBadge status="occupied" />
        <TableStatusBadge status="empty" />
      </div>
    </PortalShellCard>
  );
}

export function ManagerView() {
  return (
    <PortalShellCard
      title="Restaurant Manager Portal"
      route="/manager"
      roles="manager"
      requirements="US-5, FR-7, FR-9, NFR-11"
      description="Menu & stock management, rotatable table QR codes, revenue reports, and audit logs."
    >
      <EmptyState
        title="Manager modules scheduled for Phase 3"
        description="Ready for Menu/Stock CRUD, printable table QR codes, and Revenue & Audit Log views."
      />
    </PortalShellCard>
  );
}
