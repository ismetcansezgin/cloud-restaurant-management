# REST & WebSocket API Contract (`docs/api-contract.md`)

> **Project:** Cloud-Based Restaurant Order & Kitchen Management System  
> **Phase 1 / Day 01 Scope:** Auth, RBAC, Menu, Table Plan, Stock & Multi-Tenant RLS (`@Nizco07`)  
> **Companion Contracts:** [Billing & Reports Draft](./billing-reports-contract-draft.md) (`@aydin-eng`) · Order, QR Order, KDS & WebSocket sections reserved below for `@ismetcansezgin`.

---

## 1. Global Conventions & Cross-Service Standards

- **External Gateway:** All API and WebSocket traffic passes through Nginx (`TLS 1.3` on `https://localhost`).
- **Base API Prefix:** `/api/v1`
- **Authentication Header:** `Authorization: Bearer <access_token>` (JWT HS256 signed with `JWT_SECRET_KEY`).
- **Tenancy Rule:** `tenant_id` is **never** trusted from client request bodies or query parameters. Every authenticated endpoint extracts `tenant_id` from the verified JWT; every Customer QR endpoint extracts `(tenant_id, table_id)` from the signed QR token.
- **Monetary Representation:** All prices, subtotals, tax amounts, and totals are serialized as decimal strings with 2 decimal places (e.g., `"180.00"`) to prevent IEEE-754 floating-point rounding drift in TypeScript/JavaScript.
- **Timestamps:** ISO 8601 UTC (`YYYY-MM-DDTHH:MM:SSZ`).
- **Error Format:** Standard FastAPI JSON error payload:
  ```json
  {
    "detail": "Human-readable error message"
  }
  ```
- **RBAC Roles:** `waiter`, `chef`, `cashier`, `manager`.
- **Table Status Enum (`FR-5`):**
  - `"empty"` (Green)
  - `"occupied"` (Blue)
  - `"awaiting_order"` (Yellow)
- **Order Status Enum (`FR-1`, `FR-3`, `FR-4`):**
  - `"pending"` / `"preparing"` (KDS active queue)
  - `"ready"` (Chef marked ready)
  - `"delivered"` (Waiter delivered to table)
  - `"cancelled"` (Cancelled prior to delivery; stock restored)
  - `"paid"` (Settled via `billing-reports-service` Close Bill)

---

## 2. PostgreSQL Multi-Tenant RLS Strategy (`NFR-4`, `NFR-11`)

All tenant data resides in PostgreSQL 16 inside a shared schema protected by **Row-Level Security (RLS)** so cross-tenant reads or writes are blocked at the database engine layer even if an application query omits a `WHERE tenant_id = ...` predicate.

### 2.1 Database Role & Privileges
- The application connects using the non-superuser role `restaurant_app` (configured in `DATABASE_URL`).
- `restaurant_app` **must not** have `SUPERUSER` or `BYPASSRLS` attributes.
- Every tenant-scoped table enables both `ENABLE ROW LEVEL SECURITY` and `FORCE ROW LEVEL SECURITY`.

### 2.2 Tenant-Scoped Tables
Every record in the following tables carries `tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE`:
- `users`
- `tables`
- `menu_items`
- `orders`
- `order_items`
- `bills`
- `idempotency_keys`
- `stock_ledger`
- `audit_logs`

*(Only `tenants` is global/non-RLS-filtered so `auth-service` can resolve `tenant_slug → tenant_id` on login.)*

### 2.3 RLS Policy Template
Applied in Alembic migration `002_rls_policies`:

```sql
ALTER TABLE <table_name> ENABLE ROW LEVEL SECURITY;
ALTER TABLE <table_name> FORCE ROW LEVEL SECURITY;

CREATE POLICY tenant_isolation_policy ON <table_name>
  USING (
    tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid
  )
  WITH CHECK (
    tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid
  );
```

- **Fail-Closed Guarantee:** `current_setting('app.tenant_id', true)` returns `NULL` or `''` if unset. Wrapping it in `NULLIF(..., '')` yields `NULL`, and `tenant_id = NULL` evaluates to `UNKNOWN` (denying all rows instead of leaking data or crashing).

### 2.4 Shared Async Session Binding (`services/shared/`)
Every FastAPI request dependency that opens a tenant-scoped `AsyncSession` binds the session variable for the duration of the transaction only:

```python
await session.execute(
    text("SELECT set_config('app.tenant_id', :tenant_id, true)"),
    {"tenant_id": str(tenant_id)},
)
```

