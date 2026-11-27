# Software Requirements Specification (SRS)

## 1. Introduction & Overview
This document defines the formal software requirements for the **Cloud-Based Restaurant Order & Kitchen Management System**. The system is architected as a multi-tenant cloud-based SaaS platform serving multiple restaurants concurrently, where orders are taken via a waiter tablet or customer smartphone (QR scan) and sent instantly ($\le 1\text{ s}$) to the Kitchen Display System (KDS).

---

## 2. User Stories (US)

All user stories follow the standard format:
> **As a** [type of user], **I want** [goal], **so that** [benefit].

### US-1 · Instant Order Entry from the Waiter Tablet
* **Story:** As a waiter, I want to enter the orders I take at tables into the system via a tablet, so that I don't waste time delivering orders to the kitchen.
* **Priority:** High (Core function of the system).
* **Dependencies:** The restaurant menu and table plan must be defined in the system.
* **Acceptance Criteria:**
  1. The waiter can see active tables with color codes (`Occupied` / `Empty` / `Awaiting Order`).
  2. As soon as an order is confirmed, it is saved to the database and sent to the kitchen display immediately.

### US-2 · Viewing Orders on the Kitchen Display (KDS)
* **Story:** As a head chef, I want to see newly arrived orders on the kitchen screen in real time, so that I can prepare dishes in order without delay.
* **Priority:** High (Critical for operational speed).
* **Dependencies:** WebSocket real-time data streaming infrastructure.
* **Acceptance Criteria:**
  1. A visual and audible alert appears on the screen when a new order arrives.
  2. The chef can mark prepared orders as "Ready".

### US-3 · Customer Ordering via QR Code
* **Story:** As a customer, I want to scan the QR code on my table and order from my own phone, so that I can place my order quickly without waiting for a waiter.
* **Priority:** High (Main value proposition).
* **Dependencies:** US-1 and US-2 (order flow); menu and stock data must be defined.
* **Acceptance Criteria:**
  1. Scanning the QR code opens the menu for that specific table without requiring app installation.
  2. An out-of-stock item cannot be added to the cart; the warning *"This item is currently sold out"* is shown.
  3. After confirmation, the customer sees *"Your order has been sent to the kitchen"*.

### US-4 · Closing a Table Bill and Issuing the Check
* **Story:** As a cashier, I want to see the items, taxes, and total of a closing table on one screen and issue the check, so that I can close the bill accurately and quickly and free the table for new guests.
* **Priority:** High (Completes the revenue flow).
* **Dependencies:** US-1 (orders posted to the table bill).
* **Acceptance Criteria:**
  1. The check shows all items on the table, applied taxes, and the grand total, calculated correctly.
  2. When the bill is closed, the table status becomes `Empty` and the amount is added to total daily revenue.

### US-5 · Menu, Stock and Revenue Management
* **Story:** As a restaurant manager, I want to manage the menu, item stock status, and daily revenue through the system, so that I can keep operations up to date and data-driven.
* **Priority:** Medium-High (Needed to feed the system).
* **Dependencies:** Authentication and role management (FR-8).
* **Acceptance Criteria:**
  1. The manager can add items and update their price and stock status.
  2. A daily/weekly revenue report can be viewed for a selected date range.

### Product Backlog Summary & INVEST Check
| ID | Role | Story | Priority | Dependency |
| :--- | :--- | :--- | :--- | :--- |
| **US-1** | Waiter | Instant order entry from tablet | High | Menu, table plan |
| **US-2** | Head Chef | Viewing orders on KDS | High | WebSocket infrastructure |
| **US-3** | Customer | Ordering via QR code | High | US-1, US-2, stock data |
| **US-4** | Cashier | Closing bill and issuing check | High | US-1 |
| **US-5** | Manager | Menu, stock, and revenue management | Medium-High | FR-8 (roles) |

> **INVEST Principles Verified:**  
> - **Independent:** Stories can be developed and delivered incrementally.  
> - **Negotiable:** Implementation details remain open to optimization.  
> - **Valuable:** Each story delivers direct business or operational value to a distinct stakeholder.  
> - **Estimable:** Scopes are well-bounded and clearly defined.  
> - **Small:** Can be designed, implemented, and tested within a single sprint.  
> - **Testable:** Concrete, verifiable acceptance criteria are documented.

---

## 3. Functional Requirements (FR)

