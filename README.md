# WinterMesh X

**Reliability-Aware Autonomous Winter Mobility Orchestration System**  
Team **Forsaken** | AWS Winter Hacks 2026

> **Operational Safety Notice:** WinterMesh X produces **passenger reassignment planning recommendations** requiring operator review and explicit commit approval. It does **not** perform direct autonomous vehicle control, dispatch override, or safety-critical actuation.

> **Data Provenance Notice:** All synthetic networks, schedules, passenger bookings, and benchmark artifacts in this repository are explicitly tagged `data_origin: "SIMULATED"`. Field/driver updates entered through the operational workflow are tagged `data_origin: "LIVE_REPORTED"`.

---

## Live AWS Deployment

| Component | Endpoint / Identifier |
| --- | --- |
| **Web App (AWS Amplify Hosting)** | https://main.d15wg9qn4c3zez.amplifyapp.com |
| **HTTP API (API Gateway v2 + Lambda)** | `https://6x76m9r515.execute-api.us-east-1.amazonaws.com/v1` |
| **Public Health Check** | https://6x76m9r515.execute-api.us-east-1.amazonaws.com/v1/health |
| **Region / Stack** | `us-east-1` / CloudFormation stack `wintermesh-x-dev` (`UPDATE_COMPLETE`) |
| **Auth** | Amazon Cognito User Pool (OAuth2 Authorization Code + PKCE; local dev auth disabled in cloud) |

> **Demo Accounts:** Operators and drivers authenticate via Amazon Cognito Hosted UI. Credentials are never committed to this repository; request test credentials from Team Forsaken if judging live.

---

## Overview

WinterMesh X is an event-driven transport disruption recovery platform built for winter transit operations. When delays, cancellations, capacity reductions, or connectivity outages occur, WinterMesh X:

1. Models transit networks as directed graphs of stops, routes, trips, schedules, vehicle features, and seat/wheelchair capacities.
2. Evaluates hard feasibility constraints and generates deterministic recovery plans (exact min-cost max-flow for unit-seat subproblems + regret-greedy heuristic for unsplittable groups).
3. Enforces zero double bookings and zero negative seat availability via atomic DynamoDB `TransactWriteItems` with optimistic concurrency checks and durable SHA-256 idempotency records.
4. Supports offline-first driver updates via a persistent browser IndexedDB outbox that keeps events `PENDING` until explicit server acknowledgment.
5. Preserves an append-only audit trail of disruptions, plans, rejections, stale updates, and committed reallocations.

---

## Architecture

```mermaid
flowchart LR
    subgraph Client["React + Vite + TypeScript (AWS Amplify Hosting)"]
        UI["Operations / Recovery / Fleet / Audit UI"]
        DC["Driver Console + IndexedDB Outbox"]
        Auth["Cognito OAuth2 PKCE Flow"]
    end

    subgraph AWS["AWS Cloud (us-east-1 · wintermesh-x-dev)"]
        APIGW["API Gateway HTTP API v2\n(JWT Authorizer + CORS)"]
        COG["Amazon Cognito User Pool\n(OPERATORS / DRIVERS Groups)"]
        LMB["AWS Lambda (Python 3.12)\nwintermesh-x-api-dev"]
        DDB["Amazon DynamoDB\n(Single-Table + 2 GSIs + PITR + SSE)"]
        CW["CloudWatch Logs\n(14-day retention)"]
    end

    Auth -->|"PKCE code exchange"| COG
    UI -->|"Bearer JWT"| APIGW
    DC -->|"Batch sync (PENDING until ACK)"| APIGW
    APIGW -->|"Validate JWT"| COG
    APIGW -->|"Invoke"| LMB
    LMB -->|"TransactWriteItems / Query"| DDB
    LMB -->|"Logs"| CW
```

### Disruption-to-Commit Flow

```mermaid
flowchart TD
    E["Disruption / Driver Event\n(CANCELLED, DELAYED, CAPACITY_REDUCED, RESTORED)"] --> IDEM["Idempotency + Per-Producer\nSequence Watermark Check"]
    IDEM -->|"Duplicate"| DUP["DUPLICATE_IGNORED\n(safe dequeue)"]
    IDEM -->|"Stale / Payload Mismatch"| REJ["REJECTED_STALE / 409 Conflict\n(audited)"]
    IDEM -->|"Valid"| APPLY["Atomic Trip Update\n(version++)"]
    APPLY --> PLAN["Pure Recovery Engine\n(Feasibility → Tiered MCMF / Group Heuristic)"]
    PLAN --> REVIEW["Operator Review\n(PROPOSED plan preview)"]
    REVIEW --> COMMIT["Chunked TransactWriteItems Commit\n(aggregated trip deltas + CAS checks)"]
    COMMIT -->|"All chunks succeed"| DONE["COMMITTED"]
    COMMIT -->|"Mid-plan failure"| PART["PARTIALLY_COMMITTED\n(safe resume / replan)"]
```

