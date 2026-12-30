import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import {
  LOW_STOCK_THRESHOLD,
  PREVIEW_MANAGER_MENU,
  PREVIEW_MANAGER_TABLES,
  applyStockUpdateToMenu,
  applyTableStatusToManagerTables,
  buildFullQrUrl,
  computeChartBarPercent,
  computeManagerMenuSummary,
  extractMenuCategories,
  filterManagerMenuItems,
  formatAuditMetadataSummary,
  formatManagerMoney,
  getDefaultReportDateRange,
  parseMoneyCents,
  upsertMenuItem,
  upsertTableDto,
  validateReportDateRange,
} from "../../frontend/src/lib/managerDashboard.ts";
import {
  buildQrSvgPathData,
  generateQrCodeMatrix,
  renderQrCodeSvgString,
} from "../../frontend/src/lib/qrCodeMatrix.ts";

const __dirname = fileURLToPath(new URL(".", import.meta.url));
const repoRoot = resolve(__dirname, "../..");

test("generateQrCodeMatrix encodes short text and long JWT URLs with valid ISO finder/timing/dark modules", () => {
  const shortMatrix = generateQrCodeMatrix("https://localhost/qr/demo-token");
  assert.ok(shortMatrix.version >= 2 && shortMatrix.version <= 5);
  assert.equal(shortMatrix.size, 17 + shortMatrix.version * 4);

  const jwtUrl = `https://restaurant.local/qr/${"eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.".repeat(3)}${"A".repeat(160)}`;
  const longMatrix = generateQrCodeMatrix(jwtUrl);
  assert.ok(longMatrix.version >= 10 && longMatrix.version <= 20);
  assert.equal(longMatrix.size, 17 + longMatrix.version * 4);

  for (const m of [shortMatrix, longMatrix]) {
    // Top-left finder corners and center dot.
    assert.equal(m.modules[0][0], true);
    assert.equal(m.modules[0][6], true);
    assert.equal(m.modules[6][0], true);
    assert.equal(m.modules[6][6], true);
    assert.equal(m.modules[3][3], true);
    assert.equal(m.modules[1][1], false);

    // Dark module per ISO/IEC 18004: (4 * version + 9, 8).
    assert.equal(m.modules[4 * m.version + 9][8], true);

    // Alternating timing pattern along row 6 between finders.
    for (let col = 8; col < m.size - 8; col += 1) {
      assert.equal(m.modules[6][col], col % 2 === 0);
    }
  }

  assert.throws(() => generateQrCodeMatrix(""), /empty/i);
  assert.throws(() => generateQrCodeMatrix("x".repeat(900)), /too long/i);
});

test("buildQrSvgPathData and renderQrCodeSvgString emit escaped standalone SVG", () => {
  const matrix = generateQrCodeMatrix("https://localhost/qr/table-5");
  const pathData = buildQrSvgPathData(matrix.modules, 4);
  assert.match(pathData, /^M\d+,\d+h1v1h-1z/);

  const svg = renderQrCodeSvgString("https://localhost/qr/table-5", {
    title: "Table 5 <VIP> & Patio",
    subtitle: "Scan to Order",
  });
  assert.match(svg, /^<\?xml version="1\.0" encoding="UTF-8"\?><svg /);
  assert.match(svg, /Table 5 &lt;VIP&gt; &amp; Patio/);
  assert.match(svg, /<\/svg>$/);
});

test("money, date range validation, and chart helpers work without float drift", () => {
  assert.equal(parseMoneyCents("0.10") + parseMoneyCents("0.20"), 30);
  assert.equal(formatManagerMoney("14850.5", "TRY"), "14850.50 TRY");

  const range = getDefaultReportDateRange(new Date("2026-12-22T12:00:00Z"), 7);
  assert.deepEqual(range, { from: "2026-12-16", to: "2026-12-22" });

  assert.equal(validateReportDateRange("2026-12-16", "2026-12-22"), null);
  assert.match(
    validateReportDateRange("2026-12-23", "2026-12-22") ?? "",
    /not be after/,
  );
  assert.match(
    validateReportDateRange("2025-01-01", "2026-12-22") ?? "",
    /366 days/,
  );
  assert.match(validateReportDateRange("bad", "2026-12-22") ?? "", /YYYY-MM-DD/);

  assert.equal(computeChartBarPercent(0, 1000), 0);
  assert.equal(computeChartBarPercent(500, 1000), 50);
  assert.equal(computeChartBarPercent(1000, 1000), 100);
  assert.equal(computeChartBarPercent(1, 1000), 2);
});

