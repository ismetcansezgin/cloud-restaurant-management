# Architecture & System Design

## 1. High-Level Architectural Pattern
The system is built as a **cloud-native, multi-tenant microservices architecture** operating inside a Kubernetes cluster, leveraging asynchronous messaging for low-latency notifications and background processing.

---

## 2. Component Diagram

```mermaid
flowchart TD
    subgraph Clients["Frontend Web Apps (HTML5 / Vue / React)"]
        WApp["Waiter Tablet Client"]
        KDSApp["Kitchen Display Client"]
        MgmtApp["Cashier & Manager Portal"]
    end

    subgraph Gateway["Edge & Ingress Layer"]
        Ingress["Kubernetes Ingress (TLS 1.3 / WSS Termination)"]
    end

    subgraph K8sServices["Kubernetes Services (Horizontal Pod Autoscaling)"]
        AuthSvc["Auth & Tenant Service<br/>- JWT Authentication<br/>- Role-based permissions<br/>- Tenant context"]
        OrderSvc["Order Service<br/>- Order lifecycle<br/>- Table assignment<br/>- Idempotency control"]
        MenuSvc["Menu & Stock Service<br/>- Menu catalog<br/>- Price tiers<br/>- Inventory levels"]
        BillingSvc["Billing & Reports Service<br/>- Bill calculations<br/>- Payment logs<br/>- Analytics queries"]
        RTGateway["Realtime Gateway<br/>- WebSocket connections<br/>- Room/tenant channels"]
        StockWorker["Stock Worker Daemon<br/>- Asynchronous queue consumer<br/>- Deducts ingredients/items"]
    end

    subgraph DataStorage["Persistence & Messaging Tier"]
        Postgres[("PostgreSQL Cluster<br/>- Row-Level Security (RLS) / Multi-Tenant<br/>- ACID transactional consistency")]
        RedisCluster[("Redis Cluster<br/>- Pub/Sub channel for live events<br/>- Job queues for stock deductions<br/>- Session & cache storage")]
    end

    Clients -->|HTTPS & WSS| Ingress
    Ingress --> AuthSvc
    Ingress --> OrderSvc
    Ingress --> MenuSvc
    Ingress --> BillingSvc
    Ingress --> RTGateway

    OrderSvc -->|Save Order| Postgres
    OrderSvc -->|Publish Event 'new_order'| RedisCluster
    OrderSvc -->|Enqueue Stock Task| RedisCluster

    RedisCluster -->|Pub/Sub Stream| RTGateway
    RedisCluster -->|Pop Job| StockWorker

    StockWorker -->|Update Inventory| Postgres
    MenuSvc --> Postgres
    BillingSvc --> Postgres
    AuthSvc --> Postgres

    RTGateway -->|WebSocket Push| KDSApp
    RTGateway -->|WebSocket Push| WApp
```

---

## 3. Real-Time Interaction Flow (Sequence Diagram)

```mermaid
sequenceDiagram
    autonumber
    actor Waiter as Waiter (Tablet)
    participant LB as Ingress / Load Balancer
    participant OrderSvc as Order Service
    participant DB as PostgreSQL
    participant Redis as Redis (Pub/Sub & Queue)
    participant RTGW as Realtime Gateway
    actor Chef as KDS (Kitchen Display)
    participant Worker as Stock Worker

    Waiter->>LB: POST /api/v1/orders (Table 5, Items, Idempotency-Key)
    LB->>OrderSvc: Forward Request
    OrderSvc->>DB: Check stock availability (FR-5)
    alt Out of Stock
        OrderSvc-->>Waiter: 400 Bad Request ("This item is currently sold out")
    else In Stock
        OrderSvc->>DB: INSERT order & order_items (Table 5 Bill)
        OrderSvc->>Redis: PUBLISH event "new_order" (tenant_id, table: 5, items)
        OrderSvc->>Redis: LPUSH queue:stock_deduction (order_id)
        OrderSvc-->>Waiter: 201 Created ("Order sent to kitchen")
        par Real-Time Broadcast (Target <= 1 second)
            Redis->>RTGW: Event "new_order"
            RTGW->>Chef: WebSocket Broadcast: "New Order - Table 5" (Audio/Visual Alert)
            RTGW->>Waiter: WebSocket Broadcast: Table 5 Status -> "Awaiting Order" (Yellow)
        and Asynchronous Worker
            Redis->>Worker: Consume queue:stock_deduction
            Worker->>DB: Decrement inventory balances
        end
    end
```

---

## 4. Multi-Tenancy Strategy
* **Data Isolation:** Enforced via `tenant_id` foreign keys combined with PostgreSQL **Row-Level Security (RLS)** policies to ensure tenants cannot access each other's orders, menu, or revenue data.
* **WebSocket Isolation:** WebSocket subscription channels are partitioned per tenant (`tenant:{id}:kds`, `tenant:{id}:tables`).
* **Audit Logging:** Every state transition (`ORDER_CREATED`, `ORDER_READY`, `BILL_CLOSED`) is logged with `tenant_id`, `user_id`, and client IP.
