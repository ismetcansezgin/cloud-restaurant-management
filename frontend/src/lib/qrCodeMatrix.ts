/**
 * Zero-dependency ISO/IEC 18004 QR Code Model 2 encoder (Byte mode, ECC Level L, Versions 1–20).
 * Supports up to 858 UTF-8 bytes — plenty for signed table `/qr/<jwt>` URLs.
 */

export interface QrCodeMatrix {
  version: number;
  size: number;
  modules: boolean[][];
}

export interface QrSvgRenderOptions {
  quietZone?: number;
  title?: string;
  subtitle?: string;
}

interface EccBlockSpec {
  totalCodewords: number;
  ecPerBlock: number;
  g1Blocks: number;
  g1DataCodewords: number;
  g2Blocks: number;
  g2DataCodewords: number;
}

// ISO/IEC 18004 ECC Level L specs for Versions 1..20 (index 0 unused).
const ECC_L_SPECS: readonly (EccBlockSpec | null)[] = [
  null,
  { totalCodewords: 26, ecPerBlock: 7, g1Blocks: 1, g1DataCodewords: 19, g2Blocks: 0, g2DataCodewords: 0 },
  { totalCodewords: 44, ecPerBlock: 10, g1Blocks: 1, g1DataCodewords: 34, g2Blocks: 0, g2DataCodewords: 0 },
  { totalCodewords: 70, ecPerBlock: 15, g1Blocks: 1, g1DataCodewords: 55, g2Blocks: 0, g2DataCodewords: 0 },
  { totalCodewords: 100, ecPerBlock: 20, g1Blocks: 1, g1DataCodewords: 80, g2Blocks: 0, g2DataCodewords: 0 },
  { totalCodewords: 134, ecPerBlock: 26, g1Blocks: 1, g1DataCodewords: 108, g2Blocks: 0, g2DataCodewords: 0 },
  { totalCodewords: 172, ecPerBlock: 18, g1Blocks: 2, g1DataCodewords: 68, g2Blocks: 0, g2DataCodewords: 0 },
  { totalCodewords: 196, ecPerBlock: 20, g1Blocks: 2, g1DataCodewords: 78, g2Blocks: 0, g2DataCodewords: 0 },
  { totalCodewords: 242, ecPerBlock: 24, g1Blocks: 2, g1DataCodewords: 97, g2Blocks: 0, g2DataCodewords: 0 },
  { totalCodewords: 292, ecPerBlock: 30, g1Blocks: 2, g1DataCodewords: 116, g2Blocks: 0, g2DataCodewords: 0 },
  { totalCodewords: 346, ecPerBlock: 18, g1Blocks: 2, g1DataCodewords: 68, g2Blocks: 2, g2DataCodewords: 69 },
  { totalCodewords: 404, ecPerBlock: 20, g1Blocks: 4, g1DataCodewords: 81, g2Blocks: 0, g2DataCodewords: 0 },
  { totalCodewords: 466, ecPerBlock: 24, g1Blocks: 2, g1DataCodewords: 92, g2Blocks: 2, g2DataCodewords: 93 },
  { totalCodewords: 532, ecPerBlock: 26, g1Blocks: 4, g1DataCodewords: 107, g2Blocks: 0, g2DataCodewords: 0 },
  { totalCodewords: 581, ecPerBlock: 30, g1Blocks: 3, g1DataCodewords: 115, g2Blocks: 1, g2DataCodewords: 116 },
  { totalCodewords: 655, ecPerBlock: 22, g1Blocks: 5, g1DataCodewords: 87, g2Blocks: 1, g2DataCodewords: 88 },
  { totalCodewords: 733, ecPerBlock: 24, g1Blocks: 5, g1DataCodewords: 98, g2Blocks: 1, g2DataCodewords: 99 },
  { totalCodewords: 815, ecPerBlock: 28, g1Blocks: 1, g1DataCodewords: 107, g2Blocks: 5, g2DataCodewords: 108 },
  { totalCodewords: 901, ecPerBlock: 30, g1Blocks: 5, g1DataCodewords: 120, g2Blocks: 1, g2DataCodewords: 121 },
  { totalCodewords: 991, ecPerBlock: 28, g1Blocks: 3, g1DataCodewords: 113, g2Blocks: 4, g2DataCodewords: 114 },
  { totalCodewords: 1085, ecPerBlock: 28, g1Blocks: 3, g1DataCodewords: 107, g2Blocks: 5, g2DataCodewords: 108 },
];

