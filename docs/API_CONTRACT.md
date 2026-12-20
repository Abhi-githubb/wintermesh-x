# WinterMesh X — REST API Contract

**Base Path:** `/v1`  
**Content-Type:** `application/json; charset=utf-8`  
**Timestamps:** ISO-8601 UTC (`2026-12-19T08:30:00Z`)

---

## 1. Standard Headers

| Header | Required | Description |
| --- | --- | --- |
| `Idempotency-Key` | On all mutating `POST`/`PATCH` calls | Unique client-generated key (e.g., UUIDv4) preventing duplicate execution on retry. |
| `X-Correlation-Id` | Optional (server generates if absent) | Distributed tracing ID echoed in response and written to CloudWatch + audit records. |
| `X-Data-Origin` | Optional (defaults from payload; strictly validated) | `SIMULATED` or `LIVE_REPORTED`. Mismatch between header and body returns `400 Bad Request`. |
| `X-Actor-Id` / `X-Actor-Role` | Local dev only (`WINTERMESH_ENV=local`) | Identifies `OPERATOR`, `DRIVER`, or `SIMULATOR` before Cognito JWT is enabled in Phase 4. |

---

## 2. Standard Error Envelope

All `4xx` / `5xx` responses return:

```json
{
  "error": {
    "code": "CAPACITY_CONFLICT",
    "message": "Trip trip-102 no longer has 2 seats available.",
    "retryable": true,
    "details": {
      "trip_id": "trip-102",
      "requested_seats": 2,
      "available_seats": 1
    },
    "correlation_id": "corr-9b2f7e10"
  }
}
```

### Canonical HTTP Status Codes

| Status | Meaning |
| --- | --- |
| `200 OK` | Read succeeded, idempotent replay (`DUPLICATE_IGNORED`), or batch sync completed (inspect per-item `results[]`). |
| `201 Created` | New entity, disruption, or recovery plan created. |
| `202 Accepted` | Async replan job accepted onto SQS queue (when `ASYNC_REPLAN_ENABLED=true`). |
| `400 Bad Request` | Schema validation error or domain invariant violation (e.g., negative capacity). |
| `404 Not Found` | Referenced stop, route, trip, booking, disruption, or plan does not exist. |
| `409 Conflict` | Idempotency key payload mismatch, stale `source_sequence`, invalid state transition, or capacity/version commit conflict. |
| `422 Unprocessable Entity` | Syntactically valid request violating business preconditions (e.g., approving an already-committed plan). |
| `429 Too Many Requests` | Rate limit / DynamoDB throttling; client should retry with exponential backoff. |
| `500 Internal Server Error` | Unexpected server error (stack traces never exposed). |

---

## 3. Endpoints

### 3.1 Health & Metadata

#### `GET /v1/health`
Returns service status, active environment flags (`require_operator_approval`, `allow_simulated_data`, `async_replan_enabled`), and table connectivity check.

```json
{
  "status": "ok",
  "service": "wintermesh-x",
  "version": "0.1.0",
  "environment": "local",
  "require_operator_approval": true,
  "timestamp": "2026-12-19T08:00:00Z"
}
```

---

### 3.2 Network Graph & State Snapshot

#### `GET /v1/network/snapshot`
Query params: `data_origin` (`ALL` | `SIMULATED` | `LIVE_REPORTED`), `status` (optional trip status filter).  
Returns stops, routes, vehicles, trips (with live seat availability & `reliability_score`), active bookings summary, and explicit origin counts so the UI can clearly badge simulated vs live data.

#### `POST /v1/network/seed` *(Demo / Local only — blocked when `ALLOW_SIMULATED_DATA=false`)*
Seeds a realistic winter transit scenario (all entities tagged `data_origin: "SIMULATED"`). Requires `Idempotency-Key`.

#### `GET /v1/trips/{trip_id}`
Returns full trip record, stop schedule with effective departures, vehicle features, current capacity/reservations, `version`, `last_event_sequence`, and active allocations.