### Repository Structure

```text
wintermesh-x/
├── docs/
│   ├── ARCHITECTURE.md          # Domain separation, optimizer, invariants & failure modes
│   ├── DATA_MODEL.md            # DynamoDB single-table keys, GSIs, transactions & outbox
│   ├── API_CONTRACT.md          # REST API contract, error envelope & sync protocol
│   ├── IMPLEMENTATION_PLAN.md   # Phased hackathon roadmap
│   └── SUBMISSION.md            # Concise hackathon pitch & 2:50 demo video script
├── backend/
│   ├── pyproject.toml           # Tooling, pytest markers & package metadata
│   ├── requirements.txt         # Full runtime dependencies (local + AWS)
│   ├── requirements-dev.txt     # Testing & static analysis dependencies
│   ├── src/
│   │   ├── requirements.txt     # Minimal Lambda bundle deps (boto3, pydantic, fastapi)
│   │   └── wintermesh/
│   │       ├── domain/          # Pure stdlib models, transit graph, invariants & errors
│   │       ├── optimizer/       # Feasibility, exact MCMF (SSAP), FCFS baseline & recovery
│   │       ├── simulation/      # Deterministic seeded generator & JSON/CSV benchmark runner
│   │       ├── application/     # Use-case services, auth/RBAC & RepositoryPort
│   │       ├── infrastructure/  # InMemoryRepository & single-table DynamoDBRepository
│   │       ├── handlers/        # FastAPI routes, Pydantic schemas & Lambda ASGI adapter
│   │       └── benchmarks_data/ # Measured benchmark JSON packaged into Lambda
│   ├── benchmarks/              # Reproducible benchmark artifacts (JSON & CSV, SIMULATED)
│   └── tests/
│       ├── unit/                # Domain, feasibility, MCMF vs brute force, recovery & sim
│       ├── integration/         # API, persistence, Cloud JWT RBAC & DynamoDB Local tests
│       ├── concurrency/         # 100-vs-40 seat race & concurrent capacity reduction
│       └── failure_injection/   # Partial multi-chunk commit failure & safe resume
├── frontend/
│   ├── src/pages/               # 7 lazy-loaded screens (Ops, Recovery, Fleet, Driver, etc.)
│   ├── src/components/          # Layout, AuthGate, React Flow NetworkGraph, StatusPill
│   └── src/lib/                 # Typed API client, Cognito PKCE & IndexedDB outbox
└── infra/
    ├── template.yaml            # AWS SAM template (DynamoDB, Cognito, HTTP API, Lambda)
    ├── iam-deployment-policy.json
    ├── lambda-execution-policy.json
    ├── lambda-execution-trust-policy.json
    ├── docker-compose.dynamodb-local.yml
    ├── smoke_test_cloud.py
    ├── DEPLOYMENT.md
    ├── PRODUCTION_READINESS.md
    └── CLEANUP_NOTES.md
```

---

## Key Engineering Decisions

### 1. Strict Domain Separation & Zero-SDK Core
`wintermesh.domain`, `wintermesh.optimizer`, `wintermesh.simulation`, and `wintermesh.application` contain **zero `boto3` or AWS SDK imports**. AWS integrations live exclusively in `wintermesh.infrastructure` and `wintermesh.handlers`.

### 2. Lexicographic Recovery Optimization (Honest Scope)
Objectives are applied in strict order:
1. Maximize fulfilled journeys under hard feasibility constraints (stop order, effective departure window, `max_wait_minutes`, operational status, seat/wheelchair capacity, required vehicle features).
2. Respect accessibility requirements (wheelchair-accessible trips protected from unnecessary consumption by unrestricted passengers) and explicit priority tiers (`MEDICAL`, `ACCESSIBLE`, `SENIOR_OR_YOUTH`, `STANDARD`).
3. Minimize total passenger delay (exact integer seconds).
4. Minimize unnecessary reassignments.

