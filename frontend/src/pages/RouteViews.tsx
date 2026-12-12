import { useMemo, useState } from "react";
import { useParams } from "react-router-dom";
import { TableStatusBadge } from "@/components/TableStatusBadge";
import { Badge, EmptyState } from "@/components/ui";
import { TablePlanGrid } from "@/components/waiter";
import { useAuth } from "@/context/AuthContext";
import { ENV } from "@/lib/env";
import {
  PREVIEW_TABLES,
  type TablePlanItem,
} from "@/lib/tablePlan";
import type { TableStatus } from "@/types/api";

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
  const [tables, setTables] = useState<TablePlanItem[]>(() => [
    ...PREVIEW_TABLES,
  ]);
  const [selectedTableId, setSelectedTableId] = useState<string | null>(
    PREVIEW_TABLES[4]?.id ?? null,
  );
  const [hasPreviewEdits, setHasPreviewEdits] = useState(false);

  const selectedTable = useMemo(
    () => tables.find((table) => table.id === selectedTableId) ?? null,
    [tables, selectedTableId],
  );

  const handleQuickStatusChange = (
    table: TablePlanItem,
    nextStatus: TableStatus,
  ) => {
    setTables((prev) =>
      prev.map((item) =>
        item.id === table.id
          ? {
              ...item,
              status: nextStatus,
              updated_at: new Date().toISOString(),
            }
          : item,
      ),
    );
    setSelectedTableId(table.id);
    setHasPreviewEdits(true);
  };

  const handleResetPreview = () => {
    setTables([...PREVIEW_TABLES]);
    setHasPreviewEdits(false);
  };

  return (
    <PortalShellCard
      title="Waiter Tablet Floor Plan"
      route="/waiter"
      roles="waiter, manager"
      requirements="US-1, FR-1, FR-5, NFR-7, NFR-8"
      description="Live color-coded table grid (Green Empty, Blue Occupied, Yellow Awaiting Order) ready for API & WebSocket binding."
    >
      <div className="space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-line-subtle bg-surface-muted/70 px-4 py-3 text-xs">
          {selectedTable ? (
            <div className="flex flex-wrap items-center gap-2.5 text-ink-secondary">
              <span className="font-semibold text-ink-primary">
                Selected: {selectedTable.name} (#{selectedTable.table_number})
              </span>
              <TableStatusBadge status={selectedTable.status} />
              <span>· {selectedTable.capacity} seats</span>
              <span className="hidden sm:inline">
                · Ready for Day 15 GET /api/v1/tables &amp; WS sync
              </span>
            </div>
          ) : (
            <span className="text-ink-secondary">
              Tap a table card to inspect its live floor status and prepare an
              order.
            </span>
          )}

          {hasPreviewEdits && (
            <button
              type="button"
              onClick={handleResetPreview}
              className="rounded-md border border-line-subtle bg-surface-elevated px-2.5 py-1 text-xs font-semibold text-ink-primary hover:bg-surface-muted"
            >
              Reset Preview
            </button>
          )}
        </div>

        <TablePlanGrid
          tables={tables}
          selectedTableId={selectedTableId}
          onSelectTable={(table) => setSelectedTableId(table.id)}
          onQuickStatusChange={handleQuickStatusChange}
        />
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
