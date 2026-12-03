# Billing & Reports API Contract Draft (`billing-reports-service`)

> **Owner:** `@aydin-eng` · **Frontend Consumer:** `@Metehan29` (`/cashier`, `/manager`)  
> **Internal Port:** `8004` · **External Prefixes:** `/api/v1/bills`, `/api/v1/reports`  
> **Requirements:** `FR-2`, `FR-9`, `US-4`, `US-5`, `NFR-8`, `NFR-11`, Scenario 2 (Main + Alt Flows A & B)  
> **Status:** **Frozen & consolidated into [`docs/api-contract.md`](./api-contract.md) (Section 6).** Kept as Day 01 draft history — do not edit endpoints here; treat [`docs/api-contract.md`](./api-contract.md) as the single source of truth.

---

## Common Headers & Auth

- `Authorization: Bearer <access_token>` (required on all endpoints; tenant is extracted from JWT `tenant_id` and enforced via PostgreSQL RLS `SET LOCAL app.tenant_id`).
- Monetary values are returned as decimal strings (e.g., `"145.50"`) to avoid floating-point rounding drift in JavaScript/TypeScript.
- Timestamps are ISO 8601 UTC (`2026-12-14T18:30:00Z`).

---

## 1. List Active Open Table Bills (`FR-2`, `/cashier`)

`GET /api/v1/bills/active`  
**Allowed Roles:** `cashier`, `manager`

### Response `200 OK`
```json
{
  "tables": [
    {
      "table_id": "uuid",
      "table_number": 5,
      "table_name": "Table 5",
      "table_status": "occupied",
      "open_order_count": 2,
      "unready_order_count": 0,
      "can_close": true,
      "subtotal": "450.00",
      "tax_rate": "0.10",
      "tax_amount": "45.00",
      "grand_total": "495.00",
      "currency": "TRY",
      "last_order_at": "2026-12-14T18:15:00Z"
    }
  ]
}
```

---

## 2. Preview Digital Check for a Table (`FR-2`, `/cashier`, `/waiter`)

`GET /api/v1/bills/table/{table_id}`  
**Allowed Roles:** `cashier`, `waiter`, `manager`

### Response `200 OK`
```json
{
  "table_id": "uuid",
  "table_number": 5,
  "table_name": "Table 5",
  "table_status": "occupied",
  "can_close": true,
  "blocking_orders": [],
  "orders": [
    {
      "order_id": "uuid",
      "source": "qr",
      "status": "ready",
      "created_at": "2026-12-14T18:05:00Z"
    }
  ],
  "items": [
    {
      "menu_item_id": "uuid",
      "name": "Adana Kebap",
      "quantity": 2,
      "unit_price": "180.00",
      "line_total": "360.00"
    },
    {
      "menu_item_id": "uuid",
      "name": "Ayran",
      "quantity": 3,
      "unit_price": "30.00",
      "line_total": "90.00"
    }
  ],
  "subtotal": "450.00",
  "tax_rate": "0.10",
  "tax_amount": "45.00",
  "grand_total": "495.00",
  "currency": "TRY"
}
```

### Error Responses
- `404 Not Found`: Table does not exist in caller's tenant.

---

## 3. Close Table Bill (`FR-2`, Scenario 2 Main + Alt Flows A & B)

`POST /api/v1/bills/close`  
**Allowed Roles:** `cashier` **only** (Scenario 2 Alt Flow B: any other role receives `403 Forbidden`).

### Request Body
```json
{
  "table_id": "uuid",
  "payment_method": "card"
}
```
- `payment_method`: `"cash" | "card"`

### Response `201 Created`
```json
{
  "bill_id": "uuid",
  "tenant_id": "uuid",
  "table_id": "uuid",
  "table_number": 5,
  "cashier_user_id": "uuid",
  "payment_method": "card",
  "subtotal": "450.00",
  "tax_rate": "0.10",
  "tax_amount": "45.00",
  "grand_total": "495.00",
  "currency": "TRY",
  "closed_order_ids": ["uuid-1", "uuid-2"],
  "closed_at": "2026-12-14T18:30:00Z"
}
```

### Side Effects (Atomic Transaction + Events)
1. Marks all unpaid orders on `table_id` as `paid` and links them to `bill_id`.
2. Resets table status to `empty` (Green).
3. Persists `BILL_CLOSED` record in `audit_logs` (`tenant_id`, `cashier_user_id`, `bill_id`, `grand_total`, `timestamp`).
4. Publishes `table_status_changed` to Redis channel `tenant:{tenant_id}:tables`:
   ```json
   {
     "event": "table_status_changed",
     "tenant_id": "uuid",
     "table_id": "uuid",
     "table_number": 5,
     "status": "empty",
     "timestamp": "2026-12-14T18:30:00Z"
   }
   ```

