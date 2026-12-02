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
