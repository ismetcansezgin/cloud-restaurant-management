# Cloud-Based Restaurant Order & Kitchen Management System

> **Software Engineering & Requirements Engineering Course Project**  
> A multi-tenant, cloud-native (SaaS) real-time restaurant ordering and kitchen display system (KDS) supporting waiter tablet entry and customer self-ordering via QR code.

[![Status](https://img.shields.io/badge/Status-Specification%20%26%20Design-blue.svg)](#)
[![Architecture](https://img.shields.io/badge/Architecture-Multi--Tenant%20Microservices-green.svg)](#)
[![Stack](https://img.shields.io/badge/Stack-PostgreSQL%20%7C%20Redis%20%7C%20WebSocket%20%7C%20K8s-orange.svg)](#)
[![Presentations](https://img.shields.io/badge/Presentations-PDF%20Included-red.svg)](./docs/presentations/)

---

## 📌 Executive Summary

### Problem
During busy restaurant rush hours, manually taking orders on paper and carrying physical order slips to the kitchen causes wasted time, order errors, and makes it hard to track order sequence in the kitchen.

### Solution
A cloud-based **Multi-Tenant SaaS platform** serving multiple restaurants concurrently:
- **Waiter Tablet Entry:** Waiters enter orders table-side via tablet web apps.
- **Customer QR Self-Ordering:** Customers scan table QR codes with their smartphones and order directly without installing any native app.
- **Instant KDS Delivery:** Confirmed orders stream instantly ($\le 1\text{ s}$) to the Kitchen Display System (KDS) via WebSocket & Redis pub/sub.
- **Real-Time Table Tracking:** Color-coded table statuses (`Empty`, `Occupied`, `Awaiting Order` - Yellow) keep the entire floor synchronized.
- **Automated Checkout:** Cashiers issue digitally calculated checks with items, taxes, and totals in seconds.
- **Management & Analytics:** Restaurant managers configure menus, manage live inventory/stock, and analyze revenue reports.

---

## 👥 System Stakeholders & Actors

| Actor | Role & Responsibilities |
| :--- | :--- |
| **Waiter** | Takes orders at tables using tablet/mobile devices, tracks table statuses (color-coded). |
| **Head Chef** | Monitors real-time incoming orders on the KDS in FIFO order and marks items/orders as "Ready". |
| **Customer** | Scans table QR code on their smartphone, browses menu, and places self-service orders. |
| **Cashier** | Generates digital checks/bills for closing tables, processes payments, marks tables empty. |
| **Restaurant Manager** | Configures menu items, manages live stock/pricing, configures table plans, and views revenue reports. |

---

## 🏗️ System Architecture

```mermaid
flowchart TD
    subgraph Clients["Frontend Clients"]
        W["Waiter Tablet<br/>(Web App / WebSocket)"]
        C["Customer Smartphone<br/>(Web App / QR Scan)"]
        K["Kitchen Display System (KDS)<br/>(Web App / WebSocket)"]
        M["Cashier & Manager<br/>(Web Dashboard)"]
    end

    LB["Ingress / Load Balancer<br/>TLS 1.3 (HTTPS + WSS)"]

    subgraph K8s["Kubernetes Cluster (Stateless Pods - Horizontal Auto-Scaling)"]
        AUTH["Auth & Tenant Service<br/>(FR-8)"]
        ORDER["Order Service<br/>(FR-1, FR-3, FR-4, FR-5)"]
        MENU["Menu & Stock Service<br/>(FR-6, FR-7)"]
        BILLING["Billing & Reports Service<br/>(FR-2, FR-9)"]
        RT_GW["Realtime Gateway<br/>(WebSocket Push)"]
        WORKER["Stock Worker<br/>(Queue Consumer)"]
    end

    subgraph DataTier["Data & Message Layer"]
        PG[("PostgreSQL<br/>Tenant-Isolated Data<br/>Hourly / Daily Backups")]
        REDIS[("Redis<br/>Pub/Sub · Job Queue · Cache")]
    end

    W -->|HTTPS / WSS| LB
    C -->|HTTPS| LB
    K -->|HTTPS / WSS| LB
    M -->|HTTPS / WSS| LB

    LB --> AUTH
    LB --> ORDER
    LB --> MENU
    LB --> BILLING
    LB --> RT_GW

    ORDER -->|Persist Order| PG
    ORDER -->|Publish 'New Order'| REDIS
    ORDER -->|Queue Stock Deduction| REDIS

    REDIS -->|Consume Job| WORKER
    WORKER -->|Update Stock| PG

    REDIS -->|Pub/Sub Event| RT_GW
    RT_GW -->|Push Update| K
    RT_GW -->|Push Status Update| W
    BILLING --> PG
    MENU --> PG
    AUTH --> PG
```

### Order Flow Lifecycle
1. **Order Creation:** Waiter tablet or Customer phone (via QR) confirms order $\rightarrow$ Ingress/LB $\rightarrow$ **Order Service**.
2. **Persistence & Stock Check:** Order Service validates inventory (FR-6) and saves the order to **PostgreSQL**.
3. **Real-time Event:** Order Service publishes `new_order` event to **Redis Pub/Sub**.
4. **Instant Notification:** **Realtime Gateway** consumes the event and broadcasts it via WebSocket to KDS and waiter tablets in $\le 1\text{ s}$ (NFR-1).
5. **Asynchronous Stock Deduction:** Stock deduction is dispatched to a background queue consumer (**Stock Worker**).
6. **Preparation:** Chef prepares dishes in FIFO order and marks items `Ready` on KDS $\rightarrow$ Waiter notified.
7. **Checkout:** Cashier closes bill $\rightarrow$ Table status set to `Empty` $\rightarrow$ Revenue registered.

---

## 📋 Requirements Overview

### 5 User Stories (US)

| ID | Role | Story | Priority | Dependency |
| :--- | :--- | :--- | :--- | :--- |
| **US-1** | Waiter | Instant order entry from tablet | High | Menu, table plan |
| **US-2** | Head Chef | Viewing orders on KDS in real time | High | WebSocket infrastructure |
| **US-3** | Customer | Ordering via table QR code from phone | High | US-1, US-2, stock data |
| **US-4** | Cashier | Closing table bill and issuing check | High | US-1 |
| **US-5** | Restaurant Manager | Menu, stock, and revenue management | Medium-High | FR-8 (roles) |

> **INVEST Compliance:** All user stories are *Independent, Negotiable, Valuable, Estimable, Small, and Testable*.

### 9 Functional Requirements (FR)

| ID | Title | Description | Preconditions | Postconditions |
| :--- | :--- | :--- | :--- | :--- |
| **FR-1** | **Order Entry from Waiter Tablet** | Authorized waiters select active tables, add items to cart, and confirm orders. | Logged in; table selected. | Order added to bill; sent to KDS. |
| **FR-2** | **Invoice / Check Generation** | Generates digital check with items, taxes, and total amount. | Unpaid orders with "Ready"/"Delivered". | Table becomes "Empty"; revenue updated. |
| **FR-3** | **Order Tracking on KDS** | Chronological order list, arrival alerts, chef marks order "Ready". | Chef logged in; order confirmed. | Order marked "Ready"; waiter notified. |
| **FR-4** | **Customer Ordering via QR Code** | Customer scans table QR code, browses menu, and places order. | QR code scanned; menu opened. | Order added to bill, sent to KDS. |
| **FR-5** | **Color-Coded Table Status Display** | Shows table states (`Empty`, `Occupied`, `Awaiting Order` - Yellow) in real time. | Table plan configured. | Real-time color updates across all tablets. |
| **FR-6** | **Stock Check and Deduction** | Prevents ordering out-of-stock items ("sold out"); queues stock deduction. | Stock quantities defined. | Sold-out item blocked; stock decremented. |
| **FR-7** | **Menu and Table Plan Management** | Manager adds items, edits prices/stock, and defines table layout. | Logged in as Manager. | Changes reflected instantly across interfaces. |
| **FR-8** | **Authentication and Role Management** | Authorizes users by role (Waiter, Chef, Cashier, Manager); rejects failed logins. | Account defined under tenant. | Role-specific screens open; access restricted. |
| **FR-9** | **Revenue Report** | Generates total revenue and items-sold reports for selected date ranges. | At least one check closed. | Revenue reports rendered consistently. |

### 13 Non-Functional Requirements (NFR)

* **NFR-1 (Performance):** Order dispatch to KDS latency $\le 1\text{ second}$ (via WebSocket).
* **NFR-2 (Scalability):** Auto-scales on Kubernetes to serve $\ge 100\text{ restaurants}$ concurrently.
* **NFR-3 (Availability):** $99.9\%$ uptime rate, excluding planned maintenance.
* **NFR-4 (Security - Storage):** Tenant database records isolated; passwords hashed with salted SHA-256 / Argon2.
* **NFR-5 (Security - Transport):** All HTTP and WebSocket communication encrypted with TLS 1.3.
* **NFR-6 (Reliability):** Failover to backup resources within 60 seconds; no confirmed order lost.
* **NFR-7 (Usability):** $\ge 90\%$ of new waiters enter their first order within 2 minutes without external help.
* **NFR-8 (Data Integrity):** Relational integrity across orders, checks, and stock; no duplicate orders on retry.
* **NFR-9 (Backup & Recovery):** Hourly incremental backups, daily full backups; RTO $\le 30\text{ minutes}$.
* **NFR-10 (Compliance):** Personal data of customers and employees processed in compliance with KVKK.
* **NFR-11 (Auditability):** Order creation, cancellation, and bill closing logged with timestamp and user ID (retained 12 months).
* **NFR-12 (Portability):** Customer and staff interfaces run in modern mobile/tablet browsers (iOS Safari, Android Chrome) with no app install.
* **NFR-13 (Maintainability):** System updates deployed via Kubernetes rolling update strategy with zero downtime.

---

## 📁 Repository Structure

```text
├── docs/
│   ├── requirements.md         # Detailed FR & NFR breakdown, INVEST checks, traceability
│   ├── architecture.md         # Microservices architecture, sequence flows, pub/sub design
│   ├── use-cases.md            # Use case specifications, QR ordering & checkout scenarios
│   └── presentations/          # Original course presentations & slide decks (PDF)
│       ├── Restaurant_SaaS_Requirements_Analysis.pdf    # 22-page comprehensive analysis
│       ├── Restaurant_SaaS_Architecture_and_Demo.pdf   # 15-page architecture & demo flow
│       └── Restaurant_SaaS_Requirements_NoQR.pdf       # Initial 14-page baseline
├── src/                        # Application source code (backend services & web apps)
├── k8s/                        # Kubernetes manifests and Helm charts
├── tests/                      # Unit, integration, and load tests
├── .gitignore                  # Environment and build ignore rules
└── README.md                   # Main project overview
```

---

## 📑 Course Presentations & Slides
The presentation slide decks provided for the course are preserved in the repository:
- [Restaurant_SaaS_Requirements_Analysis.pdf](./docs/presentations/Restaurant_SaaS_Requirements_Analysis.pdf) *(22 slides: User Stories, FR 1-9, NFR 1-13, Traceability, Scenarios 1 & 2)*
- [Restaurant_SaaS_Architecture_and_Demo.pdf](./docs/presentations/Restaurant_SaaS_Architecture_and_Demo.pdf) *(15 slides: Scope, Architecture, Microservices, Demo Video)*
- [Restaurant_SaaS_Requirements_NoQR.pdf](./docs/presentations/Restaurant_SaaS_Requirements_NoQR.pdf) *(14 slides: Baseline Requirements)*