// Alignment pattern center coordinates for Versions 1..20 (ISO/IEC 18004 Annex E).
const ALIGNMENT_PATTERNS: readonly (readonly number[])[] = [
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

// Precompute GF(256) log/exp tables with primitive polynomial 0x11D.
const GF_EXP = new Uint8Array(512);
const GF_LOG = new Uint8Array(256);
(() => {
  let x = 1;
  for (let i = 0; i < 255; i += 1) {
    GF_EXP[i] = x;
    GF_LOG[x] = i;
    x <<= 1;
    if (x & 0x100) {
      x ^= 0x11d;
    }
  }
  for (let i = 255; i < 512; i += 1) {
    GF_EXP[i] = GF_EXP[i - 255];
  }
})();

function gfMul(a: number, b: number): number {
  if (a === 0 || b === 0) return 0;
  return GF_EXP[GF_LOG[a] + GF_LOG[b]];
}

function buildRsGenerator(degree: number): Uint8Array {
  let poly = new Uint8Array([1]);
  for (let i = 0; i < degree; i += 1) {
    const next = new Uint8Array(poly.length + 1);
    const root = GF_EXP[i];
    for (let j = 0; j < poly.length; j += 1) {
      next[j] ^= poly[j];
      next[j + 1] ^= gfMul(poly[j], root);
    }
    poly = next;
  }
  return poly;
}

function computeRsRemainder(data: Uint8Array, ecCount: number): Uint8Array {
  const gen = buildRsGenerator(ecCount);
  const rem = new Uint8Array(ecCount);
  for (let i = 0; i < data.length; i += 1) {
    const factor = data[i] ^ rem[0];
    rem.copyWithin(0, 1);
    rem[ecCount - 1] = 0;
    if (factor !== 0) {
      for (let j = 0; j < ecCount; j += 1) {
        rem[j] ^= gfMul(gen[j + 1], factor);
      }
    }
  }
  return rem;
}

function totalDataCapacity(spec: EccBlockSpec): number {
  return spec.g1Blocks * spec.g1DataCodewords + spec.g2Blocks * spec.g2DataCodewords;
}

function pickVersion(byteLength: number): number {
  for (let version = 1; version <= 20; version += 1) {
    const spec = ECC_L_SPECS[version];
    if (!spec) continue;
    const countBits = version <= 9 ? 8 : 16;
    const headerBits = 4 + countBits;
    const totalBitsNeeded = headerBits + byteLength * 8;
    const dataCapBytes = totalDataCapacity(spec);
    if (totalBitsNeeded <= dataCapBytes * 8) {
      return version;
    }
  }
  throw new Error(
    `QR payload too long (${byteLength} bytes). Maximum supported capacity is 858 bytes.`,
  );
}

function encodeDataCodewords(bytes: Uint8Array, version: number, spec: EccBlockSpec): Uint8Array {
  const dataCap = totalDataCapacity(spec);
  const bits: number[] = [];

  const pushBits = (value: number, length: number) => {
    for (let i = length - 1; i >= 0; i -= 1) {
      bits.push((value >>> i) & 1);
    }
  };

  // Byte mode indicator: 0100.
  pushBits(0b0100, 4);
  const countBits = version <= 9 ? 8 : 16;
  pushBits(bytes.length, countBits);
  for (let i = 0; i < bytes.length; i += 1) {
    pushBits(bytes[i], 8);
  }

  // Terminator (up to 4 zero bits).
  const maxBits = dataCap * 8;
  const termLen = Math.min(4, maxBits - bits.length);
  pushBits(0, termLen);

  // Pad to byte boundary.
  while (bits.length % 8 !== 0) {
    bits.push(0);
  }

  const codewords = new Uint8Array(dataCap);
  const byteCount = bits.length / 8;
  for (let i = 0; i < byteCount; i += 1) {
    let b = 0;
    for (let j = 0; j < 8; j += 1) {
      b = (b << 1) | bits[i * 8 + j];
    }
    codewords[i] = b;
  }

  // Alternating pad bytes 0xEC, 0x11.
  let padToggle = true;
  for (let i = byteCount; i < dataCap; i += 1) {
    codewords[i] = padToggle ? 0xec : 0x11;
    padToggle = !padToggle;
  }

  return codewords;
}

function interleaveCodewords(data: Uint8Array, spec: EccBlockSpec): Uint8Array {
  const dataBlocks: Uint8Array[] = [];
  const ecBlocks: Uint8Array[] = [];
  let offset = 0;

  for (let i = 0; i < spec.g1Blocks; i += 1) {
    const block = data.slice(offset, offset + spec.g1DataCodewords);
    offset += spec.g1DataCodewords;
    dataBlocks.push(block);
    ecBlocks.push(computeRsRemainder(block, spec.ecPerBlock));
  }
  for (let i = 0; i < spec.g2Blocks; i += 1) {
    const block = data.slice(offset, offset + spec.g2DataCodewords);
    offset += spec.g2DataCodewords;
    dataBlocks.push(block);
    ecBlocks.push(computeRsRemainder(block, spec.ecPerBlock));
  }

  const result = new Uint8Array(spec.totalCodewords);
  let outIdx = 0;
  const maxDataLen = Math.max(spec.g1DataCodewords, spec.g2DataCodewords);
  for (let col = 0; col < maxDataLen; col += 1) {
    for (const block of dataBlocks) {
      if (col < block.length) {
        result[outIdx] = block[col];
        outIdx += 1;
      }
    }
  }
  for (let col = 0; col < spec.ecPerBlock; col += 1) {
    for (const block of ecBlocks) {
      result[outIdx] = block[col];
      outIdx += 1;
    }
  }
  return result;
}

function bchRemainder(value: number, poly: number, degree: number): number {
  let rem = value << degree;
  const topBit = 1 << degree;
  for (let bit = 18; bit >= degree; bit -= 1) {
    if ((rem >>> bit) & 1) {
      rem ^= poly << (bit - degree);
    }
  }
  return rem & (topBit - 1);
}

function computeFormatBits(maskIndex: number): number {
  // ECC Level L indicator = 01 (bits 4..3), maskIndex (bits 2..0).
  const data = (0b01 << 3) | (maskIndex & 0x7);
  const bch = bchRemainder(data, 0b10100110111, 10);
  return ((data << 10) | bch) ^ 0x5412;
}

function computeVersionBits(version: number): number {
  const bch = bchRemainder(version, 0b1111100100101, 12);
  return (version << 12) | bch;
}

function createEmptyGrid(size: number): boolean[][] {
  return Array.from({ length: size }, () => Array<boolean>(size).fill(false));
}

function placeFunctionPatterns(
  version: number,
  size: number,
): { modules: boolean[][]; reserved: boolean[][] } {
  const modules = createEmptyGrid(size);
  const reserved = createEmptyGrid(size);

  const setModule = (row: number, col: number, dark: boolean) => {
    modules[row][col] = dark;
    reserved[row][col] = true;
  };

  const drawFinder = (top: number, left: number) => {
    for (let dy = -1; dy <= 7; dy += 1) {
      for (let dx = -1; dx <= 7; dx += 1) {
        const r = top + dy;
        const c = left + dx;
        if (r < 0 || r >= size || c < 0 || c >= size) continue;
        const inOuter = dy >= 0 && dy <= 6 && dx >= 0 && dx <= 6;
        const onBorder = inOuter && (dy === 0 || dy === 6 || dx === 0 || dx === 6);
        const inCore = dy >= 2 && dy <= 4 && dx >= 2 && dx <= 4;
        setModule(r, c, onBorder || inCore);
      }
    }
  };

  drawFinder(0, 0);
  drawFinder(0, size - 7);
  drawFinder(size - 7, 0);

  // Timing patterns.
  for (let i = 8; i < size - 8; i += 1) {
    const dark = i % 2 === 0;
    if (!reserved[6][i]) setModule(6, i, dark);
    if (!reserved[i][6]) setModule(i, 6, dark);
  }

  // Alignment patterns (skip only the 3 corners overlapping finder patterns).
  const coords = ALIGNMENT_PATTERNS[version];
  for (const rCenter of coords) {
    for (const cCenter of coords) {
      const overlapsFinder =
        (rCenter === 6 && cCenter === 6) ||
        (rCenter === 6 && cCenter === size - 7) ||
        (rCenter === size - 7 && cCenter === 6);
      if (overlapsFinder) continue;
      for (let dy = -2; dy <= 2; dy += 1) {
        for (let dx = -2; dx <= 2; dx += 1) {
          const dist = Math.max(Math.abs(dy), Math.abs(dx));
          setModule(rCenter + dy, cCenter + dx, dist !== 1);
        }
      }
    }
  }

  // Dark module.
  setModule(4 * version + 9, 8, true);

  // Reserve format info strips.
  for (let i = 0; i < 9; i += 1) {
    reserved[8][i] = true;
    reserved[i][8] = true;
  }
  for (let i = 0; i < 8; i += 1) {
    reserved[8][size - 1 - i] = true;
  }
  for (let i = 0; i < 7; i += 1) {
    reserved[size - 1 - i][8] = true;
  }

  // Version info for Versions 7+.
  if (version >= 7) {
    const vBits = computeVersionBits(version);
    for (let i = 0; i < 18; i += 1) {
      const dark = ((vBits >>> i) & 1) === 1;
      const a = size - 11 + (i % 3);
      const b = Math.floor(i / 3);
      setModule(b, a, dark);
      setModule(a, b, dark);
    }
  }

  return { modules, reserved };
}

function placeDataModules(
  modules: boolean[][],
  reserved: boolean[][],
  codewords: Uint8Array,
): void {
  const size = modules.length;
  const totalBits = codewords.length * 8;
  let bitIdx = 0;
  let upward = true;

  for (let col = size - 1; col >= 1; col -= 2) {
    if (col === 6) {
      col = 5;
    }
    for (let step = 0; step < size; step += 1) {
      const row = upward ? size - 1 - step : step;
      for (let dx = 0; dx < 2; dx += 1) {
        const c = col - dx;
        if (reserved[row][c]) continue;
        let dark = false;
        if (bitIdx < totalBits) {
          dark = ((codewords[bitIdx >>> 3] >>> (7 - (bitIdx & 7))) & 1) === 1;
          bitIdx += 1;
        }
        modules[row][c] = dark;
      }
    }
    upward = !upward;
  }
}

function shouldFlipMask(maskIndex: number, row: number, col: number): boolean {
  switch (maskIndex) {
    case 0:
      return (row + col) % 2 === 0;
    case 1:
      return row % 2 === 0;
    case 2:
      return col % 3 === 0;
    case 3:
      return (row + col) % 3 === 0;
    case 4:
      return (Math.floor(row / 2) + Math.floor(col / 3)) % 2 === 0;
    case 5:
      return ((row * col) % 2) + ((row * col) % 3) === 0;
    case 6:
      return (((row * col) % 2) + ((row * col) % 3)) % 2 === 0;
    default:
      return (((row + col) % 2) + ((row * col) % 3)) % 2 === 0;
  }
}

function applyFormatBits(modules: boolean[][], maskIndex: number): void {
  const size = modules.length;
  const bits = computeFormatBits(maskIndex);

  const getBit = (i: number): boolean => ((bits >>> i) & 1) === 1;

  // ISO/IEC 18004 Figure 25 — Copy 1 around top-left finder (bit 14 = MSB, bit 0 = LSB).
  for (let i = 0; i <= 5; i += 1) {
    modules[8][i] = getBit(14 - i);
  }
  modules[8][7] = getBit(8);
  modules[8][8] = getBit(7);
  modules[7][8] = getBit(6);
  for (let i = 0; i <= 5; i += 1) {
    modules[5 - i][8] = getBit(5 - i);
  }

  // Copy 2 — bottom-left column (7 bits, preserving dark module at size - 8)
  // and top-right row (8 bits).
  for (let i = 0; i < 7; i += 1) {
    modules[size - 1 - i][8] = getBit(14 - i);
  }
  for (let i = 0; i < 8; i += 1) {
    modules[8][size - 8 + i] = getBit(7 - i);
  }
}

function computePenalty(modules: boolean[][]): number {
  const size = modules.length;
  let penalty = 0;

  // Rule 1: runs of 5+ identical modules in rows and columns.
  for (let r = 0; r < size; r += 1) {
    let runColor = modules[r][0];
    let runLen = 1;
    for (let c = 1; c < size; c += 1) {
      if (modules[r][c] === runColor) {
        runLen += 1;
      } else {
        if (runLen >= 5) penalty += 3 + (runLen - 5);
        runColor = modules[r][c];
        runLen = 1;
      }
    }
    if (runLen >= 5) penalty += 3 + (runLen - 5);
  }
  for (let c = 0; c < size; c += 1) {
    let runColor = modules[0][c];
    let runLen = 1;
    for (let r = 1; r < size; r += 1) {
      if (modules[r][c] === runColor) {
        runLen += 1;
      } else {
        if (runLen >= 5) penalty += 3 + (runLen - 5);
        runColor = modules[r][c];
        runLen = 1;
      }
    }
    if (runLen >= 5) penalty += 3 + (runLen - 5);
  }

  // Rule 2: 2x2 blocks.
  for (let r = 0; r < size - 1; r += 1) {
    for (let c = 0; c < size - 1; c += 1) {
      const v = modules[r][c];
      if (
        v === modules[r][c + 1] &&
        v === modules[r + 1][c] &&
        v === modules[r + 1][c + 1]
      ) {
        penalty += 3;
      }
    }
  }

  // Rule 4: dark module balance.
  let darkCount = 0;
  for (let r = 0; r < size; r += 1) {
    for (let c = 0; c < size; c += 1) {
      if (modules[r][c]) darkCount += 1;
    }
  }
  const pct = (darkCount * 100) / (size * size);
  penalty += Math.floor(Math.abs(pct - 50) / 5) * 10;

  return penalty;
}

/**
 * Generate a scannable ISO/IEC 18004 QR Code matrix for any UTF-8 string up to 858 bytes.
 */
export function generateQrCodeMatrix(text: string): QrCodeMatrix {
  if (!text || text.length === 0) {
    throw new Error("QR payload cannot be empty.");
  }

  const encoder = new TextEncoder();
  const bytes = encoder.encode(text);
  const version = pickVersion(bytes.length);
  const spec = ECC_L_SPECS[version];
  if (!spec) {
    throw new Error(`Unsupported QR version: ${version}`);
  }

  const data = encodeDataCodewords(bytes, version, spec);
  const interleaved = interleaveCodewords(data, spec);
  const size = 17 + version * 4;

  const { modules: baseModules, reserved } = placeFunctionPatterns(version, size);
  placeDataModules(baseModules, reserved, interleaved);

  let bestPenalty = Number.POSITIVE_INFINITY;
  let bestModules = baseModules;

  for (let mask = 0; mask < 8; mask += 1) {
    const candidate = baseModules.map((row) => [...row]);
    for (let r = 0; r < size; r += 1) {
      for (let c = 0; c < size; c += 1) {
        if (!reserved[r][c] && shouldFlipMask(mask, r, c)) {
          candidate[r][c] = !candidate[r][c];
        }
      }
    }
    applyFormatBits(candidate, mask);
    const penalty = computePenalty(candidate);
    if (penalty < bestPenalty) {
      bestPenalty = penalty;
      bestModules = candidate;
    }
  }

  return { version, size, modules: bestModules };
}

/**
 * Convert a QR boolean matrix into a compact SVG `<path>` `d` attribute.
 */
export function buildQrSvgPathData(
  modules: readonly (readonly boolean[])[],
  quietZone: number = 4,
): string {
  const parts: string[] = [];
  for (let r = 0; r < modules.length; r += 1) {
    const row = modules[r];
    for (let c = 0; c < row.length; c += 1) {
      if (row[c]) {
        parts.push(`M${c + quietZone},${r + quietZone}h1v1h-1z`);
      }
    }
  }
  return parts.join("");
}

function escapeXml(value: string): string {
  return value
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&apos;");
}

/**
 * Render a standalone downloadable/printable SVG string containing the QR code
 * and optional escaped title/subtitle caption.
 */
export function renderQrCodeSvgString(
  text: string,
  options: QrSvgRenderOptions = {},
): string {
  const quietZone = options.quietZone ?? 4;
  const matrix = generateQrCodeMatrix(text);
  const pathData = buildQrSvgPathData(matrix.modules, quietZone);
  const gridSize = matrix.size + quietZone * 2;
  const hasCaption = Boolean(options.title || options.subtitle);
  const captionUnits = hasCaption ? 12 : 0;
  const totalHeight = gridSize + captionUnits;
  const pixelScale = 8;

  const captionLines: string[] = [];
  if (options.title) {
    captionLines.push(
      `<text x="${gridSize / 2}" y="${gridSize + 4.5}" text-anchor="middle" font-family="Arial, sans-serif" font-size="4.2" font-weight="700" fill="#0f172a">${escapeXml(options.title)}</text>`,
    );
  }
  if (options.subtitle) {
    captionLines.push(
      `<text x="${gridSize / 2}" y="${gridSize + 9.2}" text-anchor="middle" font-family="Arial, sans-serif" font-size="3" fill="#475569">${escapeXml(options.subtitle)}</text>`,
    );
  }

  return [
    `<?xml version="1.0" encoding="UTF-8"?>`,
    `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${gridSize} ${totalHeight}" width="${gridSize * pixelScale}" height="${totalHeight * pixelScale}" shape-rendering="crispEdges">`,
    `<rect width="${gridSize}" height="${totalHeight}" fill="#ffffff"/>`,
    `<path d="${pathData}" fill="#000000"/>`,
    ...captionLines,
    `</svg>`,
  ].join("");
}