test("menu filters, summary, stock_updated sync, table upsert, and QR URL builder behave immutably", () => {
  assert.deepEqual(extractMenuCategories(PREVIEW_MANAGER_MENU), [
    "All",
    "Drinks",
    "Main Course",
  ]);

  const summary = computeManagerMenuSummary(PREVIEW_MANAGER_MENU);
  assert.equal(summary.total, 4);
  assert.equal(summary.soldOut, 1);
  assert.equal(summary.lowStock, 1);
  assert.equal(LOW_STOCK_THRESHOLD, 5);

  assert.equal(
    filterManagerMenuItems(PREVIEW_MANAGER_MENU, { stockFilter: "sold_out" })
      .length,
    1,
  );
  assert.equal(
    filterManagerMenuItems(PREVIEW_MANAGER_MENU, { stockFilter: "low_stock" })
      .length,
    1,
  );
  assert.equal(
    filterManagerMenuItems(PREVIEW_MANAGER_MENU, {
      category: "Drinks",
      search: "yogurt",
    }).length,
    1,
  );

  // Live stock_updated WebSocket deduction event.
  const target = PREVIEW_MANAGER_MENU[0];
  const afterWs = applyStockUpdateToMenu(PREVIEW_MANAGER_MENU, {
    event: "stock_updated",
    tenant_id: "t-1",
    menu_item_id: target.id,
    stock_qty: 0,
    is_sold_out: true,
    timestamp: "2026-12-22T12:30:00.000Z",
  });
  assert.equal(target.stock_qty, 24);
  assert.equal(afterWs[0].stock_qty, 0);
  assert.equal(afterWs[0].is_sold_out, true);

  // Upsert sorts deterministically.
  const added = upsertMenuItem(PREVIEW_MANAGER_MENU, {
    ...target,
    id: "new-appetizer",
    name: "Humus",
    category: "Appetizers",
  });
  assert.equal(added[0].name, "Humus");

  // Table upsert & status update.
  const withTable2 = upsertTableDto(PREVIEW_MANAGER_TABLES, {
    id: "tbl-2",
    table_number: 2,
    name: "Table 2",
    capacity: 2,
    status: "empty",
    qr_version: 1,
    updated_at: "2026-12-22T12:00:00.000Z",
  });
  assert.deepEqual(
    withTable2.map((t) => t.table_number),
    [1, 2, 3, 5],
  );

  const afterTableWs = applyTableStatusToManagerTables(withTable2, {
    event: "table_status_changed",
    tenant_id: "t-1",
    table_id: "tbl-2",
    table_number: 2,
    status: "occupied",
    timestamp: "2026-12-22T12:35:00.000Z",
  });
  assert.equal(afterTableWs[1].status, "occupied");

  assert.equal(
    buildFullQrUrl("/qr/abc", "https://restaurant.local/"),
    "https://restaurant.local/qr/abc",
  );
  assert.equal(
    formatAuditMetadataSummary({ table_number: 3, total: "495.00" }),
    "table_number: 3 · total: 495.00",
  );
});

