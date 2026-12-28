import { useCallback, useEffect, useRef, useState } from "react";
import { useToast } from "@/components/ui";
import { useAuth } from "@/context/AuthContext";
import { useRealtime } from "@/context/RealtimeContext";
import { ApiClientError } from "@/lib/apiClient";
import { auditApi, billingApi, menuApi, tablesApi } from "@/lib/apiEndpoints";
import {
  PREVIEW_AUDIT_LOGS,
  PREVIEW_MANAGER_MENU,
  PREVIEW_MANAGER_TABLES,
  PREVIEW_REVENUE_REPORT,
  applyStockUpdateToMenu,
  applyTableStatusToManagerTables,
  buildAuditLogsCsv,
  buildPreviewTableQrToken,
  getDefaultReportDateRange,
  upsertMenuItem,
  upsertTableDto,
  validateReportDateRange,
  type ManagerTabId,
} from "@/lib/managerDashboard";
import type {
  AuditLogEntry,
  CreateMenuItemRequest,
  CreateTableRequest,
  MenuItemDto,
  RevenueReportResponse,
  StockUpdatedEvent,
  TableDto,
  TableQrTokenResponse,
  TableStatusChangedEvent,
  UpdateMenuItemRequest,
  UpdateTableRequest,
} from "@/types/api";

export type ManagerDashboardMode = "live" | "preview";

export interface UseManagerDashboardResult {
  mode: ManagerDashboardMode;
  activeTab: ManagerTabId;
  lastSyncedAt: string | null;
  lastStockEventAt: string | null;
  setActiveTab: (tab: ManagerTabId) => void;
  enterPreviewMode: () => void;
  exitPreviewMode: () => void;
  refreshActiveTab: () => Promise<void>;

  // Tab 1: Menu & Stock
  menuItems: MenuItemDto[];
  isMenuLoading: boolean;
  menuError: string | null;
  updatingMenuIds: ReadonlySet<string>;
  refreshMenu: (options?: { silent?: boolean }) => Promise<void>;
  createMenuItem: (payload: CreateMenuItemRequest) => Promise<boolean>;
  updateMenuItem: (
    itemId: string,
    payload: UpdateMenuItemRequest,
  ) => Promise<boolean>;
  toggleMenuAvailability: (item: MenuItemDto) => Promise<void>;
  updateMenuStock: (
    item: MenuItemDto,
    stockQty: number,
    reason?: string,
  ) => Promise<boolean>;

  // Tab 2: Tables & QR Codes
  tables: TableDto[];
  isTablesLoading: boolean;
  tablesError: string | null;
  activeQrToken: TableQrTokenResponse | null;
  isQrLoading: boolean;
  isQrRotating: boolean;
  refreshTables: (options?: { silent?: boolean }) => Promise<void>;
  createTable: (payload: CreateTableRequest) => Promise<boolean>;
  updateTable: (
    tableId: string,
    payload: UpdateTableRequest,
  ) => Promise<boolean>;
  openTableQr: (table: TableDto) => Promise<void>;
  rotateActiveTableQr: () => Promise<void>;
  closeQrModal: () => void;

  // Tab 3: Revenue & Audit
  reportFrom: string;
  reportTo: string;
  dateRangeError: string | null;
  revenueReport: RevenueReportResponse | null;
  isReportLoading: boolean;
  reportError: string | null;
  auditActionFilter: string;
  auditLogs: AuditLogEntry[];
  auditTotal: number;
  isAuditLoading: boolean;
  isExportingCsv: boolean;
  auditError: string | null;
  setReportFrom: (value: string) => void;
  setReportTo: (value: string) => void;
  setAuditActionFilter: (action: string) => void;
  applyDatePreset: (days: number) => void;
  refreshReportsAndAudit: (overrides?: {
    from?: string;
    to?: string;
    action?: string;
  }) => Promise<void>;
  exportAuditCsv: () => Promise<void>;
}

function formatErrorMessage(error: unknown, fallback: string): string {
  if (error instanceof ApiClientError && error.detail) {
    return error.detail;
  }
  if (error instanceof Error && error.message) {
    return error.message;
  }
  return fallback;
}