| ID | Title | Description | Preconditions | Postconditions |
| :--- | :--- | :--- | :--- | :--- |
| **FR-1** | **Order Entry from Waiter Tablet** | The system shall allow authorized waiters, via tablet or mobile devices, to select active tables, add items to the cart, and confirm the order. | The waiter is logged in with their own account and has selected a table. | The order is added to the table's current bill and instantly sent to the kitchen display (KDS). |
| **FR-2** | **Invoice / Check Generation** | The system shall generate a digital check for closing tables by calculating the consumed items, taxes, and total amount. | The table has unpaid orders with "Ready" or "Delivered" status. | The table status is updated to "Empty" and the amount is added to total revenue. |
| **FR-3** | **Order Tracking on KDS** | The system shall list new orders on the KDS in order of arrival, give a visual/audible alert when a new order arrives, and allow the chef to mark an order as "Ready". | The chef is logged in to the KDS; the order is confirmed. | The order status becomes "Ready", it is removed from the KDS active list, and the waiter tablet is notified. |
| **FR-4** | **Customer Ordering via QR Code** | The system shall allow a customer who scans the table QR code to view the menu, select items, and place an order with "Confirm Order". | The customer has scanned the QR code and reached the restaurant's menu. | The order is added to the table's bill, sent to the KDS, and a confirmation message is shown to the customer. |
| **FR-5** | **Color-Coded Table Status Display** | The system shall show each table's status (`Empty`, `Occupied`, `Awaiting Order` - Yellow) with a color code on the waiter tablet in real time. | The restaurant's table plan is defined. | When a table status changes, it is updated on all connected waiter devices in real time. |
| **FR-6** | **Stock Check and Deduction** | The system shall prevent an out-of-stock item from being added to the cart and show *"This item is currently sold out"*; it shall queue the quantities of confirmed orders for deduction from stock. | Item stock quantities are defined in the system. | A sold-out item cannot be ordered; the stock quantity is updated. |
| **FR-7** | **Menu and Table Plan Management** | The system shall allow an authorized manager to add items, edit prices and stock status, and define the table plan. | Logged in with the manager role. | Changes are reflected instantly in the waiter and customer interfaces. |
| **FR-8** | **Authentication and Role Management** | The system shall authorize users (Waiter, Chef, Cashier, Manager) by role; failed logins shall be rejected with an error message. | The user account is defined under the restaurant (tenant). | On successful login only the role's screens open; on failed login no access is granted. |
| **FR-9** | **Revenue Report** | The system shall provide the manager with a total revenue and items-sold report for a selected date range. | At least one check has been closed. | The report is displayed; revenue values are consistent with closed checks. |

---

## 4. Non-Functional Requirements (NFR)

| ID | Category | Requirement | Verification Method |
| :--- | :--- | :--- | :--- |
| **NFR-1** | **Performance** | An order entered from the waiter tablet shall appear on the kitchen display within at most **1 second** (via WebSocket). | Load testing, stress testing |
| **NFR-2** | **Scalability** | Thanks to its cloud-based (SaaS) structure, the system shall auto-scale on Kubernetes during peak hours and process the data of **100 different restaurants concurrently** without performance loss. | Load testing, auto-scaling test |
| **NFR-3** | **Availability** | The system shall be hosted on cloud servers and have a **99.9% uptime rate**, excluding planned maintenance. | Continuous uptime monitoring |
| **NFR-4** | **Security** | Each restaurant's (tenant's) database records shall be isolated; user passwords shall be stored in the database hashed with the **SHA-256 algorithm (salted)** or Argon2. | Penetration testing, code audit |
| **NFR-5** | **Security (Transport)** | All client–server communication (HTTP and WebSocket) shall be encrypted with **TLS 1.3**. | Penetration testing, configuration scan |
| **NFR-6** | **Reliability** | On a server/pod failure the system shall fail over to backup resources within **60 seconds**, and no confirmed order shall be lost. | Failure recovery test (chaos testing) |
| **NFR-7** | **Usability** | At least **90% of new waiters** shall be able to enter their first order within **2 minutes** without external help. | User testing, usability survey |
| **NFR-8** | **Data Integrity** | Order, check, and stock data shall maintain referential integrity; the same order shall never be recorded twice (even on double-tap / retry). | Integration test, DB constraint test |
| **NFR-9** | **Backup & Recovery** | Incremental backups shall be taken hourly and full backups daily; maximum recovery time shall be **30 minutes** (RTO $\le 30\text{ min}$). | Scheduled disaster recovery drill |
| **NFR-10** | **Compliance** | Personal data of customers and employees shall be processed and stored in compliance with **KVKK** (Turkish data protection law). | Legal / compliance standards audit |
| **NFR-11** | **Auditability (Logging)** | Order creation, cancellation, and bill closing shall be logged with timestamp and user ID, and logs shall be retained for **12 months**. | Log audit, retention policy check |
| **NFR-12** | **Portability** | The customer interface shall run in current mobile browsers (iOS Safari and Android Chrome) without installing an app; the waiter interface shall work on tablets and phones. | Cross-device/browser testing |
| **NFR-13** | **Maintainability** | System updates shall be deployable with the Kubernetes **rolling update** strategy without service interruption for restaurants. | Code review, deployment pipeline test |

---

## 5. Traceability Matrix: Story $\rightarrow$ FR $\rightarrow$ NFR

| User Story | Related FR | Related NFR |
| :--- | :--- | :--- |
| **US-1: Waiter order entry** | FR-1, FR-5, FR-6, FR-8 | NFR-1, NFR-4, NFR-7, NFR-8 |
| **US-2: KDS viewing** | FR-3, FR-5 | NFR-1, NFR-6 |
| **US-3: Customer QR ordering** | FR-4, FR-6 | NFR-1, NFR-5, NFR-10, NFR-12 |
| **US-4: Issuing the check** | FR-2, FR-8 | NFR-8, NFR-11 |
| **US-5: Menu, stock, revenue** | FR-7, FR-8, FR-9 | NFR-4, NFR-9, NFR-13 |
| **Whole system (SaaS)** | — | NFR-2, NFR-3, NFR-9 |
