# WinterMesh X — Implementation Plan

**Team:** Forsaken | **Hackathon:** AWS Winter Hacks 2026  
**MVP Goal:** Deliver a working, tested, auditable disruption recovery platform with direct alternative trip allocation, atomic DynamoDB capacity guarantees, offline driver sync queue, and clear simulated vs live provenance.

---

## Scope Matrix

| Capability | Priority | Target Phase |
| --- | --- | --- |
| Git repo, monorepo structure, architecture/data/API docs, pure Python domain models & invariants | **MVP** | **Phase 1 (Current)** |
| Pure Python optimization engine (MCMF for unit seats + regret greedy/2-opt for groups/wheelchair) | **MVP** | Phase 2 |
| DynamoDB repository (atomic `TransactWriteItems`, conditional checks, idempotency, audit trail) | **MVP** | Phase 2 |
| Application use cases, Lambda/API Gateway handlers, local dev server, seed simulator (`SIMULATED`) | **MVP** | Phase 2 |
| Unit, API integration, concurrency (double-booking race), and failure-injection tests | **MVP** | Phase 2 |
| React + Vite + TS + Tailwind operator console (graph view, disruptions, plan review/commit, audit log, origin badges) | **MVP** | Phase 3 |
| Offline driver PWA view with IndexedDB persistent queue & retry/ack sync UI | **MVP** | Phase 3 |
| AWS SAM template (`template.yaml`), least-privilege IAM, Amplify Hosting config, smoke test | **MVP** | Phase 4 |
| Optional SQS async replanning worker + DLQ | *Optional* | Phase 4 |
| Multi-transfer journeys (time-expanded DAG, `MAX_TRANSFERS = 2`, heated-shelter preference) | *Stretch* | Phase 5 |
| AWS Cognito JWT auth + fine-grained Operator/Driver roles | *Stretch* | Phase 5 |

---

## Phase Breakdown & Exit Criteria

### Phase 1 — Foundation, Design & Domain Core *(Complete)*
- Initialize Git repository (`main`).
- Establish clean monorepo layout (`docs/`, `backend/`, `frontend/`, `infra/`).
- Produce `ARCHITECTURE.md`, `DATA_MODEL.md`, `API_CONTRACT.md`, `IMPLEMENTATION_PLAN.md`.
- Implement pure stdlib domain models (`enums`, `errors`, `network`, `passenger`, `events`, `recovery`, `graph`, `invariants`).
- Add requirements templates, `.env.example` templates, and `.gitignore`.

### Phase 2 — Pure Python Optimization, Recovery & Simulation Engine *(Complete — Pending Review)*
- Implement `wintermesh.optimizer.feasibility` (all 8 hard constraints + exact rejection reason codes).
- Implement `wintermesh.optimizer.mcmf` (exact integer-cost Min-Cost Max-Flow with SSAP, Dijkstra, Johnson potentials, and reverse residual edges).
- Implement `wintermesh.optimizer.engine` (lexicographic objectives A→B→C→D, accessible-capacity protection via split sink edges, unsplittable group regret heuristic, explicit exact vs. heuristic reporting, configurable execution time budget fallback).
- Implement `wintermesh.optimizer.baseline` (FCFS greedy baseline).
- Implement `wintermesh.optimizer.recovery` (single & simultaneous disruptions, unaffected reservation preservation, duplicate/stale filtering, pure planning separated from commit, independent post-plan validation).
- Implement `wintermesh.simulation` (deterministic seeded generator for 30 stops / 50 vehicles / 1000 bookings + JSON/CSV benchmark runner).
- **Exit Criteria:** All unit tests (including brute-force optimality verification and greedy counterexample) pass; real benchmark JSON/CSV generated with zero overbooking and zero accessibility violations.

### Phase 3 — Persistence, API Layer & Operator/Driver Frontend *(Next — Pending Approval)*
- Implement `wintermesh.application` ports & services, `wintermesh.infrastructure` DynamoDB repository (`TransactWriteItems`, conditional checks, idempotency, append-only audit log), and Lambda/FastAPI handlers matching `API_CONTRACT.md`.
- Add integration, concurrency (last-seat race), and failure-injection tests.
- Scaffold React + Vite + TypeScript + Tailwind CSS app inside `frontend/`:
  - Operator Console: transit graph view, disruption trigger panel (`SIMULATED` vs `LIVE_REPORTED`), recovery plan diff viewer (approve/commit/reject), filterable Audit Trail.
  - Driver Offline Sync Client: IndexedDB persistent outbox queue (`PENDING` / `IN_FLIGHT` / `ACKED` / `REJECTED_TERMINAL`), offline toggle, `/v1/driver-sync/batch` sync.
- **Exit Criteria:** Concurrency tests (10-thread last-seat race), failure-injection tests (duplicates, stale sequence, hash mismatch, partial chunk commit), and full end-to-end local demo pass.

### Phase 4 — AWS Infrastructure & Deployment Readiness
- Author `infra/template.yaml` (AWS SAM): DynamoDB single table (PITR, GSIs, TTL), HTTP API Gateway, least-privilege Lambda IAM roles, CloudWatch structured logs, optional SQS + DLQ behind parameter flag.
- Add `amplify.yml` / frontend build config for AWS Amplify Hosting.
- Validate with `sam validate` (when SAM CLI available) and run integration smoke test.
- **Exit Criteria:** Clean repeatable deployment package with zero wildcard IAM policies and zero hardcoded secrets.

### Phase 5 — Stretch Goals (Time Permitting)
- Multi-transfer time-expanded optimizer (`max_transfers=2`).
- Cognito authentication for Operator vs Driver endpoints.
- Chaos demo script injecting dropped requests, duplicate webhooks, and simultaneous operator commits.

---

## Key Risks & Mitigations

| Risk | Mitigation |
| --- | --- |
| DynamoDB `TransactWriteItems` 100-item ceiling hit during large disruption | Enforce chunked commit (`MAX_ALLOCATIONS_PER_TXN = 25`) with dynamic item count assertion and `PARTIALLY_COMMITTED` resume state. |
| Running out of hackathon time building full microservices or heavy ML | Single modular monolith codebase, deterministic stdlib optimizer, rule-based reliability score. |
| Fake/misleading demo data confused with real telemetry | Mandatory `data_origin` enum across domain, DynamoDB, API, audit log, and visible UI badges. |
| Optimizer deadlock or slow Lambda cold starts | Pure Python stdlib in `domain` and `optimizer` (zero `numpy`/`ortools` dependency); bounded iterations on 2-opt. |
