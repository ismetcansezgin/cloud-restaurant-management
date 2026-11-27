# Group Members & Responsibilities

**Project:** Cloud-Based Restaurant Order & Kitchen Management System  
**Course:** Software Engineering / Requirements Engineering

This document outlines each group member's role, primary responsibilities, and associated project deliverables.

---

## Summary Table

| Member | Primary Area | Key Responsibilities | Deliverables |
| :--- | :--- | :--- | :--- |
| **Aydın Güler** | Architecture, Demo Video & Repository | Multi-tenant cloud microservices architecture, 1-minute order-flow demo video, PowerPoint deck assembly, GitHub repository setup & version management | [Architecture & Demo PDF](./docs/presentations/Restaurant_SaaS_Architecture_and_Demo.pdf), [Requirements PPTX (with Demo Video)](./docs/presentations/Restaurant_SaaS_Requirements.pptx) |
| **İsmet Can Sezgin** | Non-Functional Requirements, Traceability & Scenarios | Non-Functional Requirements (NFR-1 to NFR-13) and verification methods, Traceability Matrix (`US → FR → NFR`), Scenario-Based Analysis (Scenarios 1 & 2) & interaction/sequence diagrams, repository compliance alignment | [Requirements Analysis PDF](./docs/presentations/Restaurant_SaaS_Requirements_Analysis.pdf), [README.md](./README.md), [RESPONSIBILITIES.md](./RESPONSIBILITIES.md) |
| **Metehan Karagül** | Project Scope, Stakeholders & User Stories | Problem/solution framing, stakeholder and actor identification, User Stories (US-1 to US-5) in long format with acceptance criteria, Product Backlog summary & INVEST validation | [Requirements Analysis PDF](./docs/presentations/Restaurant_SaaS_Requirements_Analysis.pdf), [Baseline Requirements PDF](./docs/presentations/Restaurant_SaaS_Requirements_NoQR.pdf) |
| **Engin Deniz Yazar** | Functional Requirements & Use Case Modeling | Functional Requirements (FR-1 to FR-9) with preconditions and postconditions including QR ordering (FR-4), system boundary & Use Case Diagram modeling | [Requirements Analysis PDF](./docs/presentations/Restaurant_SaaS_Requirements_Analysis.pdf), [Architecture & Demo PDF](./docs/presentations/Restaurant_SaaS_Architecture_and_Demo.pdf) |

---

## Detailed Breakdown by Member

### Aydın Güler
- Designed the multi-tenant, cloud-native microservices architecture (Kubernetes, TLS 1.3 Ingress, PostgreSQL, Redis Pub/Sub & Job Queue, WebSocket Realtime Gateway, Stock Worker).
- Created and embedded the 1-minute order-flow demo video illustrating sub-second order transmission from tablet to Kitchen Display System (KDS).
- Assembled and formatted the PowerPoint presentation deck (`Restaurant_SaaS_Requirements.pptx`) including speaker notes.
- Initialized the shared GitHub repository and managed initial document uploads and collaborator access.

### İsmet Can Sezgin
- Defined all 13 measurable and testable Non-Functional Requirements (**NFR-1** through **NFR-13**) covering performance (`≤ 1 s` latency), scalability (`100` concurrent restaurants), availability (`99.9%`), security (tenant isolation, password hashing, TLS 1.3), reliability, usability, data integrity, backup/recovery, KVKK compliance, auditability, portability, and zero-downtime maintainability, together with their verification methods.
- Built the Requirements Traceability Matrix mapping User Stories to Functional and Non-Functional Requirements (`US → FR → NFR`).
- Authored Scenario-Based Analysis (**Scenario 1:** Customer/Waiter Order Flow and **Scenario 2:** Closing a Table Bill and Issuing the Check) along with their main/alternative flows and interaction diagrams.
- Audited and streamlined the repository documentation (`README.md` and `RESPONSIBILITIES.md`) to ensure alignment with course submission requirements.

### Metehan Karagül
- Defined the project problem statement, cloud SaaS solution overview, and core system stakeholders/actors (Waiter, Head Chef, Customer, Cashier, Restaurant Manager).
- Authored all 5 User Stories (**US-1** to **US-5**) in long format (Title, Short Story, Description, Acceptance Criteria, Priority, and Dependencies).
- Compiled the Product Backlog summary and verified compliance with **INVEST** principles.

### Engin Deniz Yazar
- Specified all 9 Functional Requirements (**FR-1** to **FR-9**) with clear actor/action/condition/output structures, preconditions, and postconditions, including the Customer QR Self-Ordering addition (**FR-4**).
- Modeled the system boundary and **Use Case Diagram** covering all actors and `«include»` relationships (Stock Check and Authentication).

---

## Shared Team Contributions
- All four members collaborated on reviewing requirements quality (atomic, measurable, testable, traceable), expanding the initial baseline specification (`NoQR`) to support customer QR self-ordering, and preparing the class presentations.