**Algorithmic honesty:**
- Exact min-cost max-flow (**Successive Shortest Augmenting Paths** with Dijkstra + Johnson potentials and residual reverse edges) guarantees optimality **within each unit-seat priority-tier subproblem**.
- Unsplittable groups (`party_size > 1`) use a deterministic regret-greedy heuristic (never split).
- Combined multi-tier + group/dual-resource problems are **not** claimed globally optimal.

### 3. Atomic DynamoDB Persistence & Transaction Boundaries
- **Single-table design** (`PK`, `SK`, GSIs `entity-status-index` and `route-origin-index`), on-demand billing, SSE, PITR, and TTL on idempotency records.
- **Aggregated per-trip updates:** Multiple passenger deltas targeting the same `TRIP#{id}` collapse into a single `Update` item per transaction.
- **Durable idempotency (`IDEM#{key}`):** Stores a canonical SHA-256 request payload hash. Replaying an identical request returns the cached result; reusing a key with a different payload returns `409 Conflict`.
- **Multi-chunk commits:** Plans exceeding DynamoDB transaction bounds commit in bounded chunks with `completed_booking_ids` persisted atomically inside each chunk. If chunk `k` fails after chunk `k-1` succeeds, status is explicitly reported as `PARTIALLY_COMMITTED` (never claimed globally atomic) and retrying safely resumes only remaining operations.
- **Least-privilege execution role (no `dynamodb:DeleteItem`):** `wintermesh-x-lambda-execution` intentionally omits `DeleteItem` to guarantee append-only audit preservation.

### 4. Authentication & Role-Based Access Control (RBAC)
Cloud mode **fails closed**: requests without validated API Gateway Cognito JWT claims return `401 Unauthorized` even if spoofed `X-Actor-*` headers are sent. Local header auth requires **both** `WINTERMESH_ENV=local` and `ALLOW_DEV_AUTH=true`.

| Service Operation / Route | `OPERATOR` | `DRIVER` | `ADMIN` |
| --- | :---: | :---: | :---: |
| `GET /v1/health`, `/v1/benchmarks/results` | Public | Public | Public |
| Network / fleet registration (`register_stop/route/vehicle/trip`) | Allowed | `403` | Allowed |
| `POST /v1/network/seed` (`seed_simulated_scenario`) | Allowed | `403` | Allowed |
| `POST /v1/bookings` (`create_booking`) | Allowed | `403` | Allowed |
| Release booking (`release_booking_allocation`) | Allowed | `403` | Allowed |
| `POST /v1/disruptions` (`ingest_disruption`) | Allowed | Allowed | Allowed |
| `POST /v1/trips/{id}/replan` (`generate_plan_from_current_state`) | Allowed | Allowed | Allowed |
| `POST /v1/plans/{id}/commit` & `/reject` | Allowed | `403` | Allowed |
| `POST /v1/driver-sync/batch` (`process_driver_sync_batch`) | Allowed | Allowed | Allowed |

*(Source: `require_role()` calls in `backend/src/wintermesh/application/services.py` and JWT claim resolution in `backend/src/wintermesh/application/auth.py`.)*

### 5. Offline Driver Synchronization
The Driver Console persists unsent events in **IndexedDB** with unique event IDs and monotonic per-producer sequence numbers (`source_sequence`). Sequence numbers are scoped per `producer_id` — never compared globally across devices. Events remain `PENDING` across reloads until explicitly acknowledged by `/v1/driver-sync/batch`.

### 6. Clock-Anchored Seeding & Historical Wave Preservation
To keep live simulated demos feasible without weakening departure-window checks:
- Offline benchmarks calling `generate_simulation_scenario()` retain `DEFAULT_BASE_TIME = 2026-12-19T08:00:00Z` for deterministic reproducibility.
- `seed_simulated_scenario()` anchors default simulated schedules to live UTC (`now.replace(second=0, microsecond=0)`).
- Re-seeding while an active future-dated wave exists is a no-op (`already_seeded: true`) so `reserved_seats` are never zeroed out (`INV-09`).
- Re-seeding after a wave expires (or with `force_refresh: true` / different preset size) creates a fresh wave with prefix `SIM-W{timestamp}-...` without deleting historical rows.

