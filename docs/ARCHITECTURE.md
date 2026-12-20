# WinterMesh X — System Architecture

**Project:** Reliability-Aware Autonomous Winter Mobility Orchestration System  
**Team:** Forsaken  
**Hackathon:** AWS Winter Hacks 2026  
**Document Status:** Phase 1 Baseline (MVP Design)

> **Operational Safety Boundary:** WinterMesh X produces **passenger reassignment planning recommendations** requiring operator oversight (human-in-the-loop approval by default). It does **not** issue direct vehicle control commands, override drivers, or act as a safety-critical control system.

---

## 1. Architectural Principles

1. **Domain Purity:** `backend/src/wintermesh/domain/` and `backend/src/wintermesh/optimizer/` depend strictly on the Python standard library. No `boto3`, HTTP, or AWS Lambda imports are allowed inside domain or optimization code.
2. **Modular Monolith over Microservices:** A single Python codebase packaged as a small set of cohesive AWS Lambda functions (API handler + optional async replan worker) minimizes deployment complexity, latency, and cross-service failure modes for a hackathon MVP.
3. **Strong Consistency Where Money/Seats Live:** Seat allocation, trip capacity updates, idempotency recording, and audit log writes use atomic DynamoDB `TransactWriteItems` with conditional expressions.
4. **Deterministic, Auditable Replanning:** Identical network snapshots and disruption inputs must produce identical recovery plans using deterministic tie-breaking.
5. **Origin Transparency:** Every state-changing entity and event carries a mandatory `data_origin` (`SIMULATED` vs `LIVE_REPORTED`) so demo simulations can never masquerade as live field telemetry.
6. **Least Privilege & Zero Secrets:** Lambda execution roles are scoped to exact DynamoDB table/index ARNs and SQS queue ARNs. No credentials are committed anywhere.

---

## 2. High-Level AWS Architecture

```mermaid
flowchart LR
    subgraph Clients["Client Layer"]
        OP["Operator Console\n(React + Vite + TS)"]
        DRV["Driver Web Client\n(PWA + IndexedDB Offline Queue)"]
        SIM["Winter Disruption Simulator\n(data_origin = SIMULATED)"]
    end

    subgraph Hosting["AWS Amplify Hosting"]
        AMP["Static SPA Hosting\n(HTTPS + Env Config)"]
    end

    subgraph API["Amazon API Gateway (HTTP API)"]
        GW["REST Routes /v1/*\nCORS + Throttling + Request Validation"]
    end

    subgraph Compute["AWS Lambda (Python 3.12)"]
        API_FN["wintermesh-api\n(FastAPI/Handler Adapter\n+ Domain + Optimizer)"]
        REPLAN_FN["wintermesh-replan-worker\n(Optional Async Worker)"]
    end

    subgraph Async["Optional Amazon SQS"]
        Q["Replan Queue\n(Standard / FIFO)"]
        DLQ["Dead-Letter Queue\n(DLQ + Alarm)"]
    end

    subgraph Storage["Amazon DynamoDB (On-Demand)"]
        DDB[("Single Table: wintermesh-x\nPK / SK + GSI1 + GSI2\nPITR Enabled")]
    end

    subgraph Obs["Observability"]
        CW["CloudWatch Logs\nStructured JSON + Correlation IDs"]
    end

    AMP -. serves .-> OP
    AMP -. serves .-> DRV
    OP --> GW
    DRV --> GW
    SIM --> GW
    GW --> API_FN
    API_FN --> DDB
    API_FN -. optional enqueue .-> Q
    Q --> REPLAN_FN
    Q -. maxReceiveCount=3 .-> DLQ
    REPLAN_FN --> DDB
    API_FN --> CW
    REPLAN_FN --> CW
```

### Layer Responsibilities (`backend/src/wintermesh/`)