#### `GET /v1/trips/{trip_id}/allocations`
Returns all allocations for the trip (`CONFIRMED`, `NEEDS_REASSIGNMENT`, `SUPERSEDED`).

---

### 3.3 Bookings

#### `POST /v1/bookings`
Creates a passenger booking and atomically reserves seats on `preferred_trip_id` (if specified and feasible).

**Request:**
```json
{
  "passenger_ref": "PAX-4412",
  "origin_stop_id": "STOP-HUB-A",
  "destination_stop_id": "STOP-HOSP-1",
  "preferred_trip_id": "TRIP-101",
  "party_size": 1,
  "wheelchair_count": 1,
  "required_features": ["WHEELCHAIR", "HEATED_CABIN"],
  "priority_tier": "MEDICAL",
  "earliest_departure": "2026-12-19T08:15:00Z",
  "max_wait_minutes": 45,
  "data_origin": "SIMULATED"
}
```

**Response (`201 Created`):** Returns booking with `allocation_status` (`CONFIRMED` or `UNASSIGNED`) and `allocation_id`. Returns `409 Conflict` if `preferred_trip_id` lacks capacity or required features.

#### `GET /v1/bookings`
Query params: `trip_id`, `allocation_status`, `data_origin`, `limit`, `cursor`.

---

### 3.4 Disruptions & Automatic Replanning

#### `POST /v1/disruptions`
Ingests a disruption event idempotently, updates the affected trip/vehicle atomically, and optionally generates a `PROPOSED` recovery plan (`auto_replan: true` by default).

**Request:**
```json
{
  "event_type": "VEHICLE_CANCELLED",
  "trip_id": "TRIP-101",
  "vehicle_id": "VEH-01",
  "producer_id": "ops-console-1",
  "source_sequence": 12,
  "occurred_at": "2026-12-19T08:05:00Z",
  "delay_seconds": 0,
  "new_seat_capacity": null,
  "new_wheelchair_capacity": null,
  "reason": "Hydraulic door freeze at Hub A",
  "data_origin": "LIVE_REPORTED",
  "auto_replan": true
}
```

**Response (`201 Created` or `200 OK` on duplicate replay):**
```json
{
  "disruption_id": "dis-01J...",
  "processing_status": "APPLIED",
  "affected_booking_count": 14,
  "trip_status_after": "CANCELLED",
  "recovery_plan": {
    "plan_id": "plan-01J...",
    "status": "PROPOSED",
    "requires_operator_approval": true,
    "fulfilled_count": 13,
    "unassigned_count": 1,
    "objective_score": 10342.5
  },
  "data_origin": "LIVE_REPORTED",
  "correlation_id": "corr-..."
}
```

Possible `processing_status` values:
- `APPLIED`
- `DUPLICATE_IGNORED` (idempotent replay)
- `REJECTED_STALE` (returns `409 Conflict` on direct endpoint)
- `REJECTED_STALE_TIMESTAMP` (returns `409 Conflict`)
- `REJECTED_INVALID_TRANSITION` (returns `409 Conflict`)

---

### 3.5 Recovery Plans (Human-in-the-Loop Oversight)

#### `GET /v1/plans`
Query params: `status`, `disruption_id`, `limit`, `cursor`.

#### `GET /v1/plans/{plan_id}`
Returns full `RecoveryPlan`, including:
- `plan_id`, `network_snapshot_version`, `affected_passenger_count`, `reassigned_count`
- `proposals[]` (with `cost_breakdown` and `reason_code`) and `unassigned[]` escalations (with reason codes)
- `preserved_allocation_ids[]` (unaffected active reservations left untouched)
- `total_delay_minutes`, `capacity_utilization`, `execution_time_ms`
- `optimization_method` (`EXACT_MCMF_UNIT_SEAT`, `EXACT_MCMF_LEXICOGRAPHIC_TIERS`, `HYBRID_EXACT_UNIT_AND_HEURISTIC_GROUP`, `HEURISTIC_GROUP_DUAL_RESOURCE`, `TIME_BUDGET_FALLBACK`, `NO_OP_NO_AFFECTED`)
- `is_globally_optimal`, `is_feasible`, `validation_errors[]`, `time_budget_exceeded`
- `weights`, `trip_versions_snapshot`, `data_origin`