**Historical Simulation Wave Metrics Note:**  
Because `wintermesh-x-lambda-execution` has no `dynamodb:DeleteItem` permission, earlier expired waves (including the initial `2026-12-19` test wave in `wintermesh-x-dev` and its 11 bookings from previously cancelled `SIM-TRIP-021` / `SIM-TRIP-000`) remain in Amazon DynamoDB for auditability. Aggregate dashboard KPIs therefore sum **all stored items across historical and active waves**, and a global replan truthfully reports older stranded `2026-12-19` bookings as `EXPIRED_DEPARTURE_WINDOW` alongside newly recovered active-wave bookings.

---

## Current CORS Configuration (Live API Gateway `6x76m9r515`)

Verified directly via `aws apigatewayv2 get-api`:

```json
{
  "AllowOrigins": ["https://main.d15wg9qn4c3zez.amplifyapp.com"],
  "AllowMethods": ["GET", "POST", "OPTIONS"],
  "AllowHeaders": [
    "authorization",
    "content-type",
    "idempotency-key",
    "x-correlation-id",
    "x-data-origin"
  ],
  "MaxAge": 300
}
```

- Verified `OPTIONS /v1/disruptions` from `https://main.d15wg9qn4c3zez.amplifyapp.com` returns `204` with exact `Access-Control-Allow-Origin`.
- Verified `OPTIONS /v1/disruptions` from `https://evil.example.com` returns `204` with **no** `Access-Control-Allow-Origin` header.
- **Note on SAM `!Split` behavior:** AWS SAM `Serverless-2016-10-31` dropped `CorsConfiguration` during initial `HttpApi` creation when `AllowOrigins` used `!Split`; it was applied via `aws apigatewayv2 update-api` and verified intact after subsequent deploys (documented in [`infra/CLEANUP_NOTES.md`](infra/CLEANUP_NOTES.md)).

---

## Local Installation & Running Instructions

### Prerequisites
- Python **3.11+** (tested on **3.12.10**)
- Node.js **18+** & npm
- Optional: Docker Desktop (for `DynamoDB Local` integration tests)

### 1. Backend Setup & Tests

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt

# Run all non-Docker tests (36 tests: unit, API, RBAC, concurrency, failure injection)
$env:PYTHONPATH="src"
.\.venv\Scripts\python.exe -m pytest -m "not dynamodb_local" -v

