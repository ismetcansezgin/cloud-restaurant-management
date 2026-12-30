import type { RealtimeEvent, UserRole } from "../types/api";
import type { StaffRoutePath } from "./routeAccess";
import type { ToastInput } from "./toastQueue";
import type { WsConnectionStatus } from "./wsClient";

export interface ShellNavLink {
  to: string;
  label: string;
  shortLabel: string;
  exact?: boolean;
}

export interface RoleShellConfig {
  role: UserRole;
  workspaceTitle: string;
  subtitle: string;
  roleLabel: string;
  badgeVariant: "info" | "warning" | "success" | "neutral";
  homeRoute: StaffRoutePath;
  navItems: readonly ShellNavLink[];
}

export const ROLE_SHELL_CONFIGS: Readonly<Record<UserRole, RoleShellConfig>> =
  {
    waiter: {
      role: "waiter",
      workspaceTitle: "Waiter Tablet",
      subtitle: "Floor Plan & Table Service",
      roleLabel: "Waiter",
      badgeVariant: "info",
      homeRoute: "/waiter",
      navItems: [
        { to: "/waiter", label: "Floor Plan", shortLabel: "Tables" },
      ],
    },
    chef: {
      role: "chef",
      workspaceTitle: "Kitchen Display",
      subtitle: "Live KDS Queue & Prep",
      roleLabel: "Chef",
      badgeVariant: "warning",
      homeRoute: "/kds",
      navItems: [{ to: "/kds", label: "KDS Queue", shortLabel: "KDS" }],
    },
    cashier: {
      role: "cashier",
      workspaceTitle: "Cashier Desk",
      subtitle: "POS & Bill Settlement",
      roleLabel: "Cashier",
      badgeVariant: "success",
      homeRoute: "/cashier",
      navItems: [
        { to: "/cashier", label: "POS & Billing", shortLabel: "Cashier" },
      ],
    },
    manager: {
      role: "manager",
      workspaceTitle: "Manager Console",
      subtitle: "Operations, Menu & Reports",
      roleLabel: "Manager",
      badgeVariant: "neutral",
      homeRoute: "/manager",
      navItems: [
        { to: "/manager", label: "Manager", shortLabel: "Manager" },
        { to: "/waiter", label: "Waiter", shortLabel: "Waiter" },
        { to: "/kds", label: "KDS", shortLabel: "KDS" },
        { to: "/cashier", label: "Cashier", shortLabel: "Cashier" },
      ],
    },
  };

/**
 * Return workspace metadata and role-specific navigation items for an authenticated staff role.
 */
export function getRoleShellConfig(role: UserRole): RoleShellConfig {
  return ROLE_SHELL_CONFIGS[role];
}

/**
 * Build the navigation link list for authenticated roles or guest visitors.
 */
export function getShellNavLinks(
  role: UserRole | null,
  wsDebugEnabled: boolean,
  wsDebugRoute = "/dev/ws-debug",
): ShellNavLink[] {
  const qrLink: ShellNavLink = {
    to: "/qr/demo-token",
    label: "QR Menu",
    shortLabel: "QR",
  };

  if (!role) {
    return [{ to: "/login", label: "Login", shortLabel: "Login" }, qrLink];
  }

  const links: ShellNavLink[] = [...ROLE_SHELL_CONFIGS[role].navItems, qrLink];
  if (wsDebugEnabled) {
    links.push({
      to: wsDebugRoute,
      label: "WS Debug",
      shortLabel: "WS",
    });
  }
  return links;
}

export type WsIndicatorTone = "emerald" | "blue" | "amber" | "red" | "slate";

export interface WsIndicatorMeta {
  status: WsConnectionStatus;
  label: string;
  shortLabel: string;
  tone: WsIndicatorTone;
  pulse: boolean;
  canReconnect: boolean;
  detail: string;
}

/**
 * Map a WebSocket connection status into display labels, indicator tone, and reconnect affordance.
 */