- Passing `is_local = true` (`SET LOCAL` semantics) scopes `app.tenant_id` strictly to the current transaction, preventing stale tenant context when SQLAlchemy/asyncpg returns connections to the pool.
- **Login Flow Exception:** `POST /api/v1/auth/login` first resolves `tenant_id` from `tenants` by `tenant_slug`, immediately executes `set_config('app.tenant_id', :tenant_id, true)` in the same transaction, and only then queries `users`.

---

## 3. Auth & Staff RBAC API (`auth-service`, Port `8001`, `/api/v1/auth`)

> **Owner:** `@Nizco07` · **Requirements:** `FR-8`, `NFR-4`, `NFR-10`, `NFR-11`

### 3.1 Health & Readiness
- `GET /api/v1/auth/healthz` → `200 OK` `{"status": "ok", "service": "auth-service"}`
- `GET /api/v1/auth/readyz` → `200 OK` (verifies PostgreSQL connectivity) or `503 Service Unavailable`

### 3.2 Login (`FR-8`, `NFR-4`)
`POST /api/v1/auth/login`  
**Auth:** Public (rate-limited per IP + email/tenant)

#### Request Body
```json
{
  "tenant_slug": "bistro-istanbul",
  "email": "waiter1@bistro.local",
  "password": "StrongPassword123!"
}
```

#### Response `200 OK`
```json
{
  "access_token": "eyJhbGciOiJIUzI1NiIs...",
  "refresh_token": "eyJhbGciOiJIUzI1NiIs...",
  "token_type": "bearer",
  "expires_in": 3600,
  "user": {
    "id": "uuid",
    "tenant_id": "uuid",
    "tenant_slug": "bistro-istanbul",
    "full_name": "Ahmet Yilmaz",
    "email": "waiter1@bistro.local",
    "role": "waiter"
  }
}
```

#### JWT Payload Claims
```json
{
  "sub": "user-uuid",
  "tenant_id": "tenant-uuid",
  "role": "waiter",
  "type": "access",
  "jti": "token-uuid",
  "iat": 1796300000,
  "exp": 1796303600
}
```

#### Security & Audit Rules
- Passwords are verified using **Argon2id** (`argon2-cffi`).
- Invalid tenant, inactive user, or wrong password all return identical `401 Unauthorized` (`{"detail": "Invalid email, password, or restaurant code."}`) to prevent user enumeration.
- Repeated failures trigger `429 Too Many Requests` (`{"detail": "Too many failed login attempts. Please try again shortly."}`).
- Writes `LOGIN_SUCCEEDED` or `LOGIN_FAILED` to `audit_logs`.

### 3.3 Refresh Access Token (`FR-8`)
`POST /api/v1/auth/refresh`  
**Auth:** Public (requires valid `refresh_token`)

#### Request Body
```json
{
  "refresh_token": "eyJhbGciOiJIUzI1NiIs..."
}
```

#### Response `200 OK`
```json
{
  "access_token": "eyJhbGciOiJIUzI1NiIs...",
  "refresh_token": "eyJhbGciOiJIUzI1NiIs...",
  "token_type": "bearer",
  "expires_in": 3600
}
```

#### Errors
- `401 Unauthorized`: Expired, revoked, or malformed refresh token.

### 3.4 Current User Profile (`FR-8`, `NFR-10`)
`GET /api/v1/auth/me`  
**Allowed Roles:** `waiter`, `chef`, `cashier`, `manager`

#### Response `200 OK`
```json
{
  "id": "uuid",
  "tenant_id": "uuid",
  "tenant_slug": "bistro-istanbul",
  "tenant_name": "Bistro Istanbul",
  "full_name": "Ahmet Yilmaz",
  "email": "waiter1@bistro.local",
  "role": "waiter",
  "is_active": true
}
```
*(Follows KVKK data minimization `NFR-10`: no phone, national ID, address, or password hash stored/returned.)*

### 3.5 Staff User Management (`FR-8`, `NFR-10`)
**Allowed Roles:** `manager` **only** (all other roles receive `403 Forbidden`).

- **List Staff:** `GET /api/v1/auth/users`
  ```json
  {
    "items": [
      {
        "id": "uuid",
        "full_name": "Ayse Demir",
        "email": "chef@bistro.local",
        "role": "chef",
        "is_active": true,
        "created_at": "2026-12-03T10:00:00Z"
      }
    ]
  }
  ```