| Layer | Path | Allowed Imports | Responsibility |
| --- | --- | --- | --- |
| **Domain** | `wintermesh/domain/` | Python stdlib only | Entities, value objects, enums, graph lookup, invariants, typed errors |
| **Optimizer** | `wintermesh/optimizer/` | `domain` + stdlib | Pure capacity-constrained reassignment algorithm (no I/O) |
| **Application** | `wintermesh/application/` | `domain`, `optimizer`, `Protocol` ports | Use cases: ingest disruption, generate plan, commit plan, process offline sync batch |
| **Infrastructure** | `wintermesh/infrastructure/` | `application`, `domain`, `boto3` | DynamoDB repository, SQS publisher, clock/ID providers |
| **Handlers** | `wintermesh/handlers/` | `application`, `infrastructure`, `pydantic` | API Gateway Lambda handler, SQS worker handler, local FastAPI adapter |

---

## 3. Transportation Graph Model

WinterMesh X models winter transit as a **directed, schedule-annotated multigraph** $G = (V, E, T)$:

- **Vertices ($V$):** `Stop` records (e.g., stations, hospital hubs, campus shelters) with coordinates, `is_heated_shelter`, and `is_wheelchair_accessible` flags.
- **Routes ($R$):** Ordered lists of `RouteStop` entries defining valid stop sequences (`sequence >= 0`) and nominal cumulative travel time.
- **Trips ($T$):** Concrete scheduled runs of a `Route` assigned to a `Vehicle`, containing per-stop `TripStop` schedules (`scheduled_departure`, `scheduled_arrival`, `delay_seconds`).
- **Vehicles ($M$):** Fleet assets carrying `seat_capacity`, `wheelchair_capacity`, and supported `AccessibilityFeature` capabilities (`WHEELCHAIR`, `HEATED_CABIN`, `PRIORITY_BOARDING`, `MEDICAL_SUPPORT`).
- **Bookings & Allocations:** `PassengerBooking` expresses origin stop, destination stop, `party_size`, `earliest_departure`, `max_wait_minutes`, `priority_tier`, and `required_features`. An `Allocation` binds a booking to a specific `trip_id` and stop-span `(origin_seq, dest_seq)`.

For the **MVP**, the graph supports **direct trip feasibility** (`o` appears strictly before `d` on trip `t`). Multi-transfer paths across `Stop` transfer edges are deferred as a stretch feature (see Section 5.4).

---

## 4. Disruption Event Model & Idempotency

### Supported Disruption Types