test("useManagerDashboard, Manager tab components, barrel, and RouteViews satisfy Day 20 contracts", () => {
  const hookSource = readFileSync(
    resolve(repoRoot, "frontend/src/hooks/useManagerDashboard.ts"),
    "utf8",
  );
  for (const needle of [
    "menuApi.list()",
    "menuApi.create(",
    "menuApi.update(",
    "menuApi.updateStock(",
    "tablesApi.list()",
    "tablesApi.create(",
    "tablesApi.update(",
    "tablesApi.getQrToken(",
    "tablesApi.rotateQrToken(",
    "billingApi.getRevenueReport(",
    "auditApi.list(",
    "auditApi.exportCsv(",
    '"stock_updated"',
    '"table_status_changed"',
  ]) {
    assert.ok(hookSource.includes(needle), `Missing ${needle} in useManagerDashboard.ts`);
  }

  const hooksBarrel = readFileSync(
    resolve(repoRoot, "frontend/src/hooks/index.ts"),
    "utf8",
  );
  assert.match(hooksBarrel, /\buseManagerDashboard\b/);

  const managerBarrel = readFileSync(
    resolve(repoRoot, "frontend/src/components/manager/index.ts"),
    "utf8",
  );
  for (const symbol of [
    "ManagerMenuStockTab",
    "ManagerTablesQrTab",
    "PrintableQrModal",
    "ManagerRevenueAuditTab",
  ]) {
    assert.match(managerBarrel, new RegExp(`\\b${symbol}\\b`));
  }

  const qrModal = readFileSync(
    resolve(repoRoot, "frontend/src/components/manager/PrintableQrModal.tsx"),
    "utf8",
  );
  assert.match(qrModal, /data-testid="printable-qr-modal"/);
  assert.match(qrModal, /data-testid="table-qr-svg"/);
  assert.match(qrModal, /Download SVG/);
  assert.match(qrModal, /Print QR/);
  assert.match(qrModal, /Rotate QR Code/);

  const routeViews = readFileSync(
    resolve(repoRoot, "frontend/src/pages/RouteViews.tsx"),
    "utf8",
  );
  assert.match(routeViews, /\buseManagerDashboard\b/);
  assert.match(routeViews, /data-testid="manager-sync-toolbar"/);
  assert.match(routeViews, /data-testid="manager-tabs"/);
  assert.match(routeViews, /Menu & Stock/);
  assert.match(routeViews, /Tables & QR Codes/);
  assert.match(routeViews, /Revenue & Audit/);
});