- **Create Staff:** `POST /api/v1/auth/users` → `201 Created`
  ```json
  {
    "full_name": "Mehmet Kaya",
    "email": "cashier@bistro.local",
    "role": "cashier",
    "password": "TempPassword123!"
  }
  ```
  - `409 Conflict` if `email` already exists within the tenant.
  - `422 Unprocessable Entity` if `role` is not in `{"waiter", "chef", "cashier", "manager"}`.
- **Deactivate / Anonymize Staff (KVKK `NFR-10`):** `DELETE /api/v1/auth/users/{user_id}` → `200 OK`
  - Soft-deactivates (`is_active = false`) and anonymizes PII (`full_name = "Deleted User"`, `email = "anonymized-<uuid>@redacted.local"`) while retaining `user_id` foreign-key integrity for `bills` and `audit_logs`.

---

## 4. Menu, Stock, Tables & Audit API (`menu-stock-service`, Port `8002`)

> **Owner:** `@Nizco07` · **Requirements:** `FR-6`, `FR-7`, `NFR-11`

### 4.1 Health & Readiness
- `GET /api/v1/menu/healthz` → `200 OK`
- `GET /api/v1/menu/readyz` → `200 OK` (verifies PostgreSQL + Redis)

### 4.2 Menu Endpoints (`/api/v1/menu`, `FR-7`)

#### List Menu Items
`GET /api/v1/menu?category=Main%20Course&available_only=false`  
**Allowed Roles:** `waiter`, `chef`, `cashier`, `manager`  
**Caching:** Served from Redis key `tenant:{tenant_id}:menu` (invalidated on any menu/stock mutation or worker deduction).

##### Response `200 OK`
```json
{
  "items": [
    {
      "id": "uuid",
      "name": "Adana Kebap",
      "category": "Main Course",
      "description": "Charcoal-grilled spiced minced lamb kebab",
      "price": "180.00",
      "currency": "TRY",
      "stock_qty": 24,
      "is_available": true,
      "is_sold_out": false,
      "updated_at": "2026-12-03T12:00:00Z"
    }
  ]
}
```
- `is_sold_out` is computed as `stock_qty <= 0 or not is_available`.

#### Create Menu Item
`POST /api/v1/menu`  
**Allowed Roles:** `manager` **only** (`403 Forbidden` otherwise)

##### Request Body
```json
{
  "name": "Mercimek Corbasi",
  "category": "Soup",
  "description": "Traditional red lentil soup",
  "price": "85.00",
  "stock_qty": 40,
  "is_available": true
}
```
- Validation: `price > 0`, `stock_qty >= 0`.
- Response: `201 Created` returning the created item object.

#### Update Menu Item
`PATCH /api/v1/menu/{item_id}`  
**Allowed Roles:** `manager` **only**

