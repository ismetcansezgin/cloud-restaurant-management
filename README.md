# Cloud-Based Restaurant Order & Kitchen Management System

> **Software Engineering Course Project**  
> A multi-tenant, cloud-native (SaaS) real-time restaurant ordering and Kitchen Display System (KDS) supporting waiter tablet order entry and customer QR self-ordering.

## Project Overview

During busy rush hours, taking orders on paper and carrying physical slips to the kitchen leads to delays, order errors, and poor visibility into preparation order. This project specifies a cloud-based multi-tenant SaaS platform built around **PostgreSQL**, **Redis**, **WebSocket**, and **Kubernetes** where orders placed via waiter tablets or table QR codes reach the Kitchen Display System (KDS) in under 1 second, while tracking real-time table statuses, stock levels, digital checkouts, and revenue reports.

## Group Members & Responsibilities

For the full breakdown of each member's tasks and deliverables, see **[`RESPONSIBILITIES.md`](./RESPONSIBILITIES.md)**.

| Member | Primary Area |
| :--- | :--- |
| **Aydın Güler** | System Architecture, Demo Video, Slide Deck Production & Repository Management |
| **İsmet Can Sezgin** | Non-Functional Requirements (NFR 1–13), Traceability Matrix, Scenario Analysis & Repo Alignment |
| **Metehan Karagül** | Project Scope, Stakeholder Analysis & User Stories (US 1–5 / INVEST) |
| **Engin Deniz Yazar** | Functional Requirements (FR 1–9) & Use Case Modeling |

## Project Documents & Presentations

- **Implementation Plan (Dec 3 – Jan 5):** [`docs/IMPLEMENTATION_PLAN.md`](./docs/IMPLEMENTATION_PLAN.md) — Detailed 34-day sprint schedule, tech stack, service architecture, and per-member daily tasks.

All course presentation decks are stored in [`docs/presentations/`](./docs/presentations/):

| Document | Slides | Description |
| :--- | :---: | :--- |
| [Restaurant_SaaS_Requirements_Analysis.pdf](./docs/presentations/Restaurant_SaaS_Requirements_Analysis.pdf) | 22 | Latest comprehensive Requirements Analysis (with QR ordering): 5 User Stories, 9 FRs, 13 NFRs, Traceability Matrix, and Scenarios 1 & 2. |
| [Restaurant_SaaS_Architecture_and_Demo.pdf](./docs/presentations/Restaurant_SaaS_Architecture_and_Demo.pdf) | 15 | System scope, requirements overview, Use Case Diagram, Cloud Microservices Architecture, and 1-minute demo flow overview. |
| [Restaurant_SaaS_Requirements.pptx](./docs/presentations/Restaurant_SaaS_Requirements.pptx) | 16 | PowerPoint slide deck including team roster, speaker notes, and embedded 1-minute order-flow demo video. |
| [Restaurant_SaaS_Requirements_NoQR.pdf](./docs/presentations/Restaurant_SaaS_Requirements_NoQR.pdf) | 14 | Initial baseline Requirements Analysis specification prior to the QR self-ordering expansion. |

## Implementation Progress

### Day 01 — Monorepo Setup, Toolchain Pinning & API Contract Freeze (Dec 3, 2026)

Day 01 established the shared monorepo foundation, Git workflow, runtime toolchains, and a frozen cross-service REST/WebSocket API contract so all 4 team members can build services and frontend views in parallel without integration drift.

- **Monorepo Scaffolding & Git Workflow (`@aydin-eng` — `dev`):**
  - Initialized the monorepo layout (`services/`, `frontend/`, `infra/nginx/`, `k8s/`, `tests/`) covering all 6 backend microservices (`auth-service`, `menu-stock-service`, `order-service`, `realtime-gateway`, `stock-worker`, `billing-reports-service`) and `services/shared/`.
  - Added repository workflow guidelines ([`CONTRIBUTING.md`](./CONTRIBUTING.md)), code ownership rules ([`.github/CODEOWNERS`](./.github/CODEOWNERS)), PR template ([`.github/PULL_REQUEST_TEMPLATE.md`](./.github/PULL_REQUEST_TEMPLATE.md)), shared environment template ([`.env.example`](./.env.example)), and the initial billing/reports contract draft ([`docs/billing-reports-contract-draft.md`](./docs/billing-reports-contract-draft.md)).
- **Frontend Route Map & Node Toolchain (`@Metehan29` — PR #1, merged into `dev`):**
  - Mapped all role-based frontend routes (Auth, Waiter Table/Order, Kitchen Display System, Customer QR Self-Ordering, Cashier, and Manager dashboards) in [`frontend/ROUTES.md`](./frontend/ROUTES.md).
  - Pinned Node.js 20+ via [`frontend/.nvmrc`](./frontend/.nvmrc) and [`frontend/.node-version`](./frontend/.node-version), and completed frontend review of the billing/reports API contract.
- **Auth, Menu, RLS Contracts & Python Toolchain (`@Nizco07` — PR #2, merged into `dev`):**
  - Pinned Python 3.12 and backend dependencies ([`.python-version`](./.python-version), [`pyproject.toml`](./pyproject.toml), [`requirements.txt`](./requirements.txt), [`requirements-dev.txt`](./requirements-dev.txt)).
  - Specified the PostgreSQL 16 multi-tenant **Row-Level Security (RLS)** isolation strategy (`NFR-4`, `NFR-11`) and the Auth/RBAC, Menu, Table Plan, Stock, and Audit Log REST contracts in [`docs/api-contract.md`](./docs/api-contract.md).
- **Order, QR, KDS, WebSocket, Stock Worker & Contract Freeze (`@ismetcansezgin` — PR #3, merged into `dev`):**
  - Completed [`docs/api-contract.md`](./docs/api-contract.md) with `order-service` (`Idempotency-Key` + SHA-256 request hashing, atomic conditional stock reservation, Waiter & Customer QR ordering, KDS FIFO lifecycle & cancellation stock restore), `realtime-gateway` (`WSS /ws` tenant-isolated rooms, 5 canonical events, heartbeat), and `stock-worker` (Redis queue + DLQ idempotent processing).
  - Consolidated `billing-reports-service` into [`docs/api-contract.md`](./docs/api-contract.md) (resolving all review notes and marking the draft superseded), hardened Auth/RLS/QR specs (`POSTGRES_ADMIN_USER` vs non-superuser `POSTGRES_APP_USER`, logout Redis `jti` revocation, rotatable QR tokens via `tables.qr_version`), aligned [`.env.example`](./.env.example) and [`frontend/ROUTES.md`](./frontend/ROUTES.md), and froze the Day 01 contract across all 4 members.

## Repository Structure

```text
.
├── README.md
├── RESPONSIBILITIES.md
├── .gitignore
└── docs/
    ├── IMPLEMENTATION_PLAN.md
    └── presentations/
        ├── Restaurant_SaaS_Requirements_Analysis.pdf
        ├── Restaurant_SaaS_Architecture_and_Demo.pdf
        ├── Restaurant_SaaS_Requirements.pptx
        └── Restaurant_SaaS_Requirements_NoQR.pdf
```