export function getWsIndicatorMeta(
  status: WsConnectionStatus,
  reconnectAttempt: number,
  lastError: string | null,
): WsIndicatorMeta {
  switch (status) {
    case "connected":
      return {
        status,
        label: "WS Live",
        shortLabel: "Live",
        tone: "emerald",
        pulse: false,
        canReconnect: false,
        detail: "Real-time updates active",
      };
    case "connecting":
      return {
        status,
        label: "WS Connecting",
        shortLabel: "Connecting",
        tone: "blue",
        pulse: true,
        canReconnect: false,
        detail: "Opening real-time channel...",
      };
    case "reconnecting":
      return {
        status,
        label:
          reconnectAttempt > 0
            ? `Reconnecting #${reconnectAttempt}`
            : "Reconnecting",
        shortLabel:
          reconnectAttempt > 0 ? `Retry #${reconnectAttempt}` : "Retry",
        tone: "amber",
        pulse: true,
        canReconnect: true,
        detail: lastError ?? "Connection interrupted, retrying automatically",
      };
    case "disconnected":
      return {
        status,
        label: "WS Offline",
        shortLabel: "Offline",
        tone: "slate",
        pulse: false,
        canReconnect: true,
        detail: lastError ?? "Real-time connection closed",
      };
    case "error":
      return {
        status,
        label: "WS Error",
        shortLabel: "Error",
        tone: "red",
        pulse: false,
        canReconnect: true,
        detail: lastError ?? "Unable to connect to real-time gateway",
      };
    case "idle":
    default:
      return {
        status: "idle",
        label: "WS Standby",
        shortLabel: "Standby",
        tone: "slate",
        pulse: false,
        canReconnect: false,
        detail: "Waiting for authenticated session",
      };
  }
}

/**
 * Convert an incoming WebSocket event into a role-relevant global toast, or `null` when suppressed.
 */
export function formatRealtimeToastForRole(
  event: RealtimeEvent,
  role: UserRole | null,
): ToastInput | null {
  if (!role) return null;

  switch (event.event) {
    case "order_ready": {
      if (role !== "waiter" && role !== "cashier" && role !== "manager") {
        return null;
      }
      return {
        title: `Order Ready · Table ${event.table_number}`,
        description: event.table_name
          ? `${event.table_name} is ready to serve.`
          : "Ready to serve from kitchen.",
        variant: "success",
        durationMs: 5000,
      };
    }
    case "new_order": {
      if (role !== "chef" && role !== "manager") {
        return null;
      }
      return {
        title: `New Order · Table ${event.table_number}`,
        description: `${event.items.length} item${event.items.length === 1 ? "" : "s"} via ${event.source === "qr" ? "QR Menu" : "Waiter"}`,
        variant: "info",
        durationMs: 4500,
      };
    }
    case "order_cancelled":
      return {
        title: `Order Cancelled · Table ${event.table_number}`,
        description: event.reason || "Order was cancelled.",
        variant: "warning",
        durationMs: 5000,
      };
    case "stock_updated": {
      if (!event.is_sold_out) return null;
      if (role !== "waiter" && role !== "chef" && role !== "manager") {
        return null;
      }
      return {
        title: "Menu Item Sold Out",
        description: `Item ${event.menu_item_id} reached 0 stock.`,
        variant: "warning",
        durationMs: 5000,
      };
    }
    case "order_preparing":
    case "table_status_changed":
      return null;
  }
}

export const MAX_RECENT_REALTIME_EVENTS = 25;

export interface RealtimeStoreState {
  lastEvent: RealtimeEvent | null;
  recentEvents: RealtimeEvent[];
  eventCount: number;
  reconnectCount: number;
  lastEventAt: string | null;
}

export type RealtimeStoreAction =
  | { type: "EVENT_RECEIVED"; event: RealtimeEvent; receivedAt: string }
  | { type: "RECONNECTED" }
  | { type: "CLEAR_EVENTS" }
  | { type: "RESET" };

/**
 * Create an empty initial state for the app-level WebSocket event store.
 */
export function createInitialRealtimeStoreState(): RealtimeStoreState {
  return {
    lastEvent: null,
    recentEvents: [],
    eventCount: 0,
    reconnectCount: 0,
    lastEventAt: null,
  };
}

/**
 * Reduce WebSocket events and reconnect transitions with a bounded recent-event buffer.
 */
export function realtimeStoreReducer(
  state: RealtimeStoreState,
  action: RealtimeStoreAction,
): RealtimeStoreState {
  switch (action.type) {
    case "EVENT_RECEIVED": {
      const nextEvents = [action.event, ...state.recentEvents].slice(
        0,
        MAX_RECENT_REALTIME_EVENTS,
      );
      return {
        ...state,
        lastEvent: action.event,
        recentEvents: nextEvents,
        eventCount: state.eventCount + 1,
        lastEventAt: action.receivedAt,
      };
    }
    case "RECONNECTED":
      return {
        ...state,
        reconnectCount: state.reconnectCount + 1,
      };
    case "CLEAR_EVENTS":
      return {
        ...state,
        lastEvent: null,
        recentEvents: [],
        lastEventAt: null,
      };
    case "RESET":
      return createInitialRealtimeStoreState();
  }
}
