# Use Cases & Scenario Analysis

## 1. Actors

* **Waiter:** Operates mobile/tablet devices at tables; selects tables, enters customer orders, tracks preparation status.
* **Head Chef:** Monitors kitchen display terminals; prepares dishes in arrival order, marks completed items/orders as "Ready".
* **Cashier:** Operates the cash register/POS screen; generates checks, applies taxes, closes bills, clears table states.
* **Manager:** Accesses administrative dashboard; configures menu items, manages inventory, sets table floor plans, analyzes revenue reports.

---

## 2. Use Case Diagram

```mermaid
flowchart LR
    subgraph SystemBoundary["Restaurant Order & Kitchen Management System (SaaS)"]
        UC_Login(("Log In<br/>(FR-7)"))
        UC_TableStatus(("View Table Status<br/>(FR-4)"))
        UC_EnterOrder(("Enter Order<br/>(FR-1)"))
        UC_CheckStock(("Check Stock<br/>(FR-5)"))
        UC_KDSView(("View Orders on KDS<br/>(FR-3)"))
        UC_MarkReady(("Mark Order Ready<br/>(FR-3)"))
        UC_CloseBill(("Close Bill & Issue Check<br/>(FR-2)"))
        UC_MenuMgmt(("Manage Menu & Table Plan<br/>(FR-6)"))
        UC_StockMgmt(("Manage Stock<br/>(FR-5, FR-6)"))
        UC_Reports(("View Revenue Report<br/>(FR-8)"))
    end

    Waiter["🧑‍🍳 Waiter"]
    Chef["👨‍🍳 Head Chef"]
    Cashier["💵 Cashier"]
    Manager["📊 Manager"]

    Waiter --> UC_TableStatus
    Waiter --> UC_EnterOrder
    UC_EnterOrder -.->|«include»| UC_CheckStock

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

## 3. Scenario Analysis: Waiter Enters an Order from Tablet

| Field | Specification |
| :--- | :--- |
| **Scenario Name** | Waiter Enters an Order from Tablet |
| **Primary Goal** | Waiter enters a table's order on the tablet and it reaches the kitchen instantly. |
| **Actors** | Waiter, SaaS System (Order Service, Redis, Realtime Gateway), Kitchen KDS |
| **Preconditions** | Waiter is authenticated and has selected an active table (e.g., Table 5). |
| **Trigger** | Waiter clicks "Confirm Order". |
| **Postcondition** | Order is saved in PostgreSQL, stock deduction job queued, kitchen display alerted and starts preparation. |

### Main Flow
1. Waiter selects menu items and clicks "Confirm Order".
2. System checks item stock status in real time.
3. System saves the order items under Table 5's active bill in PostgreSQL.
4. System publishes a "New Order – Table 5" event through Redis Pub/Sub.
5. Realtime Gateway pushes the notification via WebSocket to the KDS.
6. Kitchen display triggers visual and audio indicators and lists the order in FIFO order.
7. Table 5 status updates to **Yellow** ("Awaiting Order") on all waiter tablets.
8. Tablet confirms to the waiter: *"Order sent to kitchen"*.

### Alternative Flows
* **A1: Item Out of Stock:**
  - At step 2, if any item is marked "sold out" or has insufficient stock, the system returns an error: *"This item is currently sold out"*.
  - The item is flagged in red, and the order cannot be submitted until removed or substituted.