# Optional: Run DynamoDB Local integration tests (requires Docker running)
docker compose -f ..\infra\docker-compose.dynamodb-local.yml up -d
.\.venv\Scripts\python.exe -m pytest -m dynamodb_local -v
```

### 2. Local API Server (Isolated Dev Auth)

```powershell
cd backend
$env:PYTHONPATH="src"
$env:WINTERMESH_ENV="local"
$env:ALLOW_DEV_AUTH="true"
$env:USE_IN_MEMORY_REPO="true"
.\.venv\Scripts\python.exe -m uvicorn "wintermesh.handlers.api:create_app" --factory --reload --port 8080
```

### 3. Reproducible Synthetic Benchmarks (`SIMULATED`)

```powershell
cd backend
$env:PYTHONPATH="src"
.\.venv\Scripts\python.exe -m wintermesh.simulation.benchmark --seed 2026 --output-dir benchmarks
.\.venv\Scripts\python.exe -m wintermesh.simulation.benchmark --multiseed --output-dir benchmarks
```

### 4. Frontend Setup & Production Build

```powershell
cd frontend
npm install
npm run typecheck
npm run build
npm run dev   # http://localhost:5173 (connects to VITE_API_BASE_URL or localhost:8080/v1)
```

---

## Test & Benchmark Results

All numbers below are actual measured outputs — never fabricated or cherry-picked.

### A. Automated Local Test Suite (Verified 2026-12-20)

| Suite | Command / Marker | Result |
| --- | --- | --- |
| Unit, API, Cloud JWT RBAC, In-Memory Concurrency & Failure Injection | `pytest backend/tests -m "not dynamodb_local"` | **36 passed, 5 deselected, 1 Starlette deprecation warning (20.35s)** |
| Cognito JWT Driver / Operator / Admin RBAC subset | `pytest backend/tests/integration/test_cloud_jwt_auth.py -v` | **3 passed (0.37s)** |
| Regression: live-UTC seeding & `SIM-TRIP-021`/`000` recovery | `test_seeded_scenario_anchors_to_live_utc_and_recovers_cancelled_trips` | **PASSED** (`6/6` then `11/11` recovered, `0` invariant violations, past trips still reject with `EXPIRED_DEPARTURE_WINDOW`) |
| Regression: repeat-seed `INV-09` safety & expired-wave refresh | `test_repeated_seeding_preserves_inv09_and_refreshes_expired_waves` | **PASSED** |
| Frontend TypeScript & Vite production build | `npm run typecheck && npm run build` | **PASSED (0 errors)** |
| Live DynamoDB Local container tests (`5` tests) | `pytest -m dynamodb_local` | **Not rerun in final freeze turn** (Docker Desktop was stopped; previously passed `5/5` in Phase 3 verification) |

### B. Local Synthetic Benchmarks (`SIMULATED`, 30 stops / 50 vehicles / 1,000 bookings)

Source: [`backend/benchmarks/benchmark_multiseed.json`](backend/benchmarks/benchmark_multiseed.json) (generated `2026-12-19T01:26:57Z`, single-threaded pure Python, 19 injected disruptions per seed).  
**All 5 seeds are shown unmodified, including seeds where accessible-capacity protection increases unrestricted wait time relative to FCFS.**

| Seed | Algorithm | Fulfilled Bk / Aff | Fulfilled Pax | WC Fulfilled | Acc. Bays Rem. | Bk-Wtd Wait (m) | Pax-Wtd Wait (m) | Lost Pax-Min | Overbook / WC Viol. | Time (ms) |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 2026 | `wintermesh_optimizer` | 81 / 87 | 97 | 4/4 | 86 | 7.200 | 7.147 | 693.22 | 0 / 0 | 31.0 |
| 2026 | `fcfs_greedy_baseline` | 83 / 87 | 97 | 4/4 | 86 | 7.802 | 7.067 | 685.50 | 0 / 0 | 31.0 |
| 7 | `wintermesh_optimizer` | 121 / 121 | 135 | 4/4 | 100 | 8.067 | 8.464 | 1142.63 | 0 / 0 | 78.0 |
| 7 | `fcfs_greedy_baseline` | 121 / 121 | 135 | 4/4 | 100 | 7.724 | 7.471 | 1008.60 | 0 / 0 | 31.0 |
| 42 | `wintermesh_optimizer` | 95 / 107 | 113 | 3/4 | 87 | 5.786 | 6.371 | 719.87 | 0 / 0 | 62.0 |
| 42 | `fcfs_greedy_baseline` | 95 / 107 | 113 | 3/4 | 87 | 5.300 | 5.599 | 632.73 | 0 / 0 | 32.0 |
| 99 | `wintermesh_optimizer` | 92 / 92 | 105 | 2/2 | 113 | 12.259 | 13.172 | 1383.05 | 0 / 0 | 32.0 |
| 99 | `fcfs_greedy_baseline` | 91 / 92 | 104 | 2/2 | 113 | 11.548 | 11.846 | 1232.03 | 0 / 0 | 16.0 |
| 101 | `wintermesh_optimizer` | 93 / 93 | 108 | 2/2 | 107 | 7.955 | 8.283 | 894.60 | 0 / 0 | 47.0 |
| 101 | `fcfs_greedy_baseline` | 93 / 93 | 108 | 2/2 | 107 | 6.790 | 7.097 | 766.43 | 0 / 0 | 31.0 |

*Takeaway:* Across 5 seeds, both algorithms record **0 overbooking and 0 accessibility violations**. On seed `99`, WinterMesh X fulfills **+1 additional booking / passenger** (`92/92` vs `91/92`). On seeds `7`, `42`, `99`, and `101`, protecting wheelchair-capable trips and prioritizing tiers trades ~0.5–1.3 min higher average wait time compared with flat FCFS greedy (and seed `2026` trades 2 fewer bookings for equal passenger count `97` and lower booking-weighted wait `7.200` vs `7.802` min).

### C. Live AWS Cloud Verification (`wintermesh-x-dev`, 2026-12-20)

| Check | Observed Live Result |
| --- | --- |
| Public health `GET /v1/health` | `200 OK` (`require_operator_approval: true`, `allow_simulated_data: true`) |
| Amplify SPA `GET /` (Job `#2`) | `200 OK` (`SUCCEED`) |
| CORS preflight (allowed Amplify origin) | `204` with `Access-Control-Allow-Origin: https://main.d15wg9qn4c3zez.amplifyapp.com` |
| CORS preflight (`https://evil.example.com`) | `204` with no `Access-Control-Allow-Origin` header |
| Unauthenticated `POST /v1/network/seed` (spoofed `X-Actor-*`) | `401 Unauthorized` (fail-closed verified) |
| Authenticated live recovery workflow | **6 bookings / 10 simulated passengers recovered** |
| Live recovery planning runtime | **39.2 ms** |
| Plan commit through AWS Lambda + DynamoDB | **Committed successfully (`COMMITTED`)** |
| Offline Driver Console update across page reload | **Persisted in IndexedDB, synced with server status `APPLIED`** |
| Separate live Cognito `DRIVERS` user inspection | Automated JWT RBAC tests pass (`DRIVER` gets `403` on stops/seed/commit, allowed on disruption/sync). Direct CLI `cognito-idp:ListUsers` / `ListUsersInGroup` check is denied by design on least-privilege `wintermesh-deploy` IAM policy (`AccessDeniedException`), so confirm interactive driver login directly via Cognito Hosted UI or AWS Console. |

