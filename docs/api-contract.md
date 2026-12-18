# REST & WebSocket API Contract (`docs/api-contract.md`)

> **Project:** Cloud-Based Restaurant Order & Kitchen Management System  
> **Status:** **Frozen (Day 01 Complete — All 4 Members Aligned)**  
> **Owners:** `@Nizco07` (Auth, Menu, Tables, Audit, RLS) · `@ismetcansezgin` (Order, QR Ordering, KDS, Realtime Gateway, Stock Worker) · `@aydin-eng` (Billing & Reports) · `@Metehan29` (Frontend Consumer Alignment)

---

## 1. Global Conventions & Cross-Service Standards

- **External Gateway:** All API and WebSocket traffic passes through Nginx (`TLS 1.3` on `https://localhost`).
- **Base API Prefix:** `/api/v1`
- **Authentication Header:** `Authorization: Bearer <access_token>` (JWT HS256 signed with `JWT_SECRET_KEY`).
- **Tenancy Rule:** `tenant_id` is **never** trusted from client request bodies or query parameters. Every authenticated endpoint extracts `tenant_id` from the verified JWT; every Customer QR endpoint extracts `(tenant_id, table_id, qr_version)` from the signed QR token.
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

### 2.1 Database Role & Privileges (Admin vs App Split)
- Because the official `postgres:16` Docker image creates `POSTGRES_USER` as a `SUPERUSER` (which silently bypasses even `FORCE ROW LEVEL SECURITY`), database roles are strictly separated in `.env.example` and Day 02 init SQL:
  - **`postgres` (`DATABASE_ADMIN_URL`):** Used **only** for Alembic schema migrations, initial seeding, and `pg_dump` backups.
  - **`restaurant_app` (`DATABASE_URL`):** Used by all 6 backend microservices (`auth-service`, `menu-stock-service`, `order-service`, `billing-reports-service`, `realtime-gateway`, `stock-worker`).
- `restaurant_app` **must** be created with `NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE`.
- Every tenant-scoped table enables both `ENABLE ROW LEVEL SECURITY` and `FORCE ROW LEVEL SECURITY`.

### 2.2 Tenant-Scoped Tables
Every record in the following tables carries `tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE`:
- `users`
- `tables` *(includes `qr_version INTEGER NOT NULL DEFAULT 1` for rotatable QR token validation)*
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
- `GET /api/v1/auth/readyz` → `200 OK` (verifies PostgreSQL + Redis connectivity) or `503 Service Unavailable`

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
    "tenant_name": "Bistro Istanbul",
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
- **Audit Logging Rule (FK/RLS Safe):**
  - Writes `LOGIN_SUCCEEDED` to `audit_logs` on success.
  - Writes `LOGIN_FAILED` to `audit_logs` **only when `tenant_slug` resolves to an existing tenant** (where `app.tenant_id` can be bound and `tenant_id` satisfies the FK constraint).
  - Login attempts with an unknown `tenant_slug` are recorded in structured JSON application logs (`stdout`) only, avoiding FK/RLS `WITH CHECK` failures.

### 3.3 Refresh Access Token (`FR-8`)
`POST /api/v1/auth/refresh`  
**Auth:** Public (requires valid, non-revoked `refresh_token`)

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
- `401 Unauthorized`: Expired, revoked (`revoked_jti:{jti}` present in Redis), or malformed refresh token.

### 3.3b Logout & Token Revocation (`FR-8`)
`POST /api/v1/auth/logout`  
**Allowed Roles:** `waiter`, `chef`, `cashier`, `manager` (`Authorization: Bearer <access_token>`)

#### Request Body *(optional)*
```json
{
  "refresh_token": "eyJhbGciOiJIUzI1NiIs..."
}
```

