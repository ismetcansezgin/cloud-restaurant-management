# Use Cases & Scenario-Based Analysis

## 1. System Actors

* **Waiter:** Operates tablet/mobile devices at tables; enters customer orders, views real-time table statuses (`Empty`, `Occupied`, `Awaiting Order`).
* **Head Chef:** Monitors KDS screen; tracks incoming orders in FIFO sequence, marks items and orders as "Ready".
* **Customer:** Scans table QR code on their smartphone; views the live menu, adds available items to cart, places self-service orders.
* **Cashier:** Reviews table consumption, computes taxes and totals, issues checks, and closes table bills.
* **Restaurant Manager:** Manages menu items, prices, real-time inventory/stock levels, floor table plans, and views revenue reports.

---

## 2. Use Case Diagram

```mermaid
flowchart LR
    subgraph SystemBoundary["Restaurant Order & Kitchen Management System (SaaS)"]
        UC_Login(("Log In<br/>(FR-8)"))
        UC_TableStatus(("View Table Status<br/>(FR-5)"))
        UC_EnterOrder(("Enter Order (Tablet)<br/>(FR-1)"))
        UC_QROrder(("Order via QR Code<br/>(FR-4)"))
        UC_CheckStock(("Check Stock<br/>(FR-6)"))
        UC_KDSView(("View Orders on KDS<br/>(FR-3)"))
        UC_MarkReady(("Mark Order Ready<br/>(FR-3)"))
        UC_CloseBill(("Close Bill & Issue Check<br/>(FR-2)"))
        UC_MenuMgmt(("Manage Menu & Table Plan<br/>(FR-7)"))
        UC_StockMgmt(("Manage Stock<br/>(FR-6, FR-7)"))
        UC_Reports(("View Revenue Report<br/>(FR-9)"))
    end

    Waiter["🧑‍🍳 Waiter"]
    Chef["👨‍🍳 Head Chef"]
    Customer["📱 Customer"]
    Cashier["💵 Cashier"]
    Manager["📊 Restaurant Manager"]

    Waiter --> UC_TableStatus
    Waiter --> UC_EnterOrder
    UC_EnterOrder -.->|«include»| UC_CheckStock

    Customer --> UC_QROrder
    UC_QROrder -.->|«include»| UC_CheckStock

    Chef --> UC_KDSView
    Chef --> UC_MarkReady

    Cashier --> UC_CloseBill

    Manager --> UC_MenuMgmt
    Manager --> UC_StockMgmt
    Manager --> UC_Reports

    Waiter -.->|«include»| UC_Login
    Chef -.->|«include»| UC_Login
    Cashier -.->|«include»| UC_Login
    Manager -.->|«include»| UC_Login
```

---

## 3. Scenario-Based Analysis

### Scenario 1: Customer Orders via QR Code

| Element | Description |
| :--- | :--- |
| **Title / Name** | Customer places their own order via QR code at the restaurant |
| **Goal** | The customer orders from their own phone without waiting for a waiter, speeding up the process. |
| **Actors** | Customer, SaaS System, Waiter Tablet, Kitchen KDS Screen |
| **Preconditions** | The customer has scanned the table QR code with their smartphone and reached the restaurant's menu. |
| **Trigger** | The customer selects items in the cart and presses "Confirm Order". |
| **Postconditions** | The order is saved, the quantity is queued for stock deduction, and the kitchen starts preparation. |
| **Related Requirements** | FR-4, FR-5, FR-6 · NFR-1, NFR-8 |

#### Main Flow
1. The system adds the customer's selected items to that table's bill in the database (**PostgreSQL**).
2. Using **Redis** and **WebSocket**, the system instantly sends the *"New Order – Table 5"* notification to the Kitchen Display (KDS).
3. The system changes Table 5's color on the Waiter Tablet to **"Awaiting Order" (Yellow)** status.
4. The confirmation message *"Your order has been sent to the kitchen"* appears on the customer's phone.

#### Alternative Flow
* **Out-of-stock item:** If the customer tries to add an out-of-stock item to the cart, the system shows *"This item is currently sold out"* and blocks the order.

#### Interaction Diagram (Sequence Flow)

```mermaid
sequenceDiagram
    autonumber
    actor Customer as Customer (Phone)
    participant SaaS as SaaS System
    participant PG as PostgreSQL
    participant Redis as Redis + WebSocket
    participant KDS as KDS & Waiter Tablet

    Customer->>SaaS: "Confirm Order"
    SaaS->>PG: Stock check (FR-6)
    alt Stock Available
        SaaS->>PG: Add items to table bill
        SaaS->>Redis: Publish new-order event
        Redis->>KDS: "New Order - Table 5"
        Note over KDS: Table 5 -> Yellow (Awaiting Order)<br/>Stock deduction is queued
        SaaS-->>Customer: "Order sent to kitchen"
    else Out of Stock
        SaaS-->>Customer: "This item is currently sold out"
    end
```
> **Performance Target:** Total latency from order confirmation to display on the KDS $\le 1\text{ second}$ (NFR-1).

---

### Scenario 2: Closing a Table Bill and Issuing the Check

| Element | Description |
| :--- | :--- |
| **Title / Name** | Cashier closes a table bill and issues the digital check |
| **Goal** | The cashier accurately calculates the closing table's bill and frees the table for new guests. |
| **Actors** | Cashier, SaaS System, Waiter Tablet |
| **Preconditions** | The cashier is logged in; the table has unpaid orders with "Ready" or "Delivered" status. |
| **Trigger** | The cashier selects the table and presses "Close Bill". |
| **Postconditions** | The check is saved, the amount is added to revenue, the table becomes "Empty"; the action is logged with user and time (FR-2, NFR-11). |

#### Main Flow
1. The system calculates the items, taxes, and total amount on the table.
2. The system shows the digital check on screen.
3. The cashier confirms the payment.
4. The system sets the table status to **"Empty"** and reflects it on waiter tablets.

#### Alternative Flows
* **A — Order not ready/delivered:** If the table has an order that is not "Ready/Delivered", the system warns and does not close the bill.
* **B — Unauthorized user:** The action is rejected for a user without the cashier role.