| Event Type | Effect on Trip / Vehicle | Triggers Replanning? |
| --- | --- | --- |
| `VEHICLE_CANCELLED` | Sets trip `status = CANCELLED`, effective seats = 0; marks active allocations `NEEDS_REASSIGNMENT`. | Yes (all active passengers on trip) |
| `VEHICLE_DELAYED` | Applies `delay_seconds` to remaining stops; recomputes effective departures and reliability score. | Yes (if delay breaches any passenger's `max_wait_minutes` or operator threshold) |
| `CAPACITY_REDUCED` | Lowers `effective_seat_capacity` and/or `effective_wheelchair_capacity` (e.g., broken heater zone, snow blockage). | Yes (if current load > new capacity, overflowing lowest-priority-penalty passengers first) |
| `VEHICLE_RESTORED` | Restores cancelled/reduced trip to `RESTORED` with updated capacity & schedule. | Yes (optional: allows pending `UNASSIGNED` passengers to be re-offered seats) |

### Idempotency & Stale Update Rejection

Every mutating event carries:
- `event_id` (UUID/ULID generated by producer)
- `idempotency_key` (required HTTP header / envelope field, unique per logical mutation)
- `vehicle_id` / `trip_id`
- `source_sequence` (monotonically increasing integer per producer stream)
- `occurred_at` (ISO-8601 UTC timestamp on producer clock)
- `data_origin` (`SIMULATED` or `LIVE_REPORTED`)

**Server Acceptance Rules (evaluated atomically inside DynamoDB condition checks):**

1. **Duplicate detection:** Check `IDEM#{idempotency_key}`. If it already exists:
   - Same request payload hash (`sha256`) → return stored original response with `processing_status = DUPLICATE_IGNORED` (`200 OK` / idempotent replay).
   - Different payload hash → reject with `409 Conflict` (`IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_PAYLOAD`).
2. **Per-producer stale sequence rejection (NOT globally comparable across devices):**
   - Each trip stores `producer_sequences: dict[str, int]` (e.g., `{"driver-tab-A": 10, "driver-tab-B": 2}`).
   - Sequence `s` from `producer_id = P` is rejected as `REJECTED_STALE` **only** when `s <= producer_sequences.get(P, 0)`. Sequence numbers from different offline devices are **never** compared directly.
   - **Authoritative server-side total order:** `trip.version` (monotonic integer incremented atomically by the server on every committed write). Concurrent updates from different producers are serialized by optimistic locking; multi-device overlaps are flagged with `conflict_detected = true` in the response and recorded in the append-only audit log for operator visibility.
3. **Stale timestamp guard:** If `occurred_at` is older than `now - TELEMETRY_MAX_STALE_SECONDS` (default 15 minutes) for `LIVE_REPORTED` telemetry (excluding explicitly marked historical offline sync events within the offline replay window), flag and reject as `REJECTED_STALE_TIMESTAMP`.
4. **Terminal state guard:** `DELAYED` or `CAPACITY_REDUCED` updates arriving for a `COMPLETED` or `CANCELLED` trip are rejected as `REJECTED_INVALID_TRANSITION` (only `VEHICLE_RESTORED` can transition `CANCELLED -> RESTORED`).

---

## 5. Optimization Algorithm (MVP: Direct Alternative Trips)

### 5.1 Problem Formulation (Lexicographic Objectives)

Given:
- Set of affected passenger bookings $P$ requiring allocation or reassignment (unaffected reservations are **preserved untouched** and deducted from available trip capacity before planning).
- Set of bookable candidate direct trips $T$ (`SCHEDULED`, `DELAYED`, `RESTORED` — **cancelled, out-of-service, and completed trips are strictly excluded**).

#### Hard Feasibility Constraints

A pair $(p, t)$ is eligible **iff** all 8 constraints hold (evaluated by [`feasibility.py`](../backend/src/wintermesh/optimizer/feasibility.py)):

1. **Operational Status:** $t.\text{status} \in \{\text{SCHEDULED}, \text{DELAYED}, \text{RESTORED}\}$.
2. **Stop / OD Compatibility:** Trip $t$ visits $o_p$ at sequence $i$ and $d_p$ at sequence $j$ with $i < j$.
3. **Departure Window (Not Expired):** $t.\text{eff\_dep}(o_p) \ge \max(t_{\text{now}}, p.\text{earliest\_dep})$.
4. **Maximum Waiting Time:** $t.\text{eff\_dep}(o_p) - p.\text{earliest\_dep} \le p.\text{max\_wait\_minutes}$.
5. **Required Vehicle Features:** $p.\text{required\_features} \subseteq t.\text{vehicle\_features}$.
6. **Group Size / Seat Capacity (Unsplittable):** `available_seats(t) >= p.party_size`. Groups are **never split**.
7. **Wheelchair Bay Capacity:** `available_wheelchair(t) >= p.wheelchair_count`.
8. **Accessible-Capacity Protection Tag:** Unrestricted bookings are flagged when targeting a trip whose remaining seats would touch `min(available_seats, available_wheelchair)` of a wheelchair-accessible vehicle.

#### Lexicographic Objective Order

WinterMesh X enforces objectives **lexicographically** (and intentionally does **not** claim that a naive penalty larger than the maximum single-journey cost guarantees global fulfillment optimality — it does not!):

- **Tier A — Maximize fulfilled passengers under constraints:** Enforced **structurally** by max-flow in MCMF (every augmenting path increases flow regardless of edge cost magnitude), not via a fragile big-M hack.
- **Tier B — Respect accessibility requirements and explicit priority policies:**
  - Wheelchair-requiring demand (`wheelchair_count > 0` or `WHEELCHAIR` required) executes **first**, ensuring unrestricted passengers never starve wheelchair users out of the only accessible capacity.
  - Within each unrestricted unit-seat MCMF pass, wheelchair-accessible trips expose **two parallel sink edges**:
    1. *Surplus non-protected seats*: `max(0, rem_seats - rem_wc)` at cost `0`.
    2. *Protected accessible seats*: `min(rem_seats, rem_wc)` at exact integer penalty `ACCESS_SCALE` strictly above the sum of all possible Tier C + Tier D costs (so unrestricted passengers only consume protected accessible seats when strictly required to maximize fulfillment).
  - Explicit priority policy executes sequentially: `MEDICAL -> ACCESSIBLE -> SENIOR_OR_YOUTH -> STANDARD`.
- **Tier C — Minimize total passenger delay (exact integer seconds):** Minimized via `delay_seconds * DELAY_SCALE`, where `DELAY_SCALE = |tier| + 1`.
- **Tier D — Minimize unnecessary reassignment:** Strictly subordinate exact integer flag `reassign_bit ∈ {0, 1}` (`0` if kept on `current_trip_id`, `1` if moved), so moving all passengers in a tier costs at most `|tier| < DELAY_SCALE` (never overrides 1 second of delay).

### 5.2 Solver Strategy & Exact vs. Heuristic Classification

1. **Exact Integer-Cost Min-Cost Max-Flow (`wintermesh.optimizer.mcmf`):**
   - Uses **Successive Shortest Augmenting Paths (SSAP)** with Dijkstra and **Johnson node potentials**, properly maintaining forward and reverse residual edges.
   - Arbitrary-precision Python `int` costs eliminate floating-point drift in reduced costs.
   - Supports an optional monotonic execution `time_budget_ms` deadline, halting cleanly and leaving a valid feasible residual assignment when exhausted.
2. **Group & Dual-Resource Heuristic (`wintermesh.optimizer.engine`):**
   - Unsplittable groups (`party_size > 1`) use deterministic **regret greedy** (fewest feasible trips → highest second-best regret → largest party size → `booking_id` tie-break).
   - Wheelchair groups are still allocated prior to unrestricted tiers.
3. **Explicit Reporting of Optimality Class (`OptimizationMethod`):**
   - `EXACT_MCMF_UNIT_SEAT` (`is_globally_optimal = True`): **only** when a single homogeneous unrestricted unit-seat tier solves to completion without heuristic steps or timeout.
   - `EXACT_MCMF_LEXICOGRAPHIC_TIERS` (`is_globally_optimal = False`): exact within each sequential priority/accessibility pass, not claimed as a single flat unconstrained global optimum.
   - `HYBRID_EXACT_UNIT_AND_HEURISTIC_GROUP` / `HEURISTIC_GROUP_DUAL_RESOURCE` (`is_globally_optimal = False`): involves unsplittable groups or dual-resource packing.
   - `TIME_BUDGET_FALLBACK` (`is_globally_optimal = False`): execution time budget expired; already-placed assignments are guaranteed feasible and remaining passengers receive `TIME_BUDGET_EXHAUSTED`.
   - `BASELINE_FCFS_GREEDY` (`is_globally_optimal = False`): naive first-come-first-served benchmark baseline.
4. **Deterministic Tie-Breaking:** All bookings, trips, graph edges, and heap entries break ties deterministically on IDs so identical inputs produce reproducible outputs.
5. **Strict Planning vs. Commit Separation:** `optimize_assignments` and `generate_recovery_plan` are pure functions that never mutate input state or commit database transactions.

### 5.3 Known Algorithm Limitations

1. **No Multi-Transfer Journeys in MVP:** Passengers needing Trip A → Stop X → Trip B remain `UNASSIGNED` (`NO_FEASIBLE_DIRECT_TRIP`).
2. **Sequential Tier Trade-Off:** Allocating priority/wheelchair tiers sequentially protects vulnerable passengers deterministically, but can occasionally yield lower *flat* global flow or slightly higher average wait time for unrestricted passengers than an unprioritized joint flow.
3. **Accessible-Seat Protection Wait-Time Trade-Off:** Routing unrestricted passengers away from the final `min(seats, wc)` bays of earlier accessible buses preserves wheelchair slack for late/unplanned arrivals, which can modestly increase wait time for unrestricted passengers on workloads where accessible buses depart earlier.
4. **Heuristic Optimality Gap for Groups & Dual Resources:** Unsplittable `party_size > 1` bookings with simultaneous seat + wheelchair constraints are NP-hard; regret greedy does not guarantee a global optimum (and prioritizes larger groups before smaller ones inside a tier, which can maximize passenger count while occasionally lowering booking count on tight bins).
5. **Trip-Level Capacity in MVP:** Segment-level seat reuse (`origin_seq..dest_seq`) is deferred to keep DynamoDB `TransactWriteItems` compact and predictable.
6. **Human Oversight Required:** Output is a planning recommendation (`PROPOSED` `RecoveryPlan`), never autonomous vehicle control.

### 5.4 Stretch Feature: Multi-Transfer Journeys

Post-MVP, `wintermesh.optimizer.transfer` can extend the solver with a **time-expanded DAG** supporting up to 2 transfers (`MAX_TRANSFERS = 1..2`), enforcing minimum safe winter transfer buffer (`min_transfer_minutes >= 8`), heated-shelter preference, and `transfer_penalty` in $c(p, t_1, t_2)$.

---

## 6. Transaction Boundaries & Concurrency Control

All seat mutations happen exclusively through DynamoDB `TransactWriteItems` (hard AWS limits: **max 100 items** and **4 MB** per transaction).

### Boundary 1: Disruption Ingestion
Single `TransactWriteItems` (3–4 items):
1. `Put` `IDEM#{idempotency_key}` with `ConditionExpression: attribute_not_exists(PK)`
2. `Update` `TRIP#{trip_id}` setting new status/delay/capacity + incrementing `version` and `last_event_sequence`, with `ConditionExpression: version = :expected AND last_event_sequence < :incoming_seq AND #status <> :completed`
3. `Put` `DISRUPTION#{disruption_id}`
4. `Put` `AUDIT#{date}#{ts}#{audit_id}`

### Boundary 2: Recovery Plan Generation (Read-Only Compute)
1. Strongly consistent reads of affected bookings and candidate trips (`ConsistentRead=True`), capturing each trip's `version`.
2. Pure in-memory optimization (`wintermesh.optimizer`).
3. Write `PLAN#{plan_id}` with `status = PROPOSED` and snapshot `trip_versions`. **No seats are reserved yet** while awaiting operator approval (prevents holding ghost seats indefinitely).

### Boundary 3: Recovery Plan Commit (Chunked Atomic Batches)
- Default `MAX_ALLOCATIONS_PER_TXN = 40` (each allocation writes 1 booking + 1 allocation record = 2 items, plus shared trip counter updates and 1 audit record, staying safely well below DynamoDB's 100-item limit).
- For each trip receiving $k$ seats (and $w$ wheelchair bays) in the batch:
  ```
  ConditionExpression:
    version = :snapshot_version
    AND #status IN (:scheduled, :delayed, :restored)
    AND (reserved_seats + :k <= effective_seat_capacity)
    AND (reserved_wheelchair + :w <= effective_wheelchair_capacity)
  UpdateExpression:
    ADD reserved_seats :k, reserved_wheelchair :w, version :one
  ```
- For each reassigned booking:
  - `ConditionExpression: version = :expected_booking_version AND allocation_status IN (:needs_reassignment, :unassigned)`
  - Marks previous allocation `SUPERSEDED` (if any), inserts new `Allocation` with `CONFIRMED`.
- On `TransactionCanceledException`:
  - Inspect `CancellationReasons` (`ConditionalCheckFailed` vs throttling).
  - If capacity/version conflict → re-read snapshot, re-run optimizer automatically up to `MAX_REPLAN_RETRIES = 3`, record `PLAN_CONFLICT_REPLANNED` audit entry.
  - If retries exhausted → mark plan `CONFLICT_REQUIRES_OPERATOR` and return `409 Conflict`.
- For plans with $> 40$ allocations: commit in ordered deterministic chunks; track `PARTIALLY_COMMITTED` state with exact committed allocation IDs so retries never double-book already-committed passengers (and every chunk uses deterministic `idempotency_key = f"{plan_id}:chunk:{idx}"`).

---

## 7. Offline Driver Synchronization Protocol

Winter corridors lose cellular connectivity frequently. The driver client persists updates locally in **IndexedDB** before attempting network transmission.

### Local Outbox State Machine

```mermaid
stateDiagram-v2
    [*] --> PENDING: Driver records delay / capacity / status
    PENDING --> IN_FLIGHT: Online sync loop picks batch
    IN_FLIGHT --> ACKED: Server returns APPLIED or DUPLICATE_IGNORED
    IN_FLIGHT --> REJECTED_TERMINAL: Server returns REJECTED_STALE / INVALID_TRANSITION
    IN_FLIGHT --> PENDING: Network timeout / HTTP 5xx / 429 (exponential backoff + jitter)
```

### Key Guarantees

1. **No Optimistic Deletion:** An item stays `PENDING` (or `IN_FLIGHT` with lease timestamp) in IndexedDB until the server returns an explicit per-event acknowledgment inside `results[]`.
2. **Crash Recovery:** On page reload, any item left `IN_FLIGHT` longer than the client lease (30s) reverts to `PENDING` and is retried using the **same `idempotency_key`** and **`source_sequence`**.
3. **Partial Batch Success:** `POST /v1/driver-sync/batch` processes events independently in ascending `source_sequence` order per `vehicle_id`. One stale/invalid event never rolls back valid later events.
4. **Conflict Visibility:** `REJECTED_TERMINAL` items are moved to a visible "Needs Review" tray on the driver UI (never silently dropped) showing the server reason code.

---

## 8. Recovery Model

| Failure Mode | System Behavior | Recovery Mechanism |
| --- | --- | --- |
| Lambda crash mid-disruption | `TransactWriteItems` either fully committed or fully rolled back | Client retries with same `idempotency_key` |
| Two operators commit competing plans | One wins DynamoDB `version` check; the other hits `ConditionalCheckFailed` | Loser auto-replans from fresh snapshot (up to 3 retries) or alerts operator |
| Plan chunk 2 fails after chunk 1 succeeded | Chunk 1 passengers remain safely confirmed; plan enters `PARTIALLY_COMMITTED` | Retry resumes from remaining un-committed allocations; chunk 1 is idempotently skipped |
| Driver sends update offline, then reconnects 10 min later | Same `idempotency_key` + `source_sequence` delivered in batch | Server checks sequence order, applies non-stale updates, returns per-item ack |
| SQS worker fails permanently (poison message) | Retries 3 times with visibility timeout backoff | Routed to DLQ + CloudWatch alarm; operator replays after root cause fix |
| DynamoDB throttling (`ProvisionedThroughputExceeded`) | Transient `503`/`429` | Exponential backoff with full jitter; idempotent retry safe |

---

## 9. System Invariants

All critical invariants are formalized here **and** verified by executable validators in [`backend/src/wintermesh/domain/invariants.py`](../backend/src/wintermesh/domain/invariants.py):

- **INV-01 (No Negative Capacity):** For every trip $t$, `0 <= effective_seat_capacity <= vehicle.seat_capacity` and `0 <= effective_wheelchair_capacity <= vehicle.wheelchair_capacity`.
- **INV-02 (No Overbooking):** For every trip $t$ and every leg segment $e$, `reserved_seats(t, e) <= effective_seat_capacity(t)` and `reserved_wheelchair(t, e) <= effective_wheelchair_capacity(t)`.
- **INV-03 (No Negative Reservations):** `reserved_seats >= 0` and `reserved_wheelchair >= 0` on every trip and segment.
- **INV-04 (No Double Booking):** A `PassengerBooking` has **at most one** active (`CONFIRMED`) `Allocation` at any instant.
- **INV-05 (Route & Direction Compatibility):** Every active allocation's `origin_stop_id` and `destination_stop_id` exist on the assigned trip with `origin_seq < dest_seq`.
- **INV-06 (Feature Compatibility):** Every active allocation satisfies `booking.required_features <= vehicle.features`.
- **INV-07 (No Active Assignment on Cancelled Trip):** A `CONFIRMED` allocation must never point to a `CANCELLED` or `OUT_OF_SERVICE` trip (unless transitioning during disruption ingestion before replan completes, tracked via `NEEDS_REASSIGNMENT`).
- **INV-08 (Departure Time Validity):** A reassigned trip's effective departure at `origin_stop_id` must be `>= booking.earliest_departure` (never time-traveling passengers).
- **INV-09 (Reservation Conservation):** On any trip, `reserved_seats` equals the exact sum of `party_size` across all `CONFIRMED` allocations overlapping that trip/segment.
- **INV-10 (Monotonic Event Sequences):** Accepted updates for a given `(producer_id, trip_id)` strictly increase `last_event_sequence`.
- **INV-11 (Origin Provenance):** Every event, trip, booking, plan, and audit record explicitly records `data_origin` in `{"SIMULATED", "LIVE_REPORTED"}`.
- **INV-12 (Append-Only Audit Trail):** Audit records are immutable after creation; corrections emit new compensating audit records referencing `previous_audit_id`.

---

## 10. Failure Scenarios Matrix

| ID | Scenario | Expected Behavior | Verification Test Category (Phase 2+) |
| --- | --- | --- | --- |
| FS-01 | **Concurrent last-seat race:** 5 requests simultaneously claim the last 1 seat on trip T1 | Exactly 1 succeeds (`200/201`); 4 receive `409 Conflict`; `reserved_seats == effective_seat_capacity` | Concurrency test |
| FS-02 | **Duplicate disruption webhook:** Same `VEHICLE_CANCELLED` delivered 3 times with same `idempotency_key` | Applied once; next 2 return `DUPLICATE_IGNORED` with original disruption ID; single audit entry | Failure injection |
| FS-03 | **Idempotency key collision:** Same key reused with different payload body | Rejected with `409 Conflict` | API integration |
| FS-04 | **Out-of-order vehicle delay:** Sequence #7 (`+30m`) arrives before sequence #6 (`+10m`) | #7 applied; late #6 rejected as `REJECTED_STALE`; trip stays at `+30m` | Failure injection |
| FS-05 | **Capacity reduction below current load:** Bus with 18 passengers drops from 24 seats to 12 seats | Trip enters over-capacity recovery state (`effective = 12`); optimizer prioritizes 12 highest-priority passengers and reallocates 6 overflow passengers | Unit + integration |
| FS-06 | **Zero feasible alternatives:** Cancelled trip with no compatible direct trip | Affected bookings marked `UNASSIGNED` with explicit `NO_FEASIBLE_DIRECT_TRIP` escalation; no constraint violated | Unit |
| FS-07 | **Wheelchair requirement mismatch:** Only non-accessible shuttle has open seats | Wheelchair passenger is NOT assigned to incompatible shuttle; escalated or routed to accessible trip | Unit |
| FS-08 | **Mid-batch driver offline sync failure:** Network drops after HTTP request reaches server but before response reaches device | Event remains `PENDING` locally; retry resends same `idempotency_key`; server returns `DUPLICATE_IGNORED`; client marks `ACKED` | Failure injection |
| FS-09 | **Partial chunk commit failure:** Multi-chunk plan (80 allocations) fails on chunk 2 | Chunk 1 remains `CONFIRMED`, plan is `PARTIALLY_COMMITTED`; retry completes chunk 2 without duplicating chunk 1 | Failure injection |
| FS-10 | **Clock skew / stale live GPS update:** Producer sends timestamp 45 minutes old on non-offline-replay endpoint | Rejected as `REJECTED_STALE_TIMESTAMP` and logged for inspection | API integration |

---

## 11. Security & IAM Posture (Least Privilege)

- **API Handler Lambda Role:**
  - `dynamodb:GetItem`, `PutItem`, `UpdateItem`, `Query`, `BatchGetItem`, `TransactWriteItems` scoped **strictly** to `arn:aws:dynamodb:${Region}:${AccountId}:table/${TableName}` and `/index/*`. (No `Scan` in prod paths, no `DeleteTable`, no `*`.)
  - `sqs:SendMessage` scoped strictly to `ReplanQueue` ARN (when async enabled).
  - `logs:CreateLogStream`, `logs:PutLogEvents` scoped to its own Log Group.
- **Replan Worker Lambda Role:**
  - Same DynamoDB table scope + `sqs:ReceiveMessage`, `DeleteMessage`, `GetQueueAttributes` on `ReplanQueue` only.
- **No Long-Lived Keys:** GitHub/Amplify/local AWS use IAM roles/SSO. DynamoDB Local uses dummy env vars only in local docker config.
- **Auth Boundary (Hackathon MVP):** API Gateway route structure cleanly supports AWS Cognito / JWT authorizer for Operator and Driver roles (Phase 4 hardening); local dev uses explicit role headers flagged strictly as non-production (`WINTERMESH_ENV=local`).
