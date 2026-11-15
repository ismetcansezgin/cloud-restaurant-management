# Cloud-Based Restaurant Order & Kitchen Management System

> **Software Engineering & Requirements Engineering Course Project**  
> A multi-tenant, cloud-native (SaaS) real-time restaurant ordering and kitchen display system (KDS).

[![Status](https://img.shields.io/badge/Status-Specification%20%26%20Design-blue.svg)](#)
[![Architecture](https://img.shields.io/badge/Architecture-Multi--Tenant%20Microservices-green.svg)](#)
[![Stack](https://img.shields.io/badge/Stack-PostgreSQL%20%7C%20Redis%20%7C%20WebSocket%20%7C%20K8s-orange.svg)](#)

---

## 📌 Executive Summary

### Problem
In busy restaurant rush hours, manually taking orders on paper and carrying physical order slips to the kitchen results in significant time loss, communication bottlenecks, and frequent order mistakes (wrong dishes, delayed preparation, missing items).

### Solution
A multi-tenant **Cloud SaaS platform** connecting front-of-house staff directly with the kitchen and back-office:
- Waiters take orders table-side via tablet web apps.
- Confirmed orders stream instantly ($\le 1\text{ s}$) to the Kitchen Display System (KDS) via WebSocket & Redis pub/sub.
- Kitchen staff track order status in real time and mark preparation stages.
- Cashiers handle digital checkouts with automated tax and total calculation.
- Managers manage menus, monitor stock levels, and analyze revenue reports across tenant branches.

---

## 👥 System Stakeholders & Actors

| Actor | Role & Responsibilities |
| :--- | :--- |
| **Waiter** | Takes orders at tables using tablet/mobile devices, tracks table statuses (color-coded). |
| **Head Chef** | Monitors real-time incoming orders on the KDS in FIFO order and marks items/orders as "Ready". |
| **Cashier** | Generates digital checks/bills for closing tables, processes payments, marks tables empty. |
| **Manager** | Configures menu items, manages live stock/pricing, configures table plans, and views revenue reports. |

---

## 🏗️ System Architecture

```mermaid
flowchart TD
    subgraph Clients["Frontend Clients"]
        W["Waiter Tablet<br/>(Web App / WebSocket)"]
        K["Kitchen Display System (KDS)<br/>(Web App / WebSocket)"]
        M["Cashier & Manager<br/>(Web Dashboard)"]
    end

    LB["Ingress / Load Balancer<br/>TLS 1.3 (HTTPS + WSS)"]

    subgraph K8s["Kubernetes Cluster (Stateless Pods - Horizontal Auto-Scaling)"]
        AUTH["Auth & Tenant Service<br/>(FR-7)"]
        ORDER["Order Service<br/>(FR-1, FR-3, FR-4)"]
        MENU["Menu & Stock Service<br/>(FR-5, FR-6)"]
        BILLING["Billing & Reports Service<br/>(FR-2, FR-8)"]
        RT_GW["Realtime Gateway<br/>(WebSocket Push)"]
        WORKER["Stock Worker<br/>(Queue Consumer)"]
    end

    subgraph DataTier["Data & Message Layer"]
        PG[("PostgreSQL<br/>Tenant-Isolated Data<br/>Hourly / Daily Backups")]
        REDIS[("Redis<br/>Pub/Sub · Job Queue · Cache")]
    end

    W -->|HTTPS / WSS| LB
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
1. **Order Creation:** Waiter confirms order on tablet $\rightarrow$ Ingress/LB $\rightarrow$ **Order Service**.
2. **Persistence:** Order Service verifies stock (FR-5) and records order to **PostgreSQL**.
3. **Real-time Event:** Order Service publishes `new_order` event to **Redis Pub/Sub**.
4. **Instant Notification:** **Realtime Gateway** consumes the event and broadcasts it via WebSocket to KDS and waiter tablets in $\le 1\text{ s}$ (NFR-1).
5. **Asynchronous Stock Deduction:** Stock deduction is dispatched to a background queue consumer (**Stock Worker**).
6. **Order Preparation & Serving:** Chef marks order `Ready` $\rightarrow$ Waiter notified $\rightarrow$ Food delivered.
7. **Checkout:** Cashier closes bill $\rightarrow$ Table status set to `Empty` $\rightarrow$ Revenue registered.

---

## 📋 Requirements Overview

### User Stories (US)

* **US-1 (Instant Order Entry):** *As a waiter*, I want to enter table orders via tablet, *so that* I don't waste time physically delivering order slips to the kitchen.
* **US-2 (Viewing Orders on KDS):** *As a head chef*, I want to view new orders in real time on the kitchen screen, *so that* dishes are prepared chronologically without delay.
* **US-3 (Check & Billing):** *As a cashier*, I want to view ordered items, applied taxes, and totals to issue checks quickly and accurately.
* **US-4 (Management & Analytics):** *As a manager*, I want to manage menus, table layouts, stock, and view revenue analytics for selected periods.

### Functional Requirements (FR)

| ID | Title | Description |
| :--- | :--- | :--- |
| **FR-1** | **Order Entry from Waiter Tablet** | Authorized waiters select active tables, add menu items to the cart, and confirm orders. |
| **FR-2** | **Invoice / Check Generation** | Generates digital checks with consumed items, taxes, and grand totals upon table closing. |
| **FR-3** | **KDS Order Tracking** | Lists orders chronologically, issues audio/visual alerts on arrival, supports marking orders as "Ready". |
| **FR-4** | **Table Status Colors** | Displays table states in real-time on tablet maps (`Empty`, `Occupied`, `Awaiting Order` - Yellow). |
| **FR-5** | **Stock Control** | Blocks out-of-stock items ("sold out") and queues asynchronous stock deduction for confirmed orders. |
| **FR-6** | **Menu & Table Plan Management** | Managers configure categories, dishes, prices, stock levels, and floor table plans. |
| **FR-7** | **Authentication & Roles** | Role-Based Access Control (RBAC: Waiter, Chef, Cashier, Manager) with strict tenant boundaries. |
| **FR-8** | **Revenue Report** | Generates sales analytics, revenue aggregates, and product sales counts for date ranges. |

### Non-Functional Requirements (NFR)

* **NFR-1 (Performance):** Order dispatch to KDS latency $\le 1\text{ second}$ (WebSocket).
* **NFR-2 (Scalability):** Auto-scales on Kubernetes to support $\ge 100\text{ restaurants}$ concurrently.
* **NFR-3 (Availability):** $99.9\%$ cloud uptime (excluding scheduled maintenance).
* **NFR-4 (Security - Storage):** Multi-tenant data isolation; password hashes stored with salted SHA-256 / Argon2.
* **NFR-5 (Security - Transport):** All client-server traffic encrypted with TLS 1.3 (HTTPS + WSS).
* **NFR-6 (Reliability):** Failover within 60 seconds; guaranteed zero lost confirmed orders.
* **NFR-7 (Usability):** $90\%$ of first-time waiters can successfully place an order within 2 minutes without external assistance.
* **NFR-8 (Data Integrity):** Idempotent order processing (no duplicates on network retries) and relational foreign-key consistency.
* **NFR-9 (Backup & Recovery):** Hourly incremental backups, daily full backups; recovery time objective (RTO) $\le 30\text{ minutes}$.
* **NFR-10 (Compliance):** Employee personal data processed in strict compliance with KVKK / GDPR.
* **NFR-11 (Auditability):** Comprehensive audit logging for order and billing transactions with timestamp and user ID, retained for 12 months.
* **NFR-12 (Portability):** Web clients responsive and fully functional in modern mobile/tablet browsers (iOS Safari, Android Chrome) without native app installation.
* **NFR-13 (Maintainability):** Zero-downtime rolling deployments on Kubernetes.

---

## 🛠️ Technology Stack

| Layer | Technology |
| :--- | :--- |
| **Frontend** | Responsive Web App (HTML5/React/Vue), WebSocket Client |
| **Backend Services** | Node.js / Go / Python (REST API, WebSocket Gateway) |
| **Database** | PostgreSQL (Multi-tenant relational schema) |
| **Cache & Message Broker** | Redis (Pub/Sub for real-time broadcasts, BullMQ/Streams for background workers) |
| **Orchestration & DevOps** | Docker, Kubernetes (K8s), Helm, GitHub Actions CI/CD |
| **Security & Ingress** | NGINX / Traefik Ingress with TLS 1.3 encryption |

---

## 📁 Repository Structure

```text
├── docs/
│   ├── requirements.md     # Detailed FR & NFR breakdown with verification strategies
│   ├── architecture.md     # In-depth architectural design, schemas, and pub/sub events
│   └── use-cases.md        # Use case specifications, actor interactions & flow diagrams
├── src/                    # Application source code (services & client apps)
├── k8s/                    # Kubernetes manifests and Helm charts
├── tests/                  # Unit, integration, and load tests
├── .gitignore              # Environment and dependency ignore rules
└── README.md               # Main project documentation
```

---

## 🚀 Getting Started

Detailed setup instructions, local development environment guides, and Docker Compose configurations will be documented as implementation begins.

Refer to [`docs/`](./docs/) for the complete specification documents.
