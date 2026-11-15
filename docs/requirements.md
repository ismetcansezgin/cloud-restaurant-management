# Software Requirements Specification (SRS)

## 1. Introduction
This document defines the formal software requirements for the **Cloud-Based Restaurant Order & Kitchen Management System**. The system is designed as a SaaS multi-tenant platform to eliminate paper order slips, reduce order latency, prevent mistakes, and provide real-time coordination between waiters, kitchen staff, cashiers, and managers.

---

## 2. User Stories (US)

### US-1 · Instant Order Entry from Waiter Tablet
* **Story:** As a waiter, I want to enter the orders I take at tables into the system via a tablet, so that I don't waste time delivering orders to the kitchen.
* **Priority:** High (Core function of the system).
* **Dependencies:** Menu and table plan defined in the system.
* **Acceptance Criteria:**
  1. The waiter sees active tables with real-time color codes (`Occupied`, `Empty`, `Awaiting Order`).
  2. A confirmed order is saved to the database and sent to the kitchen display immediately ($\le 1\text{ s}$).

### US-2 · Viewing Orders on the Kitchen Display (KDS)
* **Story:** As a head chef, I want to see new orders on the kitchen screen in real time, so that I can prepare dishes in order without delay.
* **Priority:** High (Critical for operational speed).
* **Dependencies:** WebSocket real-time data streaming infrastructure.
* **Acceptance Criteria:**
  1. A visual and audible alert triggers when a new order arrives.
  2. The chef can mark prepared orders or individual line items as "Ready".

### US-3 · Check & Invoice Calculation
* **Story:** As a cashier, I want to see items, taxes, and total amounts and issue the check, so that I close bills quickly and accurately.
* **Priority:** High.
* **Dependencies:** US-1.
* **Acceptance Criteria:**
  1. Check calculations are mathematically accurate including configurable local tax rates.
  2. On closing the bill, the table status automatically changes to `Empty` and the transaction amount is added to total daily revenue.

### US-4 · Back-Office Management & Reporting
* **Story:** As a manager, I want to manage the menu, stock, and revenue, so that operations stay up to date.
* **Priority:** Medium-High.
* **Dependencies:** FR-7.
* **Acceptance Criteria:**
  1. Managers can add/edit menu items, prices, and stock states.
  2. Managers can view detailed revenue reports aggregated across specified date ranges.

---

## 3. Functional Requirements (FR)

| ID | Title | Description | Preconditions | Postconditions |
| :--- | :--- | :--- | :--- | :--- |
| **FR-1** | Order Entry from Waiter Tablet | The system shall allow authorized waiters, via tablet or mobile devices, to select active tables, add items to the cart, and confirm the order. | Waiter is logged in and has selected a table. | The order is added to the table's bill and instantly sent to the KDS. |
| **FR-2** | Invoice / Check Generation | The system shall generate a digital check for closing tables by calculating the consumed items, taxes, and total amount. | The table has unpaid orders with "Ready" or "Delivered" status. | The table status becomes "Empty" and the amount is added to total revenue. |
| **FR-3** | KDS Order Tracking | Lists new orders in arrival order (FIFO), alerts kitchen staff on arrival, and lets the chef mark an order "Ready". | Realtime Gateway active; order submitted. | Order state updated to "Ready", notifying waiter. |
| **FR-4** | Table Status Colors | Shows table statuses (`Empty`, `Occupied`, `Awaiting Order` - Yellow) on waiter tablets in real time. | Table plan configured. | UI renders dynamic color codes matching table state. |
| **FR-5** | Stock Control | Blocks out-of-stock items ("sold out") and queues asynchronous stock deduction for confirmed orders. | Inventory quantities defined. | Out of stock items cannot be submitted; inventory decremented via worker. |
| **FR-6** | Menu & Table Plan Mgmt. | Manager adds items, edits prices and stock status, and defines the floor table plan. | Authenticated as Manager. | Changes reflect in real time on waiter and kitchen views. |
| **FR-7** | Authentication & Roles | Role-based access control (Waiter, Chef, Cashier, Manager); failed logins are rejected. | Valid credentials provided. | JWT / session issued with assigned tenant and role claims. |
| **FR-8** | Revenue Report | Total revenue, order volume, and items sold for a selected date range. | Authenticated as Manager. | Tabular and visual sales aggregates generated. |

