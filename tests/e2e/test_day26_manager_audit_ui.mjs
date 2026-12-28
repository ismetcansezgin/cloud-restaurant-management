import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import {
  AUDIT_CSV_HEADERS,
  PREVIEW_AUDIT_LOGS,
  buildAuditLogsCsv,
  filterAuditLogEntries,
} from "../../frontend/src/lib/managerDashboard.ts";

const __dirname = fileURLToPath(new URL(".", import.meta.url));
const repoRoot = resolve(__dirname, "../..");

test("filterAuditLogEntries filters by action and case-insensitive search text", () => {
  assert.equal(filterAuditLogEntries(PREVIEW_AUDIT_LOGS).length, 3);

  const byAction = filterAuditLogEntries(PREVIEW_AUDIT_LOGS, {
    action: "bill_closed",
  });
  assert.equal(byAction.length, 1);
  assert.equal(byAction[0].action, "BILL_CLOSED");

  const byMetadata = filterAuditLogEntries(PREVIEW_AUDIT_LOGS, {
    search: "lunch restock",
  });
  assert.equal(byMetadata.length, 1);
  assert.equal(byMetadata[0].action, "STOCK_UPDATED");

  const byEntity = filterAuditLogEntries(PREVIEW_AUDIT_LOGS, {
    search: "9101",
  });
  assert.equal(byEntity.length, 1);
  assert.equal(byEntity[0].entity_type, "bill");

  const combinedMiss = filterAuditLogEntries(PREVIEW_AUDIT_LOGS, {
    action: "BILL_CLOSED",
    search: "restock",
  });
  assert.equal(combinedMiss.length, 0);
});

test("buildAuditLogsCsv emits exact backend header parity and RFC 4180 escaped metadata", () => {
  const csv = buildAuditLogsCsv([
    {
      ...PREVIEW_AUDIT_LOGS[0],
      metadata: { note: 'split "check", table 3', grand_total: "495.00" },
    },
  ]);

  const lines = csv.trimEnd().split("\n");
  assert.equal(lines.length, 2);
  assert.equal(lines[0], AUDIT_CSV_HEADERS.join(","));
  assert.match(lines[1], /"\{""note"":""split \\""check\\"", table 3"",""grand_total"":""495\.00""\}"/);
  assert.ok(lines[1].includes("BILL_CLOSED"));
});

test("ManagerRevenueAuditTab exposes filter, search, retention badge, and CSV export controls", () => {
  const tabSource = readFileSync(
    resolve(
      repoRoot,
      "frontend/src/components/manager/ManagerRevenueAuditTab.tsx",
    ),
    "utf8",
  );
  for (const testId of [
    "manager-audit-retention-badge",
    "manager-audit-search",
    "manager-audit-action-filter",
    "manager-audit-clear-filters",
    "manager-audit-export-csv",
    "manager-audit-showing",
  ]) {
    assert.ok(tabSource.includes(testId), `Missing data-testid: ${testId}`);
  }
  assert.ok(tabSource.includes("12-Month Retention (NFR-11)"));
});