#### `POST /v1/plans/{plan_id}/commit`
Approves and atomically commits a `PROPOSED` (or resumes a `PARTIALLY_COMMITTED`) recovery plan via chunked `TransactWriteItems`.

**Request:**
```json
{
  "operator_note": "Approved after verifying Trip 102 heater OK",
  "auto_replan_on_conflict": true
}
```

**Response (`200 OK`):**
```json
{
  "plan_id": "plan-01J...",
  "status": "COMMITTED",
  "committed_count": 13,
  "unassigned_count": 1,
  "conflict_retries": 0,
  "replacement_plan_id": null,
  "audit_id": "aud-01J..."
}
```

If concurrent updates exhausted conflict retries, returns `409 Conflict` with `replacement_plan_id` (if a fresh `PROPOSED` plan was generated for review).

#### `POST /v1/plans/{plan_id}/reject`
Marks a `PROPOSED` plan `REJECTED` with operator reason and records an audit entry. Does not modify seats.

#### `POST /v1/trips/{trip_id}/replan`
Manually triggers a fresh `PROPOSED` recovery plan for `NEEDS_REASSIGNMENT` / `UNASSIGNED` passengers.

---

### 3.6 Offline Driver Synchronization

#### `POST /v1/driver-sync/batch`
Accepts a batch of locally queued offline events from a driver device (max 25 items per call). Events are processed independently in ascending `source_sequence` order per `vehicle_id`.

**Request:**
```json
{
  "device_id": "driver-tab-veh04",
  "submitted_at": "2026-12-19T08:22:10Z",
  "events": [
    {
      "event_id": "evt-a1",
      "idempotency_key": "driver-tab-veh04:101",
      "producer_id": "driver-tab-veh04",
      "vehicle_id": "VEH-04",
      "trip_id": "TRIP-104",
      "source_sequence": 101,
      "event_type": "VEHICLE_DELAYED",
      "delay_seconds": 900,
      "occurred_at": "2026-12-19T08:14:00Z",
      "is_offline_replay": true,
      "data_origin": "LIVE_REPORTED",
      "reason": "Black ice deceleration on Bridge Sector"
    }
  ]
}
```

**Response (`200 OK`):**
```json
{
  "device_id": "driver-tab-veh04",
  "processed_at": "2026-12-19T08:22:11Z",
  "results": [
    {
      "event_id": "evt-a1",
      "idempotency_key": "driver-tab-veh04:101",
      "status": "APPLIED",
      "should_dequeue": true,
      "reason_code": null,
      "server_trip_sequence": 101,
      "disruption_id": "dis-01J..."
    }
  ]
}
```

> **Client Contract:** Driver client removes an event from `PENDING` **only** when `should_dequeue: true` (`APPLIED` or `DUPLICATE_IGNORED` → `ACKED`; `REJECTED_STALE` / `REJECTED_INVALID_TRANSITION` → `REJECTED_TERMINAL` moved to visible review queue). Any missing entry or HTTP `5xx`/`429` MUST remain `PENDING`.

---

### 3.7 Audit Trail

#### `GET /v1/audit`
Query params:
- `date` (`YYYY-MM-DD`, defaults to today UTC)
- `entity_type` (`TRIP`, `BOOKING`, `DISRUPTION`, `PLAN`, `VEHICLE`) + `entity_id` (uses GSI2)
- `data_origin` (`SIMULATED` | `LIVE_REPORTED` | `ALL`)
- `limit` (default 50, max 200)
- `cursor`

Returns immutable chronological audit records including `action`, `actor_id`, `data_origin`, `correlation_id`, `summary`, and `details`.