##### Request Body *(partial)*
```json
{
  "name": "Adana Kebap (Special)",
  "price": "195.00",
  "is_available": true
}
```
- Response: `200 OK` returning updated item object (`404 Not Found` if item is not in caller's tenant).

#### Update Item Stock (`FR-6`)
`PATCH /api/v1/menu/{item_id}/stock`  
**Allowed Roles:** `manager` **only**

##### Request Body
```json
{
  "stock_qty": 0,
  "reason": "Manual kitchen 86 adjustment"
}
```
*(Supports setting absolute `stock_qty >= 0`; returns `422` for negative quantities.)*

##### Response `200 OK`
```json
{
  "id": "uuid",
  "name": "Adana Kebap",
  "stock_qty": 0,
  "is_available": true,
  "is_sold_out": true,
  "updated_at": "2026-12-03T14:20:00Z"
}
```

##### Side Effects
1. Writes an entry to `stock_ledger` and `audit_logs` (`STOCK_UPDATED`).
2. Deletes Redis cache key `tenant:{tenant_id}:menu`.
3. Publishes `stock_updated` event to Redis Pub/Sub channel `tenant:{tenant_id}:tables`:
   ```json
   {
     "event": "stock_updated",
     "tenant_id": "uuid",
     "menu_item_id": "uuid",
     "stock_qty": 0,
     "is_sold_out": true,
     "timestamp": "2026-12-03T14:20:00Z"
   }
   ```

---

### 4.3 Table Plan & QR Token Endpoints (`/api/v1/tables`, `FR-4`, `FR-5`, `FR-7`)

#### List Tables
`GET /api/v1/tables`  
**Allowed Roles:** `waiter`, `cashier`, `manager`

##### Response `200 OK`
```json
{
  "items": [
    {
      "id": "uuid",
      "table_number": 5,
      "name": "Table 5",
      "capacity": 4,
      "status": "awaiting_order",
      "updated_at": "2026-12-03T14:25:00Z"
    }
  ]
}
```

#### Create Table
`POST /api/v1/tables`  
**Allowed Roles:** `manager` **only**

##### Request Body
```json
{
  "table_number": 13,
  "name": "Terrace 13",
  "capacity": 6
}
```
- Response: `201 Created` (`409 Conflict` if `table_number` already exists in the tenant).

#### Update Table
`PATCH /api/v1/tables/{table_id}`  
**Allowed Roles:** `manager` (all fields), `waiter` (`status` only — e.g., seating guests `"empty" → "occupied"`).

##### Request Body *(partial)*
```json
{
  "name": "Window Table 5",
  "capacity": 4,
  "status": "occupied"
}
```
- When `status` changes, publishes `table_status_changed` to `tenant:{tenant_id}:tables`.

#### Generate / Fetch Signed QR Table Token (`FR-4`, `FR-7`)
`GET /api/v1/tables/{table_id}/qr-token`  
**Allowed Roles:** `manager`, `waiter`

##### Response `200 OK`
```json
{
  "table_id": "uuid",
  "table_number": 5,
  "table_name": "Table 5",
  "qr_token": "eyJhbGciOiJIUzI1NiIs...",
  "qr_path": "/qr/eyJhbGciOiJIUzI1NiIs...",
  "expires_at": "2026-12-04T14:25:00Z"
}
```

##### Signed QR Token Claims (`QR_TOKEN_SECRET_KEY`)
```json
{
  "typ": "table_qr",
  "tenant_id": "tenant-uuid",
  "table_id": "table-uuid",
  "table_number": 5,
  "iat": 1796300000,
  "exp": 1796386400
}
```
- Any tampered, expired, or invalid token returns `400 Bad Request` / `401 Unauthorized` with a clean error message (never exposing stack traces).

---

### 4.4 Audit Logs (`NFR-11`)
`GET /api/v1/audit-logs?action=ORDER_CREATED&from=2026-12-01&to=2026-12-31&limit=50&offset=0&format=json`  
**Allowed Roles:** `manager` **only**

- `format`: `"json"` (default) or `"csv"` (streams downloadable CSV for compliance export).

#### Response `200 OK` (`format=json`)
```json
{
  "total": 120,
  "items": [
    {
      "id": "uuid",
      "tenant_id": "uuid",
      "user_id": "uuid",
      "action": "ORDER_CREATED",
      "entity_type": "order",
      "entity_id": "uuid",
      "metadata": {
        "table_number": 5,
        "source": "qr"
      },
      "created_at": "2026-12-03T14:25:00Z"
    }
  ]
}
```
- Standard `action` values: `LOGIN_SUCCEEDED`, `LOGIN_FAILED`, `USER_CREATED`, `USER_ANONYMIZED`, `STOCK_UPDATED`, `ORDER_CREATED`, `ORDER_READY`, `ORDER_DELIVERED`, `ORDER_CANCELLED`, `BILL_CLOSED`.

---

## 5. Order, QR Ordering, KDS & WebSocket Gateway (`@ismetcansezgin`)

> **Status:** To be populated by `@ismetcansezgin` (`order-service` Port `8003`, `realtime-gateway` Port `8005`, `stock-worker`).  
> **Key Requirements:**
> - `POST /api/v1/orders` & `POST /api/v1/qr/{token}/orders` with `Idempotency-Key` header (`NFR-8`) and atomic stock reservation returning `400 {"detail": "This item is currently sold out"}` (`FR-6`).
> - `GET /api/v1/qr/{token}/menu` (`FR-4`).
> - `GET /api/v1/orders/kds`, `PATCH /api/v1/orders/{id}/ready`, `PATCH /api/v1/orders/{id}/delivered`, `PATCH /api/v1/orders/{id}/cancel` (`FR-3`, `NFR-11`).
> - `WSS /ws` authenticated connection subscribing to `tenant:{tenant_id}:kds` and `tenant:{tenant_id}:tables` (`NFR-1`).

---

## 6. Billing & Revenue Reports (`@aydin-eng`)

> **Status:** Drafted in [Billing & Reports Contract Draft](./billing-reports-contract-draft.md) (`billing-reports-service` Port `8004`, `/api/v1/bills`, `/api/v1/reports`).  
> **Summary Endpoints:** `GET /api/v1/bills/active`, `GET /api/v1/bills/table/{table_id}`, `POST /api/v1/bills/close`, `GET /api/v1/bills/history`, `GET /api/v1/reports/revenue`.
