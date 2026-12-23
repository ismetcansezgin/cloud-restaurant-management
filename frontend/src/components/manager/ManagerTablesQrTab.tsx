import { useState } from "react";
import { TableStatusBadge } from "@/components/TableStatusBadge";
import { Badge, EmptyState, ErrorState, LoadingState } from "@/components/ui";
import type {
  CreateTableRequest,
  TableDto,
  UpdateTableRequest,
} from "@/types/api";

export interface ManagerTablesQrTabProps {
  tables: readonly TableDto[];
  isLoading: boolean;
  error: string | null;
  isQrLoading: boolean;
  onRetry: () => void;
  onCreateTable: (payload: CreateTableRequest) => Promise<boolean>;
  onUpdateTable: (
    tableId: string,
    payload: UpdateTableRequest,
  ) => Promise<boolean>;
  onOpenQr: (table: TableDto) => Promise<void>;
}

/**
 * Tab 2 — Tables & Printable QR Codes management (`FR-4`, `FR-5`, `FR-7`, `US-5`).
 */
export function ManagerTablesQrTab({
  tables,
  isLoading,
  error,
  isQrLoading,
  onRetry,
  onCreateTable,
  onUpdateTable,
  onOpenQr,
}: ManagerTablesQrTabProps) {
  const [tableNumber, setTableNumber] = useState("");
  const [tableName, setTableName] = useState("");
  const [capacity, setCapacity] = useState("4");
  const [isCreating, setIsCreating] = useState(false);
  const [createError, setCreateError] = useState<string | null>(null);

  const [editingTableId, setEditingTableId] = useState<string | null>(null);
  const [editName, setEditName] = useState("");
  const [editCapacity, setEditCapacity] = useState("4");
  const [isSavingEdit, setIsSavingEdit] = useState(false);

  const handleAddTable = async (event: React.FormEvent) => {
    event.preventDefault();
    const num = Number.parseInt(tableNumber, 10);
    const cap = Number.parseInt(capacity, 10);
    const name = tableName.trim();

    if (!Number.isFinite(num) || num <= 0) {
      setCreateError("Table number must be a positive integer.");
      return;
    }
    if (!name) {
      setCreateError("Table name is required.");
      return;
    }
    if (!Number.isFinite(cap) || cap <= 0) {
      setCreateError("Capacity must be at least 1.");
      return;
    }

    setCreateError(null);
    setIsCreating(true);
    try {
      const ok = await onCreateTable({
        table_number: num,
        name,
        capacity: cap,
      });
      if (ok) {
        setTableNumber("");
        setTableName("");
        setCapacity("4");
      }
    } finally {
      setIsCreating(false);
    }
  };

  const startEdit = (table: TableDto) => {
    setEditingTableId(table.id);
    setEditName(table.name);
    setEditCapacity(String(table.capacity));
  };

  const saveEdit = async (tableId: string) => {
    const trimmed = editName.trim();
    const cap = Number.parseInt(editCapacity, 10);
    if (!trimmed || !Number.isFinite(cap) || cap <= 0) return;

    setIsSavingEdit(true);
    try {
      const ok = await onUpdateTable(tableId, {
        name: trimmed,
        capacity: cap,
      });
      if (ok) {
        setEditingTableId(null);
      }
    } finally {
      setIsSavingEdit(false);
    }
  };

  if (isLoading && tables.length === 0) {
    return <LoadingState label="Loading dining tables..." />;
  }

  if (error && tables.length === 0) {
    return (
      <ErrorState
        title="Could not load dining tables"
        message={error}
        onRetry={onRetry}
      />
    );
  }

  return (
    <div className="space-y-5">
      {/* Add Table Form */}
      <form
        data-testid="manager-add-table-form"
        onSubmit={(e) => void handleAddTable(e)}
        className="space-y-3 rounded-xl border border-line-subtle bg-surface-muted/60 p-4"
      >
        <h3 className="text-sm font-bold text-ink-primary">Add New Table</h3>
        {createError && (
          <p className="text-xs font-semibold text-red-700 dark:text-red-300">
            {createError}
          </p>
        )}
        <div className="grid gap-3 sm:grid-cols-[120px_1fr_120px_auto] sm:items-end">
          <label className="space-y-1 text-xs">
            <span className="font-semibold text-ink-secondary">Number *</span>
            <input
              type="number"
              min="1"
              value={tableNumber}
              onChange={(e) => setTableNumber(e.target.value)}
              placeholder="12"
              className="w-full rounded-lg border border-line-subtle bg-surface-elevated px-3 py-2 font-mono text-xs text-ink-primary focus:border-brand-primary focus:outline-none"
            />
          </label>
          <label className="space-y-1 text-xs">
            <span className="font-semibold text-ink-secondary">
              Table Name *
            </span>
            <input
              type="text"
              value={tableName}
              onChange={(e) => setTableName(e.target.value)}
              placeholder="e.g. Terrace 12"
              className="w-full rounded-lg border border-line-subtle bg-surface-elevated px-3 py-2 text-xs text-ink-primary focus:border-brand-primary focus:outline-none"
            />
          </label>
          <label className="space-y-1 text-xs">
            <span className="font-semibold text-ink-secondary">Seats *</span>
            <input
              type="number"
              min="1"
              value={capacity}
              onChange={(e) => setCapacity(e.target.value)}
              className="w-full rounded-lg border border-line-subtle bg-surface-elevated px-3 py-2 font-mono text-xs text-ink-primary focus:border-brand-primary focus:outline-none"
            />
          </label>
          <button
            type="submit"
            disabled={isCreating}
            className="rounded-lg bg-brand-primary px-4 py-2 text-xs font-bold text-brand-contrast hover:opacity-95 disabled:opacity-60"
          >
            {isCreating ? "Adding..." : "+ Add Table"}
          </button>
        </div>
      </form>

      {/* Tables Grid */}
      {tables.length === 0 ? (
        <EmptyState
          title="No tables configured"
          description="Add your first dining table above to generate printable QR codes."
        />
      ) : (
        <div
          data-testid="manager-tables-grid"
          className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3"
        >
          {tables.map((table) => {
            const isEditing = editingTableId === table.id;

            return (
              <article
                key={table.id}
                data-table-id={table.id}
                className="flex flex-col justify-between gap-3 rounded-xl border border-line-subtle bg-surface-base p-4"
              >
                {isEditing ? (
                  <div className="space-y-2.5">
                    <div className="flex items-center justify-between">
                      <span className="inline-flex items-center rounded-md bg-brand-primary px-2 py-0.5 font-mono text-xs font-bold text-brand-contrast">
                        T{table.table_number}
                      </span>
                      <button
                        type="button"
                        onClick={() => setEditingTableId(null)}
                        className="text-xs font-semibold text-ink-secondary hover:text-ink-primary"
                      >
                        Cancel
                      </button>
                    </div>
                    <input
                      type="text"
                      value={editName}
                      onChange={(e) => setEditName(e.target.value)}
                      aria-label="Edit table name"
                      className="w-full rounded-lg border border-line-subtle bg-surface-elevated px-2.5 py-1.5 text-xs text-ink-primary"
                    />
                    <input
                      type="number"
                      min="1"
                      value={editCapacity}
                      onChange={(e) => setEditCapacity(e.target.value)}
                      aria-label="Edit table capacity"
                      className="w-full rounded-lg border border-line-subtle bg-surface-elevated px-2.5 py-1.5 font-mono text-xs text-ink-primary"
                    />
                    <button
                      type="button"
                      disabled={isSavingEdit}
                      onClick={() => void saveEdit(table.id)}
                      className="w-full rounded-lg bg-emerald-600 px-3 py-1.5 text-xs font-bold text-white hover:bg-emerald-700 disabled:opacity-60"
                    >
                      {isSavingEdit ? "Saving..." : "Save Table"}
                    </button>
                  </div>
                ) : (
                  <>
                    <div className="space-y-2">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex items-center gap-2">
                          <span className="inline-flex items-center rounded-md bg-brand-primary px-2 py-0.5 font-mono text-xs font-bold text-brand-contrast">
                            T{table.table_number}
                          </span>
                          <h3 className="text-sm font-bold text-ink-primary">
                            {table.name}
                          </h3>
                        </div>
                        <Badge variant="neutral" size="sm">
                          QR v{table.qr_version}
                        </Badge>
                      </div>

                      <div className="flex flex-wrap items-center gap-2">
                        <TableStatusBadge status={table.status} />
                        <span className="text-xs text-ink-secondary">
                          {table.capacity} seats
                        </span>
                      </div>
                    </div>

                    <div className="flex flex-wrap items-center gap-2 border-t border-line-subtle pt-3">
                      <button
                        type="button"
                        disabled={isQrLoading}
                        onClick={() => void onOpenQr(table)}
                        className="flex-1 rounded-lg bg-brand-primary px-3 py-1.5 text-xs font-bold text-brand-contrast hover:opacity-95 disabled:opacity-60"
                      >
                        View / Print QR
                      </button>
                      <button
                        type="button"
                        onClick={() => startEdit(table)}
                        className="rounded-lg border border-line-subtle bg-surface-elevated px-3 py-1.5 text-xs font-semibold text-ink-primary hover:bg-surface-muted"
                      >
                        Rename
                      </button>
                    </div>
                  </>
                )}
              </article>
            );
          })}
        </div>
      )}
    </div>
  );
}
