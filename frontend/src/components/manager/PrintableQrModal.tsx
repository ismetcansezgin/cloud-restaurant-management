import { useMemo, useState } from "react";
import { Badge, Modal } from "@/components/ui";
import { buildFullQrUrl } from "@/lib/managerDashboard";
import {
  buildQrSvgPathData,
  generateQrCodeMatrix,
  renderQrCodeSvgString,
} from "@/lib/qrCodeMatrix";
import type { TableQrTokenResponse } from "@/types/api";

export interface PrintableQrModalProps {
  qrToken: TableQrTokenResponse | null;
  restaurantName?: string;
  isRotating?: boolean;
  onClose: () => void;
  onRotate: () => Promise<void>;
}

/**
 * Printable & downloadable standards-compliant QR code modal per table (`FR-4`, `FR-7`, `US-5`).
 */
export function PrintableQrModal({
  qrToken,
  restaurantName = "Cloud Restaurant",
  isRotating = false,
  onClose,
  onRotate,
}: PrintableQrModalProps) {
  const [copied, setCopied] = useState(false);
  const [customOrigin, setCustomOrigin] = useState<string>(() =>
    typeof window !== "undefined" ? window.location.origin : "https://localhost",
  );

  const effectiveOrigin = customOrigin.trim() || (
    typeof window !== "undefined" ? window.location.origin : "https://localhost"
  );
  const isLocalhostOrigin = /^https?:\/\/(localhost|127\.0\.0\.1)(:\d+)?$/i.test(
    effectiveOrigin,
  );
  const fullUrl = qrToken ? buildFullQrUrl(qrToken.qr_path, effectiveOrigin) : "";

  const matrix = useMemo(() => {
    if (!fullUrl) return null;
    try {
      return generateQrCodeMatrix(fullUrl);
    } catch {
      return null;
    }
  }, [fullUrl]);

  const pathData = useMemo(
    () => (matrix ? buildQrSvgPathData(matrix.modules, 4) : ""),
    [matrix],
  );

  if (!qrToken) {
    return null;
  }

  const gridSize = matrix ? matrix.size + 8 : 33;
  const expiresLabel = Number.isFinite(Date.parse(qrToken.expires_at))
    ? new Date(qrToken.expires_at).toLocaleDateString()
    : qrToken.expires_at;

  const handleDownloadSvg = () => {
    const svg = renderQrCodeSvgString(fullUrl, {
      quietZone: 4,
      title: `${qrToken.table_name} (Table #${qrToken.table_number})`,
      subtitle: `${restaurantName} · Scan to Order · v${qrToken.qr_version}`,
    });
    const blob = new Blob([svg], { type: "image/svg+xml;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = `table-${qrToken.table_number}-qr-v${qrToken.qr_version}.svg`;
    document.body.appendChild(anchor);
    anchor.click();
    document.body.removeChild(anchor);
    URL.revokeObjectURL(url);
  };

  const handleCopyUrl = async () => {
    try {
      await navigator.clipboard.writeText(fullUrl);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2_000);
    } catch {
      // Clipboard API may be unavailable on non-secure contexts.
    }
  };

  const handlePrint = () => {
    if (typeof window !== "undefined" && typeof window.print === "function") {
      window.print();
    }
  };

  return (
    <Modal
      isOpen={Boolean(qrToken)}
      onClose={onClose}
      size="md"
      title={`QR Code — ${qrToken.table_name}`}
      description={`Table #${qrToken.table_number} · Active Version v${qrToken.qr_version}`}
      footer={
        <div className="flex w-full flex-wrap items-center justify-between gap-2 print:hidden">
          <button
            type="button"
            disabled={isRotating}
            onClick={() => void onRotate()}
            className="rounded-lg border border-amber-400 bg-amber-50 px-3 py-2 text-xs font-semibold text-amber-950 hover:bg-amber-100 disabled:opacity-60 dark:border-amber-700 dark:bg-amber-950/60 dark:text-amber-100"
          >
            {isRotating ? "Rotating..." : "Rotate QR Code"}
          </button>

          <div className="flex flex-wrap items-center gap-2">
            <a
              href={fullUrl}
              target="_blank"
              rel="noopener noreferrer"
              className="rounded-lg border border-line-subtle bg-surface-elevated px-3 py-2 text-xs font-semibold text-ink-primary hover:bg-surface-muted"
            >
              Open Menu
            </a>
            <button
              type="button"
              onClick={() => void handleCopyUrl()}
              className="rounded-lg border border-line-subtle bg-surface-elevated px-3 py-2 text-xs font-semibold text-ink-primary hover:bg-surface-muted"
            >
              {copied ? "Copied!" : "Copy URL"}
            </button>
            <button
              type="button"
              onClick={handleDownloadSvg}
              disabled={!matrix}
              className="rounded-lg border border-line-subtle bg-surface-elevated px-3 py-2 text-xs font-semibold text-ink-primary hover:bg-surface-muted disabled:opacity-50"
            >
              Download SVG
            </button>
            <button
              type="button"
              onClick={handlePrint}
              className="rounded-lg bg-brand-primary px-4 py-2 text-xs font-bold text-brand-contrast hover:opacity-95"
            >
              Print QR
            </button>
          </div>
        </div>
      }
    >
      <div
        data-testid="printable-qr-modal"
        className="flex flex-col items-center space-y-4 text-center"
      >
        <div className="rounded-2xl border border-line-subtle bg-white p-4 shadow-sm">
          {matrix ? (
            <svg
              data-testid="table-qr-svg"
              xmlns="http://www.w3.org/2000/svg"
              viewBox={`0 0 ${gridSize} ${gridSize}`}
              className="h-72 w-72 sm:h-80 sm:w-80"
              shapeRendering="crispEdges"
              role="img"
              aria-label={`QR code for ${qrToken.table_name}`}
            >
              <rect width={gridSize} height={gridSize} fill="#ffffff" />
              <path d={pathData} fill="#000000" />
            </svg>
          ) : (
            <p className="p-8 text-xs text-red-700">
              Unable to encode QR payload.
            </p>
          )}
          <div className="mt-2 space-y-0.5 text-slate-900">
            <p className="text-sm font-bold">{qrToken.table_name}</p>
            <p className="text-[11px] text-slate-600">
              {restaurantName} · Scan with camera to order
            </p>
          </div>
        </div>

        <div className="flex flex-wrap items-center justify-center gap-2 text-xs">
          <Badge variant="brand" size="sm">
            Version v{qrToken.qr_version}
          </Badge>
          {matrix && (
            <Badge variant="neutral" size="sm">
              ISO QR V{matrix.version}
            </Badge>
          )}
          <Badge variant="info" size="sm">
            Expires: {expiresLabel}
          </Badge>
        </div>

        <div className="w-full space-y-2 rounded-lg border border-line-subtle bg-surface-muted/60 px-3 py-2 text-left text-[11px] text-ink-secondary">
          <div className="space-y-1">
            <label
              htmlFor="qr-base-url-input"
              className="block font-semibold text-ink-primary"
            >
              QR Base URL (for phone scanning)
            </label>
            <input
              id="qr-base-url-input"
              type="text"
              value={customOrigin}
              onChange={(e) => setCustomOrigin(e.target.value)}
              placeholder="https://192.168.1.11"
              className="w-full rounded-md border border-line-subtle bg-surface-elevated px-2.5 py-1.5 font-mono text-[11px] text-ink-primary focus:border-brand-primary focus:outline-none"
            />
            {isLocalhostOrigin && (
              <p className="font-medium text-amber-700 dark:text-amber-300">
                Phones cannot reach <code>localhost</code>. Open Manager via your
                LAN IP or enter it above (e.g. <code>https://192.168.1.11</code>).
              </p>
            )}
          </div>
          <div>
            <p className="font-semibold text-ink-primary">Table Order Link</p>
            <p className="mt-0.5 break-all font-mono">{fullUrl}</p>
          </div>
        </div>
      </div>
    </Modal>
  );
}