/**
 * Live Restaurant Manager Portal controller (`FR-7`, `FR-9`, `US-5`, `NFR-11`):
 * coordinates Menu & Stock CRUD with live `stock_updated` WebSocket deductions,
 * Table CRUD + rotatable QR codes, Revenue Reports, and Audit Log viewer + CSV export.
 */
export function useManagerDashboard(): UseManagerDashboardResult {
  const { isAuthenticated } = useAuth();
  const realtime = useRealtime();
  const { showToast } = useToast();

  const defaultRange = getDefaultReportDateRange();

  const [mode, setMode] = useState<ManagerDashboardMode>("live");
  const [activeTab, setActiveTab] = useState<ManagerTabId>("menu");
  const [lastSyncedAt, setLastSyncedAt] = useState<string | null>(null);
  const [lastStockEventAt, setLastStockEventAt] = useState<string | null>(null);

  // Tab 1: Menu & Stock
  const [menuItems, setMenuItems] = useState<MenuItemDto[]>([]);
  const [isMenuLoading, setIsMenuLoading] = useState(true);
  const [menuError, setMenuError] = useState<string | null>(null);
  const [updatingMenuIds, setUpdatingMenuIds] = useState<ReadonlySet<string>>(
    () => new Set(),
  );

  // Tab 2: Tables & QR
  const [tables, setTables] = useState<TableDto[]>([]);
  const [isTablesLoading, setIsTablesLoading] = useState(false);
  const [tablesError, setTablesError] = useState<string | null>(null);
  const [activeQrToken, setActiveQrToken] =
    useState<TableQrTokenResponse | null>(null);
  const [isQrLoading, setIsQrLoading] = useState(false);
  const [isQrRotating, setIsQrRotating] = useState(false);

  // Tab 3: Revenue & Audit
  const [reportFrom, setReportFrom] = useState(defaultRange.from);
  const [reportTo, setReportTo] = useState(defaultRange.to);
  const [dateRangeError, setDateRangeError] = useState<string | null>(null);
  const [revenueReport, setRevenueReport] =
    useState<RevenueReportResponse | null>(null);
  const [isReportLoading, setIsReportLoading] = useState(false);
  const [reportError, setReportError] = useState<string | null>(null);
  const [auditActionFilter, setAuditActionFilter] = useState("");
  const [auditLogs, setAuditLogs] = useState<AuditLogEntry[]>([]);
  const [auditTotal, setAuditTotal] = useState(0);
  const [isAuditLoading, setIsAuditLoading] = useState(false);
  const [isExportingCsv, setIsExportingCsv] = useState(false);
  const [auditError, setAuditError] = useState<string | null>(null);

  const mountedRef = useRef(true);
  const modeRef = useRef<ManagerDashboardMode>(mode);
  modeRef.current = mode;
  const updatingIdsRef = useRef<Set<string>>(new Set());
  const hasLoadedMenuRef = useRef(false);
  const hasLoadedTablesRef = useRef(false);
  const hasLoadedReportsRef = useRef(false);
  const previewIdCounterRef = useRef(1);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const addUpdatingMenuId = useCallback((id: string) => {
    updatingIdsRef.current.add(id);
    setUpdatingMenuIds(new Set(updatingIdsRef.current));
  }, []);

  const removeUpdatingMenuId = useCallback((id: string) => {
    updatingIdsRef.current.delete(id);
    if (mountedRef.current) {
      setUpdatingMenuIds(new Set(updatingIdsRef.current));
    }
  }, []);

  // --- Tab 1: Menu & Stock ---

  const refreshMenu = useCallback(
    async (options: { silent?: boolean } = {}) => {
      if (modeRef.current === "preview") {
        setMenuItems((prev) =>
          prev.length > 0 ? prev : [...PREVIEW_MANAGER_MENU],
        );
        setMenuError(null);
        setIsMenuLoading(false);
        return;
      }
      if (!isAuthenticated) return;
      if (!options.silent && !hasLoadedMenuRef.current) {
        setIsMenuLoading(true);
      }

      try {
        const res = await menuApi.list();
        if (!mountedRef.current || modeRef.current !== "live") return;
        hasLoadedMenuRef.current = true;
        setMenuItems(res.items);
        setMenuError(null);
        setLastSyncedAt(new Date().toISOString());
      } catch (err: unknown) {
        if (!mountedRef.current || modeRef.current !== "live") return;
        setMenuError(formatErrorMessage(err, "Unable to load menu items."));
      } finally {
        if (mountedRef.current) {
          setIsMenuLoading(false);
        }
      }
    },
    [isAuthenticated],
  );

  const createMenuItem = useCallback(
    async (payload: CreateMenuItemRequest): Promise<boolean> => {
      if (modeRef.current === "preview") {
        const seq = previewIdCounterRef.current++;
        const item: MenuItemDto = {
          id: `preview-menu-${String(seq).padStart(4, "0")}`,
          name: payload.name,
          category: payload.category,
          description: payload.description ?? null,
          price: Number.parseFloat(payload.price).toFixed(2),
          currency: "TRY",
          stock_qty: payload.stock_qty,
          is_available: payload.is_available ?? true,
          is_sold_out: payload.stock_qty <= 0 || payload.is_available === false,
          updated_at: new Date().toISOString(),
        };
        setMenuItems((prev) => upsertMenuItem(prev, item));
        showToast({ title: `${item.name} added to menu`, variant: "success" });
        return true;
      }

      try {
        const created = await menuApi.create(payload);
        if (!mountedRef.current) return true;
        setMenuItems((prev) => upsertMenuItem(prev, created));
        setLastSyncedAt(new Date().toISOString());
        showToast({
          title: `${created.name} added to menu`,
          description: "Visible immediately to Waiter and Customer QR views.",
          variant: "success",
        });
        return true;
      } catch (err: unknown) {
        showToast({
          title: "Could not add menu item",
          description: formatErrorMessage(err, "Failed to create menu item."),
          variant: "error",
        });
        return false;
      }
    },
    [showToast],
  );

  const updateMenuItem = useCallback(
    async (
      itemId: string,
      payload: UpdateMenuItemRequest,
    ): Promise<boolean> => {
      addUpdatingMenuId(itemId);
      try {
        if (modeRef.current === "preview") {
          setMenuItems((prev) => {
            const target = prev.find((i) => i.id === itemId);
            if (!target) return prev;
            const isAvailable = payload.is_available ?? target.is_available;
            const updated: MenuItemDto = {
              ...target,
              ...payload,
              price:
                payload.price !== undefined
                  ? Number.parseFloat(payload.price).toFixed(2)
                  : target.price,
              is_available: isAvailable,
              is_sold_out: target.stock_qty <= 0 || !isAvailable,
              updated_at: new Date().toISOString(),
            };
            return upsertMenuItem(prev, updated);
          });
          showToast({ title: "Menu item updated", variant: "success" });
          return true;
        }

        const updated = await menuApi.update(itemId, payload);
        if (!mountedRef.current) return true;
        setMenuItems((prev) => upsertMenuItem(prev, updated));
        setLastSyncedAt(new Date().toISOString());
        showToast({
          title: `${updated.name} updated`,
          variant: "success",
        });
        return true;
      } catch (err: unknown) {
        showToast({
          title: "Could not update menu item",
          description: formatErrorMessage(err, "Failed to update menu item."),
          variant: "error",
        });
        return false;
      } finally {
        removeUpdatingMenuId(itemId);
      }
    },
    [addUpdatingMenuId, removeUpdatingMenuId, showToast],
  );

  const toggleMenuAvailability = useCallback(
    async (item: MenuItemDto) => {
      await updateMenuItem(item.id, { is_available: !item.is_available });
    },
    [updateMenuItem],
  );

  const updateMenuStock = useCallback(
    async (
      item: MenuItemDto,
      stockQty: number,
      reason?: string,
    ): Promise<boolean> => {
      const clampedQty = Math.max(0, Math.floor(stockQty));
      addUpdatingMenuId(item.id);
      try {
        if (modeRef.current === "preview") {
          setMenuItems((prev) =>
            applyStockUpdateToMenu(prev, {
              id: item.id,
              stock_qty: clampedQty,
              is_available: item.is_available,
              is_sold_out: clampedQty <= 0 || !item.is_available,
              updated_at: new Date().toISOString(),
            }),
          );
          showToast({
            title: `${item.name} stock set to ${clampedQty}`,
            variant: "success",
          });
          return true;
        }

        const updated = await menuApi.updateStock(item.id, {
          stock_qty: clampedQty,
          reason: reason?.trim() || undefined,
        });
        if (!mountedRef.current) return true;
        setMenuItems((prev) => applyStockUpdateToMenu(prev, updated));
        setLastSyncedAt(updated.updated_at || new Date().toISOString());
        showToast({
          title: `${updated.name} stock set to ${updated.stock_qty}`,
          description: updated.is_sold_out
            ? "Marked Sold Out across Waiter & QR views."
            : "Propagated via live WebSocket.",
          variant: "success",
        });
        return true;
      } catch (err: unknown) {
        showToast({
          title: "Could not update stock",
          description: formatErrorMessage(err, "Failed to update stock count."),
          variant: "error",
        });
        return false;
      } finally {
        removeUpdatingMenuId(item.id);
      }
    },
    [addUpdatingMenuId, removeUpdatingMenuId, showToast],
  );

  // --- Tab 2: Tables & QR Codes ---

  const refreshTables = useCallback(
    async (options: { silent?: boolean } = {}) => {
      if (modeRef.current === "preview") {
        setTables((prev) =>
          prev.length > 0 ? prev : [...PREVIEW_MANAGER_TABLES],
        );
        setTablesError(null);
        setIsTablesLoading(false);
        return;
      }
      if (!isAuthenticated) return;
      if (!options.silent && !hasLoadedTablesRef.current) {
        setIsTablesLoading(true);
      }

      try {
        const res = await tablesApi.list();
        if (!mountedRef.current || modeRef.current !== "live") return;
        hasLoadedTablesRef.current = true;
        setTables(res.items);
        setTablesError(null);
        setLastSyncedAt(new Date().toISOString());
      } catch (err: unknown) {
        if (!mountedRef.current || modeRef.current !== "live") return;
        setTablesError(formatErrorMessage(err, "Unable to load dining tables."));
      } finally {
        if (mountedRef.current) {
          setIsTablesLoading(false);
        }
      }
    },
    [isAuthenticated],
  );

  const createTable = useCallback(
    async (payload: CreateTableRequest): Promise<boolean> => {
      if (modeRef.current === "preview") {
        const seq = previewIdCounterRef.current++;
        const table: TableDto = {
          id: `preview-table-${String(seq).padStart(4, "0")}`,
          table_number: payload.table_number,
          name: payload.name,
          capacity: payload.capacity,
          status: "empty",
          qr_version: 1,
          updated_at: new Date().toISOString(),
        };
        setTables((prev) => upsertTableDto(prev, table));
        showToast({ title: `${table.name} created`, variant: "success" });
        return true;
      }

      try {
        const created = await tablesApi.create(payload);
        if (!mountedRef.current) return true;
        setTables((prev) => upsertTableDto(prev, created));
        setLastSyncedAt(new Date().toISOString());
        showToast({
          title: `${created.name} created`,
          description: `Table #${created.table_number} is ready with QR v${created.qr_version}.`,
          variant: "success",
        });
        return true;
      } catch (err: unknown) {
        showToast({
          title: "Could not create table",
          description: formatErrorMessage(err, "Failed to add table."),
          variant: "error",
        });
        return false;
      }
    },
    [showToast],
  );

  const updateTable = useCallback(
    async (tableId: string, payload: UpdateTableRequest): Promise<boolean> => {
      if (modeRef.current === "preview") {
        setTables((prev) => {
          const target = prev.find((t) => t.id === tableId);
          if (!target) return prev;
          return upsertTableDto(prev, {
            ...target,
            ...payload,
            updated_at: new Date().toISOString(),
          });
        });
        showToast({ title: "Table updated", variant: "success" });
        return true;
      }

      try {
        const updated = await tablesApi.update(tableId, payload);
        if (!mountedRef.current) return true;
        setTables((prev) => upsertTableDto(prev, updated));
        setLastSyncedAt(new Date().toISOString());
        showToast({ title: `${updated.name} updated`, variant: "success" });
        return true;
      } catch (err: unknown) {
        showToast({
          title: "Could not update table",
          description: formatErrorMessage(err, "Failed to update table."),
          variant: "error",
        });
        return false;
      }
    },
    [showToast],
  );

  const openTableQr = useCallback(
    async (table: TableDto) => {
      if (modeRef.current === "preview") {
        setActiveQrToken(buildPreviewTableQrToken(table));
        return;
      }

      setIsQrLoading(true);
      try {
        const tokenRes = await tablesApi.getQrToken(table.id);
        if (!mountedRef.current) return;
        setActiveQrToken(tokenRes);
      } catch (err: unknown) {
        showToast({
          title: "Could not load QR code",
          description: formatErrorMessage(
            err,
            "Failed to generate signed table QR token.",
          ),
          variant: "error",
        });
      } finally {
        if (mountedRef.current) {
          setIsQrLoading(false);
        }
      }
    },
    [showToast],
  );

  const rotateActiveTableQr = useCallback(async () => {
    const current = activeQrToken;
    if (!current || isQrRotating) return;

    if (modeRef.current === "preview") {
      const nextVersion = current.qr_version + 1;
      const nextTable: TableDto = {
        id: current.table_id,
        table_number: current.table_number,
        name: current.table_name,
        capacity: 4,
        status: "empty",
        qr_version: nextVersion,
        updated_at: new Date().toISOString(),
      };
      setTables((prev) =>
        prev.map((t) =>
          t.id === current.table_id
            ? { ...t, qr_version: nextVersion, updated_at: nextTable.updated_at }
            : t,
        ),
      );
      setActiveQrToken(buildPreviewTableQrToken(nextTable));
      showToast({
        title: `QR rotated to v${nextVersion}`,
        description: "Previous table QR codes are now invalidated.",
        variant: "warning",
      });
      return;
    }

    setIsQrRotating(true);
    try {
      const rotated = await tablesApi.rotateQrToken(current.table_id);
      if (!mountedRef.current) return;
      setActiveQrToken(rotated);
      setTables((prev) =>
        prev.map((t) =>
          t.id === rotated.table_id
            ? {
                ...t,
                qr_version: rotated.qr_version,
                updated_at: new Date().toISOString(),
              }
            : t,
        ),
      );
      showToast({
        title: `${rotated.table_name} QR rotated to v${rotated.qr_version}`,
        description:
          "Print the new QR code. Previously printed codes are revoked.",
        variant: "warning",
      });
    } catch (err: unknown) {
      showToast({
        title: "Could not rotate QR code",
        description: formatErrorMessage(err, "Failed to rotate table QR token."),
        variant: "error",
      });
    } finally {
      if (mountedRef.current) {
        setIsQrRotating(false);
      }
    }
  }, [activeQrToken, isQrRotating, showToast]);

  const closeQrModal = useCallback(() => {
    setActiveQrToken(null);
  }, []);

  // --- Tab 3: Revenue & Audit ---

  const refreshReportsAndAudit = useCallback(
    async (overrides?: { from?: string; to?: string; action?: string }) => {
      const nextFrom = overrides?.from ?? reportFrom;
      const nextTo = overrides?.to ?? reportTo;
      const nextAction =
        overrides?.action !== undefined ? overrides.action : auditActionFilter;

      const validationError = validateReportDateRange(nextFrom, nextTo);
      if (validationError) {
        setDateRangeError(validationError);
        return;
      }
      setDateRangeError(null);

      if (modeRef.current === "preview") {
        setRevenueReport({
          ...PREVIEW_REVENUE_REPORT,
          from: nextFrom,
          to: nextTo,
        });
        const filteredAudit = nextAction
          ? PREVIEW_AUDIT_LOGS.filter((e) => e.action === nextAction)
          : [...PREVIEW_AUDIT_LOGS];
        setAuditLogs(filteredAudit);
        setAuditTotal(filteredAudit.length);
        setReportError(null);
        setAuditError(null);
        return;
      }

      if (!isAuthenticated) return;

      setIsReportLoading(true);
      setIsAuditLoading(true);

      const [reportRes, auditRes] = await Promise.allSettled([
        billingApi.getRevenueReport({
          from: nextFrom,
          to: nextTo,
          top_limit: 10,
        }),
        auditApi.list({
          action: nextAction || undefined,
          from: nextFrom,
          to: nextTo,
          limit: 50,
          offset: 0,
        }),
      ]);

      if (!mountedRef.current || modeRef.current !== "live") return;
      hasLoadedReportsRef.current = true;

      if (reportRes.status === "fulfilled") {
        setRevenueReport(reportRes.value);
        setReportError(null);
      } else {
        setReportError(
          formatErrorMessage(
            reportRes.reason,
            "Unable to load revenue report.",
          ),
        );
      }

      if (auditRes.status === "fulfilled") {
        setAuditLogs(auditRes.value.items);
        setAuditTotal(auditRes.value.total);
        setAuditError(null);
      } else {
        setAuditError(
          formatErrorMessage(auditRes.reason, "Unable to load audit logs."),
        );
      }

      setIsReportLoading(false);
      setIsAuditLoading(false);
      setLastSyncedAt(new Date().toISOString());
    },
    [auditActionFilter, isAuthenticated, reportFrom, reportTo],
  );

  const applyDatePreset = useCallback(
    (days: number) => {
      const range = getDefaultReportDateRange(new Date(), days);
      setReportFrom(range.from);
      setReportTo(range.to);
      void refreshReportsAndAudit({ from: range.from, to: range.to });
    },
    [refreshReportsAndAudit],
  );

  const exportAuditCsv = useCallback(async () => {
    if (modeRef.current === "preview") {
      const csvText = buildAuditLogsCsv(auditLogs);
      const blob = new Blob([csvText], { type: "text/csv;charset=utf-8;" });
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = "audit-logs-preview.csv";
      document.body.appendChild(anchor);
      anchor.click();
      document.body.removeChild(anchor);
      URL.revokeObjectURL(url);
      showToast({
        title: "Preview audit logs exported to CSV",
        variant: "success",
      });
      return;
    }

    setIsExportingCsv(true);
    try {
      const csvText = await auditApi.exportCsv({
        action: auditActionFilter || undefined,
        from: reportFrom,
        to: reportTo,
        limit: 500,
      });
      const blob = new Blob([csvText], { type: "text/csv;charset=utf-8;" });
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = `audit-logs-${reportFrom}-to-${reportTo}.csv`;
      document.body.appendChild(anchor);
      anchor.click();
      document.body.removeChild(anchor);
      URL.revokeObjectURL(url);
      showToast({ title: "Audit logs exported to CSV", variant: "success" });
    } catch (err: unknown) {
      showToast({
        title: "CSV export failed",
        description: formatErrorMessage(err, "Unable to export audit logs."),
        variant: "error",
      });
    } finally {
      if (mountedRef.current) {
        setIsExportingCsv(false);
      }
    }
  }, [auditActionFilter, auditLogs, reportFrom, reportTo, showToast]);

  // --- Tab loading & Refresh ---

  const refreshActiveTab = useCallback(async () => {
    if (activeTab === "menu") {
      await refreshMenu();
    } else if (activeTab === "tables") {
      await refreshTables();
    } else {
      await refreshReportsAndAudit();
    }
  }, [activeTab, refreshMenu, refreshReportsAndAudit, refreshTables]);

  useEffect(() => {
    if (mode !== "live") return;
    if (activeTab === "menu" && !hasLoadedMenuRef.current) {
      void refreshMenu();
    } else if (activeTab === "tables" && !hasLoadedTablesRef.current) {
      void refreshTables();
    } else if (activeTab === "reports" && !hasLoadedReportsRef.current) {
      void refreshReportsAndAudit();
    }
  }, [activeTab, mode, refreshMenu, refreshReportsAndAudit, refreshTables]);

  // Reconnect resync.
  const prevReconnectCountRef = useRef(realtime.reconnectCount);
  useEffect(() => {
    if (
      mode === "live" &&
      realtime.reconnectCount > prevReconnectCountRef.current
    ) {
      if (hasLoadedMenuRef.current) void refreshMenu({ silent: true });
      if (hasLoadedTablesRef.current) void refreshTables({ silent: true });
    }
    prevReconnectCountRef.current = realtime.reconnectCount;
  }, [mode, realtime.reconnectCount, refreshMenu, refreshTables]);

  // Live WebSocket sync for `stock_updated` (stock-worker deductions) and `table_status_changed`.
  useEffect(() => {
    if (mode !== "live") return;

    const unsubStock = realtime.subscribe(
      "stock_updated",
      (event: StockUpdatedEvent) => {
        setMenuItems((prev) => applyStockUpdateToMenu(prev, event));
        setLastStockEventAt(event.timestamp || new Date().toISOString());
        setLastSyncedAt(event.timestamp || new Date().toISOString());
      },
    );

    const unsubTable = realtime.subscribe(
      "table_status_changed",
      (event: TableStatusChangedEvent) => {
        setTables((prev) => applyTableStatusToManagerTables(prev, event));
        setLastSyncedAt(event.timestamp || new Date().toISOString());
      },
    );

    return () => {
      unsubStock();
      unsubTable();
    };
  }, [mode, realtime]);

  const enterPreviewMode = useCallback(() => {
    modeRef.current = "preview";
    setMode("preview");
    setMenuItems([...PREVIEW_MANAGER_MENU]);
    setMenuError(null);
    setIsMenuLoading(false);
    setTables([...PREVIEW_MANAGER_TABLES]);
    setTablesError(null);
    setIsTablesLoading(false);
    setRevenueReport(PREVIEW_REVENUE_REPORT);
    setReportError(null);
    setIsReportLoading(false);
    setAuditLogs([...PREVIEW_AUDIT_LOGS]);
    setAuditTotal(PREVIEW_AUDIT_LOGS.length);
    setAuditError(null);
    setIsAuditLoading(false);
    setLastSyncedAt(new Date().toISOString());
  }, []);

  const exitPreviewMode = useCallback(() => {
    modeRef.current = "live";
    hasLoadedMenuRef.current = false;
    hasLoadedTablesRef.current = false;
    hasLoadedReportsRef.current = false;
    setActiveQrToken(null);
    setMenuError(null);
    setTablesError(null);
    setReportError(null);
    setAuditError(null);
    setMode("live");
  }, []);

  return {
    mode,
    activeTab,
    lastSyncedAt,
    lastStockEventAt,
    setActiveTab,
    enterPreviewMode,
    exitPreviewMode,
    refreshActiveTab,
    menuItems,
    isMenuLoading,
    menuError,
    updatingMenuIds,
    refreshMenu,
    createMenuItem,
    updateMenuItem,
    toggleMenuAvailability,
    updateMenuStock,
    tables,
    isTablesLoading,
    tablesError,
    activeQrToken,
    isQrLoading,
    isQrRotating,
    refreshTables,
    createTable,
    updateTable,
    openTableQr,
    rotateActiveTableQr,
    closeQrModal,
    reportFrom,
    reportTo,
    dateRangeError,
    revenueReport,
    isReportLoading,
    reportError,
    auditActionFilter,
    auditLogs,
    auditTotal,
    isAuditLoading,
    isExportingCsv,
    auditError,
    setReportFrom,
    setReportTo,
    setAuditActionFilter,
    applyDatePreset,
    refreshReportsAndAudit,
    exportAuditCsv,
  };
}