---

## 4. Non-Functional Requirements (NFR) & Verification Matrix

| ID | Category | Requirement | Verification Method |
| :--- | :--- | :--- | :--- |
| **NFR-1** | Performance | An order entered on the waiter tablet shall appear on the kitchen display within at most 1 second (via WebSocket). | Automated load & stress testing (e.g. k6 / Locust). |
| **NFR-2** | Scalability | The system shall auto-scale on Kubernetes at peak hours and serve 100 restaurants concurrently without performance loss. | Load and Horizontal Pod Autoscaler (HPA) testing. |
| **NFR-3** | Availability | Cloud-hosted with 99.9% uptime, excluding planned maintenance windows. | Continuous synthetic uptime monitoring & alerts. |
| **NFR-4** | Security | Each restaurant's (tenant's) data shall be isolated; passwords stored hashed with salted SHA-256 / Argon2. | Penetration testing & static security code audits. |
| **NFR-5** | Security (Transport) | All traffic (HTTP and WebSocket) is encrypted with TLS 1.3. | SSL Labs audit & automated network protocol inspection. |
| **NFR-6** | Reliability | Failover within 60 seconds after a server/pod failure; no confirmed order is lost. | Chaos engineering pod termination experiments. |
| **NFR-7** | Usability | 90% of new waiters enter their first order within 2 minutes without external help. | User testing sessions & task completion timing. |
| **NFR-8** | Data Integrity | No duplicate orders (even on retry); referential integrity of order, check, and stock data. | Idempotency key tests & relational database constraints. |
| **NFR-9** | Backup & Recovery | Hourly incremental and daily full backups; recovery within 30 minutes (RTO $\le 30\text{ min}$). | Scheduled disaster recovery drill & restoration tests. |
| **NFR-10** | Compliance | Staff personal data is processed in compliance with KVKK / GDPR. | Legal & compliance data privacy audit. |
| **NFR-11** | Auditability | Order and bill actions logged with timestamp and user ID, kept for 12 months. | Audit log inspection & retention policy checks. |
| **NFR-12** | Portability | Waiter and staff interfaces run in modern browsers on tablets and phones (iOS, Android) with no app install. | Cross-browser & device compatibility testing. |
| **NFR-13** | Maintainability | Updates are deployed with zero downtime (Kubernetes rolling update). | CI/CD rolling deployment verification under live traffic. |

---

## 5. Traceability Matrix

```mermaid
flowchart LR
    US1["US-1: Order Entry"] --> FR1["FR-1: Tablet Order"]
    US1 --> FR4["FR-4: Table Colors"]
    US1 --> FR5["FR-5: Stock Control"]

    US2["US-2: KDS Screen"] --> FR3["FR-3: KDS Tracking"]

    US3["US-3: Check & Bill"] --> FR2["FR-2: Check Generation"]

    US4["US-4: Manager"] --> FR6["FR-6: Menu & Tables"]
    US4 --> FR8["FR-8: Revenue Report"]

    FR1 --> NFR1["NFR-1: <= 1s Latency"]
    FR1 --> NFR8["NFR-8: Data Integrity"]
    FR3 --> NFR1
    FR7["FR-7: Auth & Roles"] --> NFR4["NFR-4: Security / Tenant Isolation"]
    FR7 --> NFR10["NFR-10: KVKK Compliance"]
    ALL["All Services"] --> NFR2["NFR-2: 100 Tenants Auto-scale"]
    ALL --> NFR3["NFR-3: 99.9% Uptime"]
    ALL --> NFR5["NFR-5: TLS 1.3"]
    ALL --> NFR13["NFR-13: Rolling Deployments"]
```
