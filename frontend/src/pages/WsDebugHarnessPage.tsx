import { useCallback, useMemo, useRef, useState } from "react";
import { Badge, EmptyState } from "@/components/ui";
import { useAuth } from "@/context/AuthContext";
import { useWebSocket } from "@/hooks/useWebSocket";
import { ENV } from "@/lib/env";
import { ROLE_ALLOWED_WS_CHANNELS, type WsAuthMode } from "@/lib/wsClient";
import {
  WS_DEBUG_EVENT_TYPES,
  WS_DEBUG_ROUTE,
  appendDebugLogEntry,
  computeDebugMetrics,
  createDebugLogEntry,
  createSyntheticSampleEvent,
  filterDebugLogEntries,
  getConnectionBadgeVariant,
  type WsDebugChannelFilter,
  type WsDebugEventFilter,
  type WsDebugLogEntry,
} from "@/lib/wsDebugHarness";
import { useToast } from "@/components/ui/Toast";
import type {
  RealtimeEvent,
  RealtimeEventType,
  WsChannel,
} from "@/types/api";

const ALL_CHANNELS: readonly WsChannel[] = ["kds", "tables"];

/**
 * Internal dev-mode WebSocket diagnostics and live event inspection harness (`/dev/ws-debug`).
 */
export function WsDebugHarnessPage() {
  const { user } = useAuth();
  const { showToast } = useToast();

  const [wsUrlDraft, setWsUrlDraft] = useState(ENV.wsUrl);
  const [appliedWsUrl, setAppliedWsUrl] = useState(ENV.wsUrl);
  const [authMode, setAuthMode] = useState<WsAuthMode>("query");
  const [selectedChannels, setSelectedChannels] = useState<WsChannel[]>(() =>
    user ? [...ROLE_ALLOWED_WS_CHANNELS[user.role]] : ["tables", "kds"],
  );
  const [bypassRoleFilter, setBypassRoleFilter] = useState(false);
  const [enabled, setEnabled] = useState(true);

  const [entries, setEntries] = useState<WsDebugLogEntry[]>([]);
  const [eventFilter, setEventFilter] = useState<WsDebugEventFilter>("all");
  const [channelFilter, setChannelFilter] =
    useState<WsDebugChannelFilter>("all");
  const [searchQuery, setSearchQuery] = useState("");
  const sequenceRef = useRef(0);

  const recordEvent = useCallback(
    (event: RealtimeEvent, simulated: boolean) => {
      sequenceRef.current += 1;
      const entry = createDebugLogEntry(event, sequenceRef.current, {
        simulated,
      });
      setEntries((prev) => appendDebugLogEntry(prev, entry));
    },
    [],
  );

  const handleLiveEvent = useCallback(
    (event: RealtimeEvent) => {
      recordEvent(event, false);
    },
    [recordEvent],
  );

  const handleReconnect = useCallback(() => {
    showToast({
      title: "WebSocket reconnected",
      description: "Re-subscribed to realtime-gateway channels.",
      variant: "success",
    });
  }, [showToast]);

  const handleAuthError = useCallback(
    (code: number, reason: string) => {
      showToast({
        title: `WebSocket closed (${code})`,
        description: reason,
        variant: "error",
      });
    },
    [showToast],
  );

  const ws = useWebSocket({
    url: appliedWsUrl,
    authMode,
    channels: selectedChannels,
    role: bypassRoleFilter ? null : (user?.role ?? null),
    enabled,
    onEvent: handleLiveEvent,
    onReconnect: handleReconnect,
    onAuthError: handleAuthError,
  });

  const allowedForRole = user
    ? ROLE_ALLOWED_WS_CHANNELS[user.role]
    : ALL_CHANNELS;

  const metrics = useMemo(() => computeDebugMetrics(entries), [entries]);
  const filteredEntries = useMemo(
    () =>
      filterDebugLogEntries(entries, {
        eventFilter,
        channelFilter,
        search: searchQuery,
      }),
    [entries, eventFilter, channelFilter, searchQuery],
  );

  const toggleChannel = (channel: WsChannel) => {
    setSelectedChannels((prev) =>
      prev.includes(channel)
        ? prev.filter((item) => item !== channel)
        : [...prev, channel],
    );
  };

  const handleApplyUrl = (event: React.FormEvent) => {
    event.preventDefault();
    const trimmed = wsUrlDraft.trim();
    if (!trimmed) {
      showToast({
        title: "Invalid WebSocket URL",
        description: "Enter a non-empty ws:// or wss:// URL.",
        variant: "warning",
      });
      return;
    }
    setAppliedWsUrl(trimmed);
    showToast({
      title: "WebSocket endpoint updated",
      description: trimmed,
      variant: "info",
    });
  };

  const handleSendPing = () => {
    const sent = ws.send({ type: "ping" });
    if (sent) {
      showToast({
        title: "Ping sent",
        description: 'Sent {"type":"ping"} frame to realtime-gateway.',
        variant: "info",
      });
    } else {
      showToast({
        title: "Socket not connected",
        description: "Connect to realtime-gateway before sending a ping.",
        variant: "warning",
      });
    }
  };

  const handleSimulateEvent = (eventType: RealtimeEventType) => {
    const tenantId = user?.tenant_id ?? "00000000-0000-4000-8000-000000000001";
    const sample = createSyntheticSampleEvent(eventType, tenantId);
    recordEvent(sample, true);
  };

  return (
    <div className="space-y-6">
      {/* Header & Connection Status Bar */}
      <section className="rounded-xl border border-line-subtle bg-surface-elevated p-6 shadow-sm">
        <div className="flex flex-wrap items-start justify-between gap-4 border-b border-line-subtle pb-4">
          <div>
            <div className="flex flex-wrap items-center gap-2">
              <p className="text-xs font-semibold uppercase tracking-wider text-brand-primary">
                {WS_DEBUG_ROUTE}
              </p>
              <Badge variant="brand" size="sm">
                DEV HARNESS
              </Badge>
              <Badge
                dot
                variant={getConnectionBadgeVariant(ws.status)}
                size="sm"
              >
                {ws.status.toUpperCase()}
              </Badge>
            </div>
            <h1 className="mt-1 text-2xl font-bold tracking-tight">
              Realtime WebSocket Debug Harness
            </h1>
            <p className="mt-1 text-sm text-ink-secondary">
              Inspect live{" "}
              <code className="font-mono text-xs text-ink-primary">
                realtime-gateway
              </code>{" "}
              frames, verify tenant/role channel enforcement, and measure
              sub-second delivery latency (NFR-1).
            </p>
          </div>

          <div className="flex flex-wrap gap-2">
            <Badge variant="neutral" size="sm">
              Tenant: {user?.tenant_name ?? "unknown"} (
              <code className="font-mono">{user?.tenant_id ?? "n/a"}</code>)
            </Badge>
            <Badge variant="neutral" size="sm">
              Role: {user?.role ?? "anonymous"}
            </Badge>
            <Badge variant="neutral" size="sm">
              Active Channels:{" "}
              {ws.activeChannels.length > 0
                ? ws.activeChannels.join(", ")
                : "none"}
            </Badge>
          </div>
        </div>

        <div className="mt-4 grid gap-3 text-xs text-ink-secondary sm:grid-cols-2 lg:grid-cols-4">
          <div className="rounded-lg border border-line-subtle bg-surface-muted px-3 py-2">
            <span className="block text-[11px] uppercase tracking-wide">
              Reconnect Attempts
            </span>
            <strong className="mt-0.5 block font-mono text-sm text-ink-primary">
              {ws.reconnectAttempt}
            </strong>
          </div>
          <div className="rounded-lg border border-line-subtle bg-surface-muted px-3 py-2">
            <span className="block text-[11px] uppercase tracking-wide">
              Last Connected
            </span>
            <strong className="mt-0.5 block truncate font-mono text-sm text-ink-primary">
              {ws.lastConnectedAt ?? "—"}
            </strong>
          </div>
          <div className="rounded-lg border border-line-subtle bg-surface-muted px-3 py-2">
            <span className="block text-[11px] uppercase tracking-wide">
              Last Pong Heartbeat
            </span>
            <strong className="mt-0.5 block truncate font-mono text-sm text-ink-primary">
              {ws.lastPongAt ?? "—"}
            </strong>
          </div>
          <div className="rounded-lg border border-line-subtle bg-surface-muted px-3 py-2">
            <span className="block text-[11px] uppercase tracking-wide">
              Last Close Code
            </span>
            <strong className="mt-0.5 block font-mono text-sm text-ink-primary">
              {ws.lastCloseCode ?? "—"}
            </strong>
          </div>
        </div>

        {ws.lastError && (
          <div
            role="alert"
            className="mt-4 rounded-lg border border-red-300 bg-red-50 px-4 py-2.5 text-xs font-medium text-red-900 dark:border-red-700/80 dark:bg-red-950/60 dark:text-red-200"
          >
            WebSocket error: {ws.lastError}
          </div>
        )}
      </section>

      {/* Connection Controls */}
      <section className="rounded-xl border border-line-subtle bg-surface-elevated p-6 shadow-sm">
        <h2 className="text-base font-semibold">Connection Controls</h2>
        <div className="mt-4 grid gap-4 lg:grid-cols-2">
          <form onSubmit={handleApplyUrl} className="flex flex-wrap gap-2">
            <label htmlFor="ws-url-input" className="sr-only">
              WebSocket endpoint URL
            </label>
            <input
              id="ws-url-input"
              type="text"
              value={wsUrlDraft}
              onChange={(e) => setWsUrlDraft(e.target.value)}
              className="min-w-[240px] flex-1 rounded-lg border border-line-subtle bg-surface-base px-3 py-2 font-mono text-xs text-ink-primary focus:border-brand-primary focus:outline-none"
              placeholder="wss://localhost/ws"
            />
            <button
              type="submit"
              className="rounded-lg border border-line-subtle bg-surface-muted px-3 py-2 text-xs font-semibold text-ink-primary hover:opacity-90"
            >
              Apply URL
            </button>
          </form>

          <div className="flex flex-wrap items-center gap-3">
            <label className="flex items-center gap-2 text-xs font-medium text-ink-secondary">
              Auth Mode
              <select
                value={authMode}
                onChange={(e) => setAuthMode(e.target.value as WsAuthMode)}
                className="rounded-lg border border-line-subtle bg-surface-base px-2.5 py-1.5 text-xs text-ink-primary"
              >
                <option value="query">query (?token=...)</option>
                <option value="header">
                  header (Bearer — custom client; tests 4401 in browser)
                </option>
                <option value="both">both</option>
              </select>
            </label>

            <div className="flex flex-wrap items-center gap-2">
              <span className="text-xs font-medium text-ink-secondary">
                Channels (allowed: {allowedForRole.join(", ")}):
              </span>
              {ALL_CHANNELS.map((ch) => {
                const active = selectedChannels.includes(ch);
                return (
                  <button
                    key={ch}
                    type="button"
                    onClick={() => toggleChannel(ch)}
                    className={`rounded-md border px-2.5 py-1 text-xs font-semibold transition-colors ${
                      active
                        ? "border-brand-primary bg-brand-primary text-brand-contrast"
                        : "border-line-subtle bg-surface-muted text-ink-secondary"
                    }`}
                  >
                    {ch}
                  </button>
                );
              })}
            </div>
          </div>
        </div>

        <div className="mt-4 flex flex-wrap items-center justify-between gap-3 border-t border-line-subtle pt-4">
          <label className="inline-flex items-center gap-2 text-xs text-ink-secondary">
            <input
              type="checkbox"
              checked={bypassRoleFilter}
              onChange={(e) => setBypassRoleFilter(e.target.checked)}
              className="h-4 w-4 rounded border-line-subtle"
            />
            Bypass role channel filter (test gateway 4403 rejection)
          </label>

          <div className="flex flex-wrap gap-2">
            <button
              type="button"
              onClick={() => setEnabled((prev) => !prev)}
              className={`rounded-lg px-3 py-1.5 text-xs font-semibold ${
                enabled
                  ? "border border-amber-300 bg-amber-50 text-amber-900 dark:border-amber-700 dark:bg-amber-950/60 dark:text-amber-200"
                  : "bg-brand-primary text-brand-contrast"
              }`}
            >
              {enabled ? "Pause Connection" : "Connect"}
            </button>
            <button
              type="button"
              onClick={ws.reconnect}
              disabled={!enabled}
              className="rounded-lg border border-line-subtle bg-surface-muted px-3 py-1.5 text-xs font-semibold text-ink-primary hover:opacity-90 disabled:opacity-50"
            >
              Reconnect
            </button>
            <button
              type="button"
              onClick={handleSendPing}
              disabled={!ws.isConnected}
              className="rounded-lg border border-line-subtle bg-surface-muted px-3 py-1.5 text-xs font-semibold text-ink-primary hover:opacity-90 disabled:opacity-50"
            >
              Send Ping
            </button>
            <button
              type="button"
              onClick={() => setEntries([])}
              disabled={entries.length === 0}
              className="rounded-lg border border-line-subtle bg-surface-base px-3 py-1.5 text-xs font-semibold text-ink-secondary hover:bg-surface-muted disabled:opacity-50"
            >
              Clear Log
            </button>
          </div>
        </div>
      </section>

      {/* NFR-1 Live Delivery Metrics */}
      <section className="rounded-xl border border-line-subtle bg-surface-elevated p-6 shadow-sm">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-base font-semibold">
            Live Delivery Metrics (NFR-1)
          </h2>
          <div className="flex flex-wrap gap-1.5">
            {WS_DEBUG_EVENT_TYPES.map((type) => (
              <Badge key={type} variant="neutral" size="sm">
                {type}: {metrics.countsByEvent[type]}
              </Badge>
            ))}
          </div>
        </div>

        <div className="mt-4 grid gap-3 sm:grid-cols-2 lg:grid-cols-5">
          <div className="rounded-lg border border-line-subtle bg-surface-muted p-3">
            <p className="text-[11px] uppercase tracking-wide text-ink-secondary">
              Total Events
            </p>
            <p className="mt-1 text-xl font-bold">{metrics.totalReceived}</p>
            <p className="mt-0.5 text-[11px] text-ink-secondary">
              {metrics.liveCount} live · {metrics.simulatedCount} simulated
            </p>
          </div>
          <div className="rounded-lg border border-line-subtle bg-surface-muted p-3">
            <p className="text-[11px] uppercase tracking-wide text-ink-secondary">
              Latest Latency
            </p>
            <p className="mt-1 font-mono text-xl font-bold">
              {metrics.lastLatencyMs !== null
                ? `${metrics.lastLatencyMs} ms`
                : "—"}
            </p>
          </div>
          <div className="rounded-lg border border-line-subtle bg-surface-muted p-3">
            <p className="text-[11px] uppercase tracking-wide text-ink-secondary">
              Average Latency
            </p>
            <p className="mt-1 font-mono text-xl font-bold">
              {metrics.avgLatencyMs !== null
                ? `${metrics.avgLatencyMs} ms`
                : "—"}
            </p>
          </div>
          <div className="rounded-lg border border-line-subtle bg-surface-muted p-3">
            <p className="text-[11px] uppercase tracking-wide text-ink-secondary">
              Max Latency
            </p>
            <p className="mt-1 font-mono text-xl font-bold">
              {metrics.maxLatencyMs !== null
                ? `${metrics.maxLatencyMs} ms`
                : "—"}
            </p>
          </div>
          <div className="rounded-lg border border-line-subtle bg-surface-muted p-3">
            <p className="text-[11px] uppercase tracking-wide text-ink-secondary">
              % &le; 1000 ms (NFR-1)
            </p>
            <p className="mt-1 font-mono text-xl font-bold">
              {metrics.subSecondDeliveryRate !== null
                ? `${metrics.subSecondDeliveryRate}%`
                : "—"}
            </p>
          </div>
        </div>
      </section>

      {/* Local Event Simulator Strip */}
      <section className="rounded-xl border border-line-subtle bg-surface-elevated p-6 shadow-sm">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 className="text-base font-semibold">
              Local Sample Event Simulator
            </h2>
            <p className="text-xs text-ink-secondary">
              Inject synthetic contract-valid events tagged as{" "}
              <code className="font-mono">[SIMULATED]</code> to verify log
              rendering when{" "}
              <code className="font-mono">realtime-gateway</code> is idle.
            </p>
          </div>
          <div className="flex flex-wrap gap-2">
            {WS_DEBUG_EVENT_TYPES.map((eventType) => (
              <button
                key={eventType}
                type="button"
                onClick={() => handleSimulateEvent(eventType)}
                className="rounded-md border border-line-subtle bg-surface-muted px-2.5 py-1.5 font-mono text-xs font-medium text-ink-primary hover:border-brand-primary"
              >
                + {eventType}
              </button>
            ))}
          </div>
        </div>
      </section>

      {/* Filterable Live Event Inspector */}
      <section className="rounded-xl border border-line-subtle bg-surface-elevated p-6 shadow-sm">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-line-subtle pb-4">
          <h2 className="text-base font-semibold">
            Live Event Inspector ({filteredEntries.length})
          </h2>

          <div className="flex flex-wrap items-center gap-2">
            <input
              type="search"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              placeholder="Filter summary, tenant, JSON..."
              aria-label="Search captured events"
              className="w-56 rounded-lg border border-line-subtle bg-surface-base px-3 py-1.5 text-xs text-ink-primary focus:border-brand-primary focus:outline-none"
            />
            <div className="flex gap-1">
              {(["all", "kds", "tables"] as const).map((ch) => (
                <button
                  key={ch}
                  type="button"
                  onClick={() => setChannelFilter(ch)}
                  className={`rounded-md px-2.5 py-1 text-xs font-semibold ${
                    channelFilter === ch
                      ? "bg-brand-primary text-brand-contrast"
                      : "bg-surface-muted text-ink-secondary"
                  }`}
                >
                  {ch}
                </button>
              ))}
            </div>
          </div>
        </div>

        <div className="mt-3 flex flex-wrap gap-1.5">
          {(["all", ...WS_DEBUG_EVENT_TYPES] as const).map((evtType) => (
            <button
              key={evtType}
              type="button"
              onClick={() => setEventFilter(evtType)}
              className={`rounded-full border px-3 py-1 text-xs font-medium ${
                eventFilter === evtType
                  ? "border-brand-primary bg-brand-primary text-brand-contrast"
                  : "border-line-subtle bg-surface-muted text-ink-secondary"
              }`}
            >
              {evtType}
            </button>
          ))}
        </div>

        <div className="mt-4 space-y-3">
          {filteredEntries.length === 0 ? (
            <EmptyState
              title="No WebSocket events captured yet"
              description="Place an order via API/Waiter/QR to observe live events from realtime-gateway, or trigger a synthetic sample above."
            />
          ) : (
            filteredEntries.map((entry) => (
              <article
                key={entry.id}
                className="rounded-lg border border-line-subtle bg-surface-base p-4 text-xs"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-mono font-semibold text-ink-secondary">
                      #{entry.sequence}
                    </span>
                    <Badge variant="info" size="sm">
                      {entry.channel}
                    </Badge>
                    <Badge variant="brand" size="sm">
                      {entry.event}
                    </Badge>
                    {entry.simulated && (
                      <Badge variant="warning" size="sm">
                        SIMULATED
                      </Badge>
                    )}
                    {entry.latencyMs !== null && (
                      <Badge
                        variant={
                          entry.latencyMs <= 1_000 ? "success" : "warning"
                        }
                        size="sm"
                      >
                        {entry.latencyMs} ms
                      </Badge>
                    )}
                  </div>
                  <span className="font-mono text-[11px] text-ink-secondary">
                    {entry.receivedAt}
                  </span>
                </div>

                <p className="mt-2 font-medium text-ink-primary">
                  {entry.summary}
                </p>
                <p className="mt-1 font-mono text-[11px] text-ink-secondary">
                  tenant_id: {entry.tenantId}
                </p>

                <details className="mt-2">
                  <summary className="cursor-pointer select-none text-[11px] font-semibold text-brand-primary">
                    Raw JSON payload
                  </summary>
                  <pre className="mt-2 overflow-x-auto rounded-md border border-line-subtle bg-surface-muted p-3 font-mono text-[11px] text-ink-primary">
                    {JSON.stringify(entry.payload, null, 2)}
                  </pre>
                </details>
              </article>
            ))
          )}
        </div>
      </section>
    </div>
  );
}