### Error Responses
- `403 Forbidden` (**Scenario 2 Alt Flow B**):
  ```json
  { "detail": "Only users with the cashier role can close a table bill." }
  ```
- `409 Conflict` (**Scenario 2 Alt Flow A — unready orders**):
  ```json
  {
    "detail": "Cannot close bill while table has orders not yet Ready or Delivered.",
    "blocking_order_ids": ["uuid-3"]
  }
  ```
- `409 Conflict` (**No open orders / concurrent double-close**):
  ```json
  { "detail": "No open unpaid orders found for this table." }
  ```

---

## 4. Closed Bill History (`FR-2`, `/cashier`, `/manager`)

`GET /api/v1/bills/history?from=2026-12-01&to=2026-12-31&limit=50&offset=0`  
**Allowed Roles:** `cashier`, `manager`

### Response `200 OK`
```json
{
  "total": 42,
  "items": [
    {
      "bill_id": "uuid",
      "table_number": 5,
      "payment_method": "card",
      "subtotal": "450.00",
      "tax_amount": "45.00",
      "grand_total": "495.00",
      "currency": "TRY",
      "cashier_user_id": "uuid",
      "closed_at": "2026-12-14T18:30:00Z"
    }
  ]
}
```

---

## 5. Revenue & Top Items Report (`FR-9`, `/manager`)

`GET /api/v1/reports/revenue?from=2026-12-01&to=2026-12-31`  
**Allowed Roles:** `manager` **only**

### Response `200 OK`
```json
{
  "from": "2026-12-01",
  "to": "2026-12-31",
  "currency": "TRY",
  "summary": {
    "total_revenue": "12450.00",
    "total_subtotal": "11318.18",
    "total_tax": "1131.82",
    "closed_bill_count": 28,
    "average_bill_value": "444.64",
    "payment_breakdown": {
      "cash": "4200.00",
      "card": "8250.00"
    }
  },
  "daily_series": [
    {
      "date": "2026-12-14",
      "revenue": "3210.00",
      "bill_count": 7
    }
  ],
  "top_items": [
    {
      "menu_item_id": "uuid",
      "name": "Adana Kebap",
      "quantity_sold": 45,
      "total_revenue": "8100.00"
    }
  ]
}
```

### Error Responses
- `400 Bad Request`: Invalid date format or `from > to`.
- `403 Forbidden`: Non-manager caller.

---

## 6. Frontend Consumer Expectations & Review (`@Metehan29` — Day 01)

Reviewed from the perspective of `/cashier` (Day 19), `/manager` (Day 20), and `/waiter` (Day 15–16) UI requirements:

1. **Overall Approval:** Decimal string formatting (`"495.00"`), ISO 8601 UTC timestamps, role gating (`403` Alt Flow B), and `table_status_changed` (`"empty"`) WebSocket side effects align cleanly with the planned React/TypeScript store.
2. **`blocking_orders` Element Schema (`GET /api/v1/bills/table/{table_id}`):**
   - Please confirm each element in `blocking_orders` uses `{ "order_id": "uuid", "status": "pending" | "preparing", "created_at": "..." }` so `/cashier` can display which specific orders block bill closing before the cashier submits `POST /api/v1/bills/close` (Scenario 2 Alt Flow A).
3. **Printable Check Modal Data (`POST /api/v1/bills/close` & History):**
   - `/cashier` needs a printable itemized check immediately after closing a bill and from the closed bill history list. Either include `items` + `table_name` in the `201 Created` response of `POST /api/v1/bills/close` (or expose `GET /api/v1/bills/{bill_id}`), and confirm whether restaurant display name comes from `GET /api/v1/auth/me` so the receipt header does not require an extra endpoint.
4. **Revenue Chart Date Boundaries (`GET /api/v1/reports/revenue`):**
   - Please confirm `from` and `to` (`YYYY-MM-DD`) are **inclusive** calendar dates and whether `daily_series` is sorted ascending by `date` (either zero-filled for empty days or sparse — `/manager` chart adapter will match whichever convention is frozen in `docs/api-contract.md`).
5. **Real-Time Cashier Refresh:**
   - `/cashier` will subscribe to `tenant:{tenant_id}:tables` (and `tenant:{tenant_id}:kds` for `order_ready`) so `can_close` and active open bill totals refresh automatically when kitchen orders become `ready`.