test("generateQrCodeMatrix passes full ISO/IEC 18004 round-trip decode (format, alignment, version, RS syndromes, UTF-8)", () => {
  const ALIGN = [
    [],
    [],
    [6, 18],
    [6, 22],
    [6, 26],
    [6, 30],
    [6, 34],
    [6, 22, 38],
    [6, 24, 42],
    [6, 26, 46],
    [6, 28, 50],
    [6, 30, 54],
    [6, 32, 58],
    [6, 34, 62],
    [6, 26, 46, 66],
    [6, 26, 48, 70],
    [6, 26, 50, 74],
    [6, 30, 54, 78],
    [6, 30, 56, 82],
    [6, 30, 58, 86],
    [6, 34, 62, 90],
  ];
  const SPECS = [
    null,
    [26, 7, 1, 19, 0, 0],
    [44, 10, 1, 34, 0, 0],
    [70, 15, 1, 55, 0, 0],
    [100, 20, 1, 80, 0, 0],
    [134, 26, 1, 108, 0, 0],
    [172, 18, 2, 68, 0, 0],
    [196, 20, 2, 78, 0, 0],
    [242, 24, 2, 97, 0, 0],
    [292, 30, 2, 116, 0, 0],
    [346, 18, 2, 68, 2, 69],
    [404, 20, 4, 81, 0, 0],
    [466, 24, 2, 92, 2, 93],
    [532, 26, 4, 107, 0, 0],
    [581, 30, 3, 115, 1, 116],
    [655, 22, 5, 87, 1, 88],
    [733, 24, 5, 98, 1, 99],
    [815, 28, 1, 107, 5, 108],
    [901, 30, 5, 120, 1, 121],
    [991, 28, 3, 113, 4, 114],
    [1085, 28, 3, 107, 5, 108],
  ];

  const gfExp = new Uint8Array(512);
  const gfLog = new Uint8Array(256);
  for (let i = 0, x = 1; i < 255; i += 1) {
    gfExp[i] = x;
    gfLog[x] = i;
    x <<= 1;
    if (x & 0x100) x ^= 0x11d;
  }
  for (let i = 255; i < 512; i += 1) gfExp[i] = gfExp[i - 255];

  const polyRem = (val, poly, deg) => {
    let r = val;
    for (let bit = 18; bit >= deg; bit -= 1) {
      if ((r >>> bit) & 1) r ^= poly << (bit - deg);
    }
    return r;
  };

  const maskBit = (mask, r, c) => {
    switch (mask) {
      case 0: return (r + c) % 2 === 0;
      case 1: return r % 2 === 0;
      case 2: return c % 3 === 0;
      case 3: return (r + c) % 3 === 0;
      case 4: return (Math.floor(r / 2) + Math.floor(c / 3)) % 2 === 0;
      case 5: return ((r * c) % 2) + ((r * c) % 3) === 0;
      case 6: return (((r * c) % 2) + ((r * c) % 3)) % 2 === 0;
      default: return (((r + c) % 2) + ((r * c) % 3)) % 2 === 0;
    }
  };

  const decodeAndVerify = (payload) => {
    const { version, size, modules } = generateQrCodeMatrix(payload);

    // 1. Fixed dark module.
    assert.equal(modules[4 * version + 9][8], true, `v${version} dark module`);

    // 2. Both format info copies match and pass BCH(15,5) after XOR 0x5412.
    let fmt1 = 0;
    const fmt1Coords = [
      [8, 0], [8, 1], [8, 2], [8, 3], [8, 4], [8, 5], [8, 7], [8, 8], [7, 8],
      [5, 8], [4, 8], [3, 8], [2, 8], [1, 8], [0, 8],
    ];
    for (const [r, c] of fmt1Coords) fmt1 = (fmt1 << 1) | (modules[r][c] ? 1 : 0);

    let fmt2 = 0;
    for (let i = 0; i < 7; i += 1) {
      fmt2 = (fmt2 << 1) | (modules[size - 1 - i][8] ? 1 : 0);
    }
    for (let i = 0; i < 8; i += 1) {
      fmt2 = (fmt2 << 1) | (modules[8][size - 8 + i] ? 1 : 0);
    }
    assert.equal(fmt1, fmt2, `v${version} format copies mismatch`);
    const unmaskedFmt = fmt1 ^ 0x5412;
    assert.equal(polyRem(unmaskedFmt, 0b10100110111, 10), 0, `v${version} format BCH`);
    const eccBits = (unmaskedFmt >>> 13) & 0x3;
    const mask = (unmaskedFmt >>> 10) & 0x7;
    assert.equal(eccBits, 0b01, `v${version} ECC Level L indicator`);

    // 3. Every alignment pattern (including row 6 & col 6 on V7+) is exact 5x5.
    const reserved = Array.from({ length: size }, () => Array(size).fill(false));
    const markRect = (r0, c0, h, w) => {
      for (let r = Math.max(0, r0); r < Math.min(size, r0 + h); r += 1) {
        for (let c = Math.max(0, c0); c < Math.min(size, c0 + w); c += 1) {
          reserved[r][c] = true;
        }
      }
    };
    markRect(0, 0, 9, 9);
    markRect(0, size - 8, 9, 8);
    markRect(size - 8, 0, 8, 9);
    for (let i = 8; i < size - 8; i += 1) {
      reserved[6][i] = true;
      reserved[i][6] = true;
    }
    for (const rc of ALIGN[version]) {
      for (const cc of ALIGN[version]) {
        const overlapsFinder =
          (rc === 6 && cc === 6) ||
          (rc === 6 && cc === size - 7) ||
          (rc === size - 7 && cc === 6);
        if (overlapsFinder) continue;
        for (let dy = -2; dy <= 2; dy += 1) {
          for (let dx = -2; dx <= 2; dx += 1) {
            const expectedDark = Math.max(Math.abs(dy), Math.abs(dx)) !== 1;
            assert.equal(
              modules[rc + dy][cc + dx],
              expectedDark,
              `v${version} alignment (${rc},${cc}) offset (${dy},${dx})`,
            );
            reserved[rc + dy][cc + dx] = true;
          }
        }
      }
    }

    // 4. Version info for V7+ matches and passes BCH(18,6).
    if (version >= 7) {
      let vA = 0;
      let vB = 0;
      for (let i = 17; i >= 0; i -= 1) {
        const a = size - 11 + (i % 3);
        const b = Math.floor(i / 3);
        vA = (vA << 1) | (modules[b][a] ? 1 : 0);
        vB = (vB << 1) | (modules[a][b] ? 1 : 0);
        reserved[b][a] = true;
        reserved[a][b] = true;
      }
      assert.equal(vA, vB, `v${version} version info copies mismatch`);
      assert.equal(polyRem(vA, 0b1111100100101, 12), 0, `v${version} version BCH`);
      assert.equal(vA >>> 12, version, `v${version} decoded version mismatch`);
    }

    // 5. Read & unmask codewords.
    const [totalCw, ecPerBlock, g1B, g1D, g2B, g2D] = SPECS[version];
    const bits = [];
    let upward = true;
    for (let col = size - 1; col >= 1; col -= 2) {
      if (col === 6) col = 5;
      for (let step = 0; step < size; step += 1) {
        const r = upward ? size - 1 - step : step;
        for (let dx = 0; dx < 2; dx += 1) {
          const c = col - dx;
          if (reserved[r][c]) continue;
          const dark = modules[r][c] !== maskBit(mask, r, c);
          bits.push(dark ? 1 : 0);
        }
      }
      upward = !upward;
    }
    const raw = new Uint8Array(totalCw);
    for (let i = 0; i < totalCw; i += 1) {
      let b = 0;
      for (let j = 0; j < 8; j += 1) b = (b << 1) | bits[i * 8 + j];
      raw[i] = b;
    }

    // 6. De-interleave & verify RS syndromes == 0 on every block.
    const blocks = [];
    for (let i = 0; i < g1B; i += 1) blocks.push({ d: new Uint8Array(g1D), e: new Uint8Array(ecPerBlock) });
    for (let i = 0; i < g2B; i += 1) blocks.push({ d: new Uint8Array(g2D), e: new Uint8Array(ecPerBlock) });
    let idx = 0;
    for (let col = 0; col < Math.max(g1D, g2D); col += 1) {
      for (const blk of blocks) {
        if (col < blk.d.length) blk.d[col] = raw[idx++];
      }
    }
    for (let col = 0; col < ecPerBlock; col += 1) {
      for (const blk of blocks) blk.e[col] = raw[idx++];
    }
    for (let bi = 0; bi < blocks.length; bi += 1) {
      const cw = new Uint8Array([...blocks[bi].d, ...blocks[bi].e]);
      for (let s = 0; s < ecPerBlock; s += 1) {
        let acc = 0;
        for (let k = 0; k < cw.length; k += 1) {
          acc = (acc === 0 ? 0 : gfExp[gfLog[acc] + s]) ^ cw[k];
        }
        assert.equal(acc, 0, `v${version} block ${bi} RS syndrome ${s} non-zero`);
      }
    }

    // 7. Decode Byte-mode UTF-8 payload.
    const dataBits = [];
    for (const blk of blocks) {
      for (const byte of blk.d) {
        for (let b = 7; b >= 0; b -= 1) dataBits.push((byte >>> b) & 1);
      }
    }
    const readBits = (pos, len) => {
      let v = 0;
      for (let i = 0; i < len; i += 1) v = (v << 1) | dataBits[pos + i];
      return v;
    };
    const mode = readBits(0, 4);
    assert.equal(mode, 0b0100, `v${version} Byte mode`);
    const countBits = version <= 9 ? 8 : 16;
    const len = readBits(4, countBits);
    const out = new Uint8Array(len);
    for (let i = 0; i < len; i += 1) out[i] = readBits(4 + countBits + i * 8, 8);
    assert.equal(new TextDecoder().decode(out), payload, `v${version} round-trip mismatch`);
  };

  // V2 (short demo URL), V7 (row-6/col-6 alignment + version info), V12 (live table JWT URL), V15, V20.
  decodeAndVerify("https://localhost/qr/demo-token");
  decodeAndVerify("https://192.168.1.11/qr/" + "A".repeat(120));
  decodeAndVerify(
    "https://192.168.1.11/qr/eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9." +
      "eyJ0eXAiOiJ0YWJsZV9xciIsInRlbmFudF9pZCI6IjM4MmNiZDI3LTQxMzUtNTVkZS04NDFjLTlmNjljNGQzN2Q2OSIsInRhYmxlX2lkIjoiMDAwMDAwMDAtMDAwMC00MDAwLTgwMDAtMDAwMDAwMDAwMTA1IiwidGFibGVfbnVtYmVyIjo1LCJxcl92ZXJzaW9uIjoxfQ." +
      "abcDEF1234567890_xyzABC-9876543210",
  );
  decodeAndVerify("https://192.168.1.11/qr/" + "B".repeat(480));
  decodeAndVerify("https://192.168.1.11/qr/" + "C".repeat(800));
});