---

## Known Limitations

- **Direct alternative trips only:** Multi-transfer itinerary routing is scoped as a future stretch goal.
- **Heuristic group & multi-tier scope:** Exact MCMF optimality applies per unit-seat priority subproblem, not globally across combined priority tiers and unsplittable groups.
- **Multi-chunk commit atomicity:** Plans exceeding a single DynamoDB transaction chunk commit sequentially and report `PARTIALLY_COMMITTED` on mid-plan failures rather than claiming global atomicity.
- **Historical simulated waves retained:** Because Lambda intentionally lacks `dynamodb:DeleteItem`, expired demo waves remain in DynamoDB and appear in global KPI totals and audit logs.
- **Synthetic passenger portal:** Demo passenger lookups show explicitly labeled `SIMULATED` identities only; public passenger authentication is not yet enabled.
- **Synchronous planning:** SQS/DLQ asynchronous replanning is intentionally deferred until post-hackathon scale testing.

---

## AI Coding Tools Disclosure

In accordance with hackathon transparency guidelines, **AI coding assistance** (Google Antigravity / Gemini agentic coding environment) was used to assist with architecture documentation drafting, boilerplate generation, debugging, test authoring, AWS deployment preparation, and README/submission documentation review. All architecture decisions, safety constraints, deployment approvals, IAM policy creation, and live cloud verification workflows were reviewed and executed under Team Forsaken's direction.

---

## Third-Party Libraries & Licenses

Exact versions and SPDX licenses captured from the installed project environments (`backend/.venv` and `frontend/node_modules`):

### Backend (Python)
| Package | Version | License |
| --- | --- | --- |
| `boto3` | 1.45.5 | Apache-2.0 |
| `botocore` | 1.45.5 | Apache-2.0 |
| `pydantic` | 2.14.4 | MIT |
| `fastapi` | 0.168.3 | MIT |
| `uvicorn` | 0.58.0 | BSD-3-Clause |
| `python-dotenv` | 1.2.4 | BSD-3-Clause |
| `pytest` (dev) | 9.2.0 | MIT |
| `httpx` (dev) | 0.29.0 | BSD-3-Clause |
| `moto` (dev) | 5.2.7 | Apache-2.0 |
| `ruff` (dev) | 0.17.8 | MIT |
| `mypy` (dev) | 1.20.2 | MIT |

### Frontend (TypeScript / React)
| Package | Version | License |
| --- | --- | --- |
| `react` | 18.3.1 | MIT |
| `react-dom` | 18.3.1 | MIT |
| `react-router-dom` | 6.30.6 | MIT |
| `@tanstack/react-query` | 5.108.9 | MIT |
| `@xyflow/react` | 12.12.1 | MIT |
| `recharts` | 2.15.4 | MIT |
| `lucide-react` | 0.475.0 | ISC |
| `tailwindcss` | 3.4.19 | MIT |
| `typescript` | 5.9.3 | Apache-2.0 |
| `vite` | 6.4.6 | MIT |
| `@vitejs/plugin-react` | 4.7.0 | MIT |
| `postcss` | 8.5.35 | MIT |
| `autoprefixer` | 10.7.1 | MIT |

---

## Documentation Index

- [Architecture & Optimization Model](docs/ARCHITECTURE.md)
- [DynamoDB Single-Table Data Model](docs/DATA_MODEL.md)
- [REST API Contract](docs/API_CONTRACT.md)
- [Implementation Plan](docs/IMPLEMENTATION_PLAN.md)
- [Hackathon Pitch & 2:50 Demo Script](docs/SUBMISSION.md)
- [Infrastructure Deployment & Cleanup](infra/CLEANUP_NOTES.md)