#### Response `204 No Content`
- Revokes the caller's access token `jti` (and `refresh_token` `jti` if supplied and valid for the same `sub`/`tenant_id`) by writing `revoked_jti:{jti}` into Redis with TTL equal to the token's remaining lifetime (`exp - now`).
- `auth-service` and shared JWT verification in `services/shared/` reject any token whose `jti` exists in Redis `revoked_jti:{jti}` with `401 Unauthorized`.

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
**Caching:** Served from Redis key `tenant:{tenant_id}:menu` (invalidated post-commit on any menu/stock mutation or worker deduction) with HTTP response header `Cache-Control: no-store` so browsers never serve stale availability.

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
- Side effects: commits DB changes, invalidates Redis cache `tenant:{tenant_id}:menu`, and when `is_available` changes, publishes a canonical `stock_updated` event to `tenant:{tenant_id}:tables`.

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

### 4.3 Table Plan & Rotatable QR Token Endpoints (`/api/v1/tables`, `FR-4`, `FR-5`, `FR-7`)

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
      "qr_version": 1,
      "qr_path": "/qr/eyJhbGciOiJIUzI1NiIs...",
      "updated_at": "2026-12-03T14:25:00Z"
    }
  ]
}
```
- Sorted deterministically ascending by `table_number` with `Cache-Control: no-store` so live floor-plan state and rotated QR links are never served stale.
- `qr_path` contains a signed `/qr/<qr_token>` link matching each table's current `qr_version` for `waiter` and `manager` callers, and is `null` for `cashier` callers (preserving the §4.3 QR token RBAC boundary).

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

#### Fetch Signed Table QR Token (`FR-4`, `FR-7`)
`GET /api/v1/tables/{table_id}/qr-token`  
**Allowed Roles:** `manager`, `waiter`  
**Lifetime:** Controlled by `QR_TOKEN_EXPIRE_DAYS` (default `365` days) so printed table QR stickers stay valid long-term unless rotated.

##### Response `200 OK`
```json
{
  "table_id": "uuid",
  "table_number": 5,
  "table_name": "Table 5",
  "qr_version": 1,
  "qr_token": "eyJhbGciOiJIUzI1NiIs...",
  "qr_path": "/qr/eyJhbGciOiJIUzI1NiIs...",
  "expires_at": "2027-12-03T14:25:00Z"
}
```

##### Signed QR Token Claims (`QR_TOKEN_SECRET_KEY`)
```json
{
  "typ": "table_qr",
  "tenant_id": "tenant-uuid",
  "table_id": "table-uuid",
  "table_number": 5,
  "qr_version": 1,
  "iat": 1796300000,
  "exp": 1827836000
}
```

#### Rotate Table QR Token (`FR-4`, `FR-7`, `NFR-11`)
`POST /api/v1/tables/{table_id}/qr-token/rotate`  
**Allowed Roles:** `manager` **only** (`403 Forbidden` otherwise)

- Atomically increments `tables.qr_version = tables.qr_version + 1`, immediately invalidating all previously printed/shared QR codes for that table.
- Logs `QR_TOKEN_ROTATED` in `audit_logs`.
- Returns `200 OK` with the same schema as `GET /api/v1/tables/{table_id}/qr-token` containing the updated `qr_version`, newly signed `qr_token`, `qr_path`, and `expires_at`.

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
- Standard `action` values: `LOGIN_SUCCEEDED`, `LOGIN_FAILED`, `USER_CREATED`, `USER_ANONYMIZED`, `STOCK_UPDATED`, `QR_TOKEN_ROTATED`, `ORDER_CREATED`, `ORDER_READY`, `ORDER_DELIVERED`, `ORDER_CANCELLED`, `BILL_CLOSED`.

---

## 5. Order, QR Ordering, KDS, Realtime Gateway & Stock Worker (`@ismetcansezgin`)

> **Services:** `order-service` (Port `8003`, `/api/v1/orders`, `/api/v1/qr`) · `realtime-gateway` (Port `8005`, `/ws`) · `stock-worker` (Redis Queue Daemon)  
> **Requirements:** `FR-1`, `FR-3`, `FR-4`, `FR-5`, `FR-6`, `NFR-1`, `NFR-6`, `NFR-8`, `NFR-11`, Scenario 1

### 5.1 Health & Readiness
- `order-service`:
  - `GET /api/v1/orders/healthz` → `200 OK` `{"status": "ok", "service": "order-service"}`
  - `GET /api/v1/orders/readyz` → `200 OK` (verifies PostgreSQL `SELECT 1` + Redis `PING`) or `503 Service Unavailable`
- `realtime-gateway`:
  - `GET /ws/healthz` → `200 OK` `{"status": "ok", "service": "realtime-gateway"}`
  - `GET /ws/readyz` → `200 OK` (verifies Redis `PING`) or `503 Service Unavailable`

### 5.2 Idempotency Contract (`NFR-8`)
Both `POST /api/v1/orders` and `POST /api/v1/qr/{token}/orders` **require** header:
- `Idempotency-Key: <uuid>`

Rules:
- Backed by `idempotency_keys(tenant_id, key)` with `UNIQUE (tenant_id, key)` and 24-hour retention.
- Computes canonical SHA-256 hash of `(endpoint, table_id, sorted_items)`.
- **Same key + same request hash:** Immediately replays the stored `201 Created` JSON payload without creating duplicate orders or deducting stock twice (safe against double-taps and network retries).
- **Same key + different request hash:** Returns `409 Conflict` `{"detail": "Idempotency-Key already used with a different request payload."}`.
- **Missing or malformed UUID header:** Returns `400 Bad Request` `{"detail": "Valid Idempotency-Key UUID header is required."}`.

### 5.3 Atomic Stock Reservation & Overselling Guard (`FR-6`, `NFR-8`)
To eliminate concurrent overselling race conditions on the last unit of an item, stock reservation runs **synchronously and atomically inside the order creation PostgreSQL transaction**:

1. Sort requested `(menu_item_id, quantity)` items by `menu_item_id` ascending before locking/updating to prevent deadlocks across concurrent multi-item orders.
2. For each requested item (`quantity >= 1`), execute:
   ```sql
   UPDATE menu_items
   SET stock_qty = stock_qty - :qty,
       updated_at = NOW()
   WHERE id = :item_id
     AND tenant_id = :tenant_id
     AND is_available = TRUE
     AND stock_qty >= :qty
   RETURNING id, name, price, stock_qty;
   ```
3. If any line updates `0` rows (missing item, `is_available = FALSE`, or `stock_qty < qty`):
   - **Item does not exist in tenant:** Roll back and return `404 Not Found`.
   - **Out of stock / insufficient quantity:** Roll back the entire transaction and return `400 Bad Request`:
     ```json
     {
       "detail": "This item is currently sold out",
       "menu_item_id": "uuid"
     }
     ```

### 5.4 Waiter Tablet Order Entry (`FR-1`, `US-1`)
`POST /api/v1/orders`  
**Allowed Roles:** `waiter`, `manager`  
**Required Headers:** `Authorization: Bearer <access_token>`, `Idempotency-Key: <uuid>`

#### Request Body
```json
{
  "table_id": "uuid",
  "items": [
    {
      "menu_item_id": "uuid",
      "quantity": 2,
      "notes": "No onions"
    }
  ]
}
```
- Validation: `items` non-empty (`1 <= len <= 50`), `quantity >= 1`, `notes` optional (`<= 250` chars).

#### Response `201 Created`
```json
{
  "order_id": "uuid",
  "tenant_id": "uuid",
  "table_id": "uuid",
  "table_number": 5,
  "table_name": "Table 5",
  "source": "waiter",
  "status": "pending",
  "items": [
    {
      "menu_item_id": "uuid",
      "name": "Adana Kebap",
      "quantity": 2,
      "unit_price": "180.00",
      "line_total": "360.00",
      "notes": "No onions"
    }
  ],
  "subtotal": "360.00",
  "currency": "TRY",
  "message": "Order sent to kitchen",
  "created_at": "2026-12-03T18:05:00Z"
}
```

#### Side Effects
1. Atomic stock reservation (§5.3) + insert `orders` (`status="pending"`, `source="waiter"`) + insert `order_items` (snapshotting `unit_price`).
2. Update `tables.status = "awaiting_order"` (Yellow).
3. Persist `idempotency_keys` record + `ORDER_CREATED` in `audit_logs` (`user_id = caller.id`).
4. Publish `new_order` to Redis `tenant:{tenant_id}:kds` and `table_status_changed` to `tenant:{tenant_id}:tables`.
5. `LPUSH` async stock ledger job onto Redis `queue:stock_deduction`.

### 5.5 Customer QR Self-Ordering (`FR-4`, `US-3`, Scenario 1)
**Auth:** Signed `:token` in URL path (no staff login required).  
**Token Verification Rule:** Every `/api/v1/qr/{token}/*` endpoint verifies HMAC/JWT signature with `QR_TOKEN_SECRET_KEY`, checks `typ == "table_qr"` and `exp > now`, binds `SET LOCAL app.tenant_id = token.tenant_id`, and confirms `tables.qr_version == token.qr_version`.
- If invalid, expired, missing table, or rotated (`qr_version` mismatch), returns `401 Unauthorized`:
  ```json
  { "detail": "This table QR code is invalid or has expired. Please ask your waiter for assistance." }
  ```

#### Fetch Table QR Menu
`GET /api/v1/qr/{token}/menu`  
**Response `200 OK`:**
```json
{
  "tenant_name": "Bistro Istanbul",
  "table_id": "uuid",
  "table_number": 5,
  "table_name": "Table 5",
  "currency": "TRY",
  "items": [
    {
      "id": "uuid",
      "name": "Adana Kebap",
      "category": "Main Course",
      "description": "Charcoal-grilled spiced minced lamb kebab",
      "price": "180.00",
      "is_sold_out": false
    }
  ]
}
```
*(Reads from Redis cache `tenant:{tenant_id}:menu` and never exposes internal staff fields or exact inventory counts beyond `is_sold_out`.)*

#### Submit Customer QR Order
`POST /api/v1/qr/{token}/orders`  
**Required Header:** `Idempotency-Key: <uuid>` (rate-limited per IP + `table_id`)

- **Request Body:** `{"items": [{"menu_item_id": "uuid", "quantity": 1, "notes": "Extra spicy"}]}`
- **Response `201 Created`:** Same schema as `POST /api/v1/orders`, except:
  - `"source": "qr"`
  - `"message": "Your order has been sent to the kitchen"`
- **Side Effects:** Identical atomic stock guard, `"awaiting_order"` (Yellow) table transition, `new_order` + `table_status_changed` Redis publish, `queue:stock_deduction` enqueue, and `ORDER_CREATED` in `audit_logs` (`user_id = null`, `metadata: {"table_number": 5, "source": "qr"}`).

#### Lightweight Customer Order Status Poll Fallback
`GET /api/v1/qr/{token}/orders/{order_id}`  
- Strictly scoped to `(token.tenant_id, token.table_id)` (`404` otherwise).
- **Response `200 OK`:** `{"order_id": "uuid", "status": "preparing", "items": [...], "updated_at": "2026-12-03T18:07:00Z"}`.

### 5.6 Kitchen Display System (KDS) & Order Lifecycle (`FR-3`, `US-2`, `NFR-11`)

#### List Active KDS Queue (FIFO)
`GET /api/v1/orders/kds`  
**Allowed Roles:** `chef`, `manager`  
- Returns all orders with `status IN ('pending', 'preparing')` sorted FIFO (`created_at ASC`).
```json
{
  "orders": [
    {
      "order_id": "uuid",
      "table_id": "uuid",
      "table_number": 5,
      "table_name": "Table 5",
      "source": "qr",
      "status": "pending",
      "items": [
        { "menu_item_id": "uuid", "name": "Adana Kebap", "quantity": 2, "notes": "No onions" }
      ],
      "created_at": "2026-12-03T18:05:00Z"
    }
  ]
}
```

#### Mark Order Preparing
`PATCH /api/v1/orders/{order_id}/preparing`  
**Allowed Roles:** `chef`, `manager`  
- Transitions `pending → preparing` (`200 OK`; `409 Conflict` if not `pending`).

#### Mark Order Ready (`FR-3`)
`PATCH /api/v1/orders/{order_id}/ready`  
**Allowed Roles:** `chef`, `manager`  
- Transitions `pending | preparing → ready` (`409 Conflict` if already `ready`/`delivered`/`cancelled`/`paid`).
- **Table Status Check:** If the table has no other remaining `pending` or `preparing` orders, updates `tables.status = "occupied"` (Blue) and publishes `table_status_changed`.
- Publishes `order_ready` to `tenant:{tenant_id}:kds`.
- Writes `ORDER_READY` to `audit_logs`.
- **Response `200 OK`:** `{"order_id": "uuid", "status": "ready", "table_status": "occupied", "updated_at": "..."}`.

#### Mark Order Delivered
`PATCH /api/v1/orders/{order_id}/delivered`  
**Allowed Roles:** `waiter`, `chef`, `manager`  
- Transitions `ready → delivered` (`409 Conflict` otherwise); writes `ORDER_DELIVERED` to `audit_logs`.

#### Cancel Order (`NFR-11`)
`PATCH /api/v1/orders/{order_id}/cancel`  
**Allowed Roles:** `waiter`, `manager`  
**Request Body:** `{"reason": "Customer changed mind"}`
- Permitted **only** while `status IN ('pending', 'preparing')` (`409 Conflict` if already `ready`, `delivered`, `cancelled`, or `paid`).
- Atomically restores `stock_qty = stock_qty + item.quantity` for all items on the order and deletes Redis cache `tenant:{tenant_id}:menu`.
- Recalculates `tables.status`: `"awaiting_order"` if another `pending`/`preparing` order exists, `"occupied"` if another unpaid `ready`/`delivered` order exists, else `"empty"`.
- Publishes `order_cancelled` (`tenant:{tid}:kds`), `stock_updated` (`tenant:{tid}:tables`), and `table_status_changed` (`tenant:{tid}:tables`).
- Writes `ORDER_CANCELLED` to `audit_logs` with `user_id`, `order_id`, and `reason`.

### 5.7 Realtime Gateway (`realtime-gateway`, Port `8005`, `WSS /ws`, `NFR-1`)

#### Connection & Authentication
- URL: `wss://localhost/ws?token=<access_token>&channels=kds,tables`
- Validates JWT signature, expiry, and Redis `revoked_jti:{jti}` check on handshake; extracts `tenant_id` and `role` solely from JWT.
- Handshake Rejection Codes:
  - `4401`: Missing, expired, revoked, or invalid JWT.
  - `4403`: Requested channel unauthorized for caller's role.

#### Role-to-Channel Authorization Matrix

| Role | Allowed Channels | Events Delivered |
| :--- | :--- | :--- |
| `waiter` | `tables`, `kds` | `table_status_changed`, `stock_updated`, `order_ready`, `order_cancelled` |
| `chef` | `kds` | `new_order`, `order_ready`, `order_cancelled` |
| `cashier` | `tables`, `kds` | `table_status_changed`, `order_ready` |
| `manager` | `tables`, `kds` | All `tenant:{id}:tables` & `tenant:{id}:kds` events |

#### Canonical Event Payloads

```json
// 1. new_order (channel: tenant:{tenant_id}:kds)
{
  "event": "new_order",
  "tenant_id": "uuid",
  "order_id": "uuid",
  "table_id": "uuid",
  "table_number": 5,
  "table_name": "Table 5",
  "source": "qr",
  "status": "pending",
  "items": [{ "menu_item_id": "uuid", "name": "Adana Kebap", "quantity": 2, "notes": null }],
  "created_at": "2026-12-03T18:05:00Z"
}

// 2. order_ready (channel: tenant:{tenant_id}:kds)
{
  "event": "order_ready",
  "tenant_id": "uuid",
  "order_id": "uuid",
  "table_id": "uuid",
  "table_number": 5,
  "table_name": "Table 5",
  "status": "ready",
  "timestamp": "2026-12-03T18:12:00Z"
}

// 3. order_cancelled (channel: tenant:{tenant_id}:kds)
{
  "event": "order_cancelled",
  "tenant_id": "uuid",
  "order_id": "uuid",
  "table_id": "uuid",
  "table_number": 5,
  "reason": "Customer changed mind",
  "timestamp": "2026-12-03T18:06:30Z"
}

// 4. table_status_changed (channel: tenant:{tenant_id}:tables)
{
  "event": "table_status_changed",
  "tenant_id": "uuid",
  "table_id": "uuid",
  "table_number": 5,
  "status": "awaiting_order",
  "timestamp": "2026-12-03T18:05:00Z"
}

// 5. stock_updated (channel: tenant:{tenant_id}:tables)
{
  "event": "stock_updated",
  "tenant_id": "uuid",
  "menu_item_id": "uuid",
  "stock_qty": 0,
  "is_sold_out": true,
  "timestamp": "2026-12-03T18:05:01Z"
}
```

#### Heartbeat & Reconnect Resync
- Client sends `{"type": "ping"}` every `25 s`; server replies `{"type": "pong", "timestamp": "..."}` and drops idle connections after `60 s`.
- On reconnect, Frontend fetches current state snapshots (`GET /api/v1/tables`, `GET /api/v1/orders/kds`, or `GET /api/v1/bills/active`) to guarantee zero missed state transitions during network blips (`NFR-6`).

### 5.8 Stock Worker Async Queue (`stock-worker`, `FR-6`, `NFR-8`)
- **Queue Keys:** `queue:stock_deduction` (LPUSH by `order-service`, BRPOP/BLMOVE by `stock-worker`), `queue:stock_deduction:dlq` (dead-letter queue after 3 failed retries with exponential backoff `1 s` / `4 s` / `16 s`).
- **Job Payload Schema:**
  ```json
  {
    "job_id": "uuid",
    "tenant_id": "uuid",
    "order_id": "uuid",
    "items": [
      { "menu_item_id": "uuid", "quantity": 2, "remaining_stock": 22 }
    ],
    "created_at": "2026-12-03T18:05:00Z",
    "attempt": 1
  }
  ```
- **Worker Execution Steps:**
  1. Bind PostgreSQL `SET LOCAL app.tenant_id = job.tenant_id`.
  2. Record idempotent deduction audit rows in `stock_ledger` (`INSERT ... ON CONFLICT (job_id, menu_item_id) DO NOTHING`).
  3. Delete Redis menu cache `tenant:{tenant_id}:menu` so subsequent menu loads reflect updated `stock_qty` / `is_sold_out`.
  4. Publish `stock_updated` to `tenant:{tenant_id}:tables` for each affected item.

---

## 6. Billing & Revenue Reports API (`billing-reports-service`, Port `8004`)

> **Owner:** `@aydin-eng` · **Frontend Consumer:** `@Metehan29` (`/cashier`, `/manager`)  
> **Requirements:** `FR-2`, `FR-9`, `US-4`, `US-5`, `NFR-8`, `NFR-11`, Scenario 2 (Main + Alt Flows A & B)  
> *(Consolidated from [`docs/billing-reports-contract-draft.md`](./billing-reports-contract-draft.md) with all Frontend review items resolved.)*

### 6.1 Health & Readiness
- `GET /api/v1/bills/healthz` → `200 OK` `{"status": "ok", "service": "billing-reports-service"}`
- `GET /api/v1/bills/readyz` → `200 OK` (verifies PostgreSQL + Redis connectivity) or `503 Service Unavailable`

### 6.2 List Active Open Table Bills (`FR-2`, `/cashier`)
`GET /api/v1/bills/active`  
**Allowed Roles:** `cashier`, `manager`

#### Response `200 OK`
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

### 6.3 Preview Digital Check for a Table (`FR-2`, `/cashier`, `/waiter`)
`GET /api/v1/bills/table/{table_id}`  
**Allowed Roles:** `cashier`, `waiter`, `manager`

#### Response `200 OK`
```json
{
  "table_id": "uuid",
  "table_number": 5,
  "table_name": "Table 5",
  "table_status": "occupied",
  "can_close": false,
  "blocking_orders": [
    {
      "order_id": "uuid-3",
      "status": "preparing",
      "created_at": "2026-12-14T18:12:00Z"
    }
  ],
  "orders": [
    {
      "order_id": "uuid-1",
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
- **Frozen `blocking_orders` Element Schema:** `{"order_id": "uuid", "status": "pending" | "preparing", "created_at": "ISO-8601"}` (excludes `cancelled` and `paid` orders; `can_close` is `true` iff unpaid orders exist and `len(blocking_orders) == 0`).
- **Error Responses:** `404 Not Found` if `table_id` does not exist in caller's tenant.

### 6.4 Close Table Bill (`FR-2`, Scenario 2 Main + Alt Flows A & B)
`POST /api/v1/bills/close`  
**Allowed Roles:** `cashier` **only** (Scenario 2 Alt Flow B: any other role receives `403 Forbidden`).

#### Request Body
```json
{
  "table_id": "uuid",
  "payment_method": "card"
}
```
- `payment_method`: `"cash" | "card"`

#### Response `201 Created` *(includes printable check `table_name` & aggregated `items`)*
```json
{
  "bill_id": "uuid",
  "tenant_id": "uuid",
  "table_id": "uuid",
  "table_number": 5,
  "table_name": "Table 5",
  "cashier_user_id": "uuid",
  "payment_method": "card",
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
  "currency": "TRY",
  "closed_order_ids": ["uuid-1", "uuid-2"],
  "closed_at": "2026-12-14T18:30:00Z"
}
```
*(Restaurant display name for the printable receipt header comes from `GET /api/v1/auth/me` → `tenant_name`.)*

#### Atomic Transaction & Side Effects
1. Locks unpaid orders for `table_id` (`SELECT ... FOR UPDATE`) to prevent concurrent double-close (`NFR-8`).
2. Rejects with `409 Conflict` if no unpaid non-cancelled orders exist or if any unpaid order is still `pending` / `preparing`.
3. Marks all unpaid `ready`/`delivered` orders on `table_id` as `paid` and links them to `bill_id`.
4. Resets `tables.status = "empty"` (Green).
5. Persists `BILL_CLOSED` record in `audit_logs` (`tenant_id`, `cashier_user_id`, `bill_id`, `grand_total`, `timestamp`).
6. Publishes `table_status_changed` (`"empty"`) to Redis channel `tenant:{tenant_id}:tables`.

#### Error Responses
- `403 Forbidden` (**Scenario 2 Alt Flow B**):
  ```json
  { "detail": "Only users with the cashier role can close a table bill." }
  ```
- `409 Conflict` (**Scenario 2 Alt Flow A — unready orders**):
  ```json
  {
    "detail": "Cannot close bill while table has orders not yet Ready or Delivered.",
    "blocking_order_ids": ["uuid-3"],
    "blocking_orders": [
      {
        "order_id": "uuid-3",
        "status": "preparing",
        "created_at": "2026-12-14T18:12:00Z"
      }
    ]
  }
  ```
- `409 Conflict` (**No open orders / concurrent double-close**):
  ```json
  { "detail": "No open unpaid orders found for this table." }
  ```

### 6.5 Closed Bill Details & History (`FR-2`, `/cashier`, `/manager`)

#### Get Single Closed Bill (Printable Receipt)
`GET /api/v1/bills/{bill_id}`  
**Allowed Roles:** `cashier`, `manager`  
- Returns the exact same itemized printable schema as `POST /api/v1/bills/close` (`200 OK`; `404 Not Found` if not in caller's tenant).

#### List Closed Bill History
`GET /api/v1/bills/history?from=2026-12-01&to=2026-12-31&limit=50&offset=0`  
**Allowed Roles:** `cashier`, `manager`

```json
{
  "total": 42,
  "items": [
    {
      "bill_id": "uuid",
      "table_number": 5,
      "table_name": "Table 5",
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

### 6.6 Revenue & Top Items Report (`FR-9`, `/manager`)
`GET /api/v1/reports/revenue?from=2026-12-01&to=2026-12-31`  
**Allowed Roles:** `manager` **only** (`403 Forbidden` otherwise)

- **Frozen Date Convention:**
  - `from` and `to` (`YYYY-MM-DD`) are **inclusive UTC calendar dates** (`[from 00:00:00Z, to 23:59:59.999999Z]`).
  - `daily_series` is sorted **ascending by `date`** and **zero-filled** (`"revenue": "0.00"`, `"bill_count": 0`) for every calendar day in `[from, to]` with no closed bills.

#### Response `200 OK`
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
      "date": "2026-12-01",
      "revenue": "0.00",
      "bill_count": 0
    },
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

#### Error Responses
- `400 Bad Request`: Invalid date format or `from > to`.
- `403 Forbidden`: Non-manager caller.

---

## 7. Day 01 Contract Freeze Sign-Off

| Service / Layer | Owner | Port / Prefix | Status |
| :--- | :--- | :--- | :--- |
| `services/shared` & PostgreSQL RLS | `@Nizco07` | Internal library (`SET LOCAL app.tenant_id`, `NOSUPERUSER` `restaurant_app`) | **FROZEN — Day 01 (2026-12-03)** |
| `auth-service` | `@Nizco07` | `8001` · `/api/v1/auth` (Argon2id, RBAC, `logout` Redis `jti`, KVKK) | **FROZEN — Day 01 (2026-12-03)** |
| `menu-stock-service` | `@Nizco07` | `8002` · `/api/v1/menu`, `/api/v1/tables`, `/api/v1/audit-logs` (rotatable QR) | **FROZEN — Day 01 (2026-12-03)** |
| `order-service` | `@ismetcansezgin` | `8003` · `/api/v1/orders`, `/api/v1/qr` (atomic stock, idempotency, KDS, cancel) | **FROZEN — Day 01 (2026-12-03)** |
| `realtime-gateway` | `@ismetcansezgin` | `8005` · `WSS /ws` (role/tenant room isolation, 5 canonical events) | **FROZEN — Day 01 (2026-12-03)** |
| `stock-worker` | `@ismetcansezgin` | Daemon · `queue:stock_deduction` (+ DLQ, idempotent ledger) | **FROZEN — Day 01 (2026-12-03)** |
| `billing-reports-service` | `@aydin-eng` | `8004` · `/api/v1/bills`, `/api/v1/reports` (printable checks, zero-filled series) | **FROZEN — Day 01 (2026-12-03)** |
| `frontend` Route & Consumer Contract | `@Metehan29` | `/login`, `/waiter`, `/kds`, `/qr/:token`, `/cashier`, `/manager` | **FROZEN — Day 01 (2026-12-03)** |
