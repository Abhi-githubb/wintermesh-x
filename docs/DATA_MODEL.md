# WinterMesh X — Data Model & Storage Design

**Primary Store:** Amazon DynamoDB (Single-Table Design, `PAY_PER_REQUEST` on-demand billing, Point-in-Time Recovery enabled)  
**Client Offline Store:** IndexedDB (`wintermesh_driver_outbox_v1`)  
**Table Name (Env):** `${DYNAMODB_TABLE_NAME}` (e.g., `wintermesh-x-local`, `wintermesh-x-dev`)

---

## 1. Key Schema & Indexes

| Key / Index | Partition Key (`PK`) | Sort Key (`SK`) | Projection | Purpose |
| --- | --- | --- | --- | --- |
| **Base Table** | `PK` (S) | `SK` (S) | — | Primary entity lookup & atomic transactions |
| **GSI1** (`entity-status-index`) | `GSI1PK` (S) | `GSI1SK` (S) | `ALL` | List trips by status/departure, bookings by trip, plans by status |
| **GSI2** (`route-origin-index`) | `GSI2PK` (S) | `GSI2SK` (S) | `ALL` | Find candidate trips on a route/stop corridor & audit by entity |

**TTL Attribute:** `ttl_epoch` (N, Unix seconds) — enabled on `IDEM#*` (7 days default) and optional ephemeral simulator snapshots. Audit records are **never** TTL-expired during hackathon/active audit retention (`AUDIT_RETENTION_DAYS`).

---

## 2. Entity Access Patterns & Item Shapes

### 2.1 Transit Graph Entities

| Entity | `PK` | `SK` | `GSI1PK` / `GSI1SK` | `GSI2PK` / `GSI2SK` | Key Attributes |
| --- | --- | --- | --- | --- | --- |
| **Stop** | `STOP#{stop_id}` | `META` | `TYPE#STOP` / `{stop_id}` | `NETWORK#{network_id}` / `STOP#{stop_id}` | `name`, `lat`, `lon`, `is_heated_shelter`, `is_wheelchair_accessible`, `data_origin` |
| **Route** | `ROUTE#{route_id}` | `META` | `TYPE#ROUTE` / `{route_id}` | `NETWORK#{network_id}` / `ROUTE#{route_id}` | `code`, `name`, `stops[]` (ordered `stop_id`, `sequence`, `offset_seconds`), `data_origin` |
| **Vehicle** | `VEHICLE#{vehicle_id}` | `META` | `VEHICLE_STATUS#{status}` / `{vehicle_id}` | `NETWORK#{network_id}` / `VEHICLE#{vehicle_id}` | `label`, `seat_capacity`, `wheelchair_capacity`, `features[]` (SS), `last_telemetry_sequence`, `last_seen_at`, `connectivity_state`, `data_origin`, `version` |
| **Trip** | `TRIP#{trip_id}` | `META` | `TRIP_STATUS#{status}` / `{eff_dep_iso}#{trip_id}` | `ROUTE#{route_id}` / `{eff_dep_iso}#{trip_id}` | `route_id`, `vehicle_id`, `status`, `stop_times[]`, `effective_seat_capacity`, `reserved_seats`, `effective_wheelchair_capacity`, `reserved_wheelchair`, `vehicle_features[]`, `delay_seconds`, `weather_risk`, `reliability_score`, `last_event_sequence`, `version`, `data_origin`, `updated_at` |

> **Candidate Trip Lookup Pattern:** Query `GSI2` with `GSI2PK = ROUTE#{route_id}` and `GSI2SK BETWEEN {window_start} AND {window_end}` (or query `GSI1` for active statuses across routes serving the OD pair using Stop-to-Route index item below).

| Entity | `PK` | `SK` | Purpose |
| --- | --- | --- | --- |
| **StopRouteIndex** | `STOP#{stop_id}` | `ROUTE#{route_id}#{sequence:04d}` | O(1) Query to discover all routes visiting a stop (used to locate direct candidate trips across alternative routes without `Scan`). |

### 2.2 Passenger Bookings & Allocations

| Entity | `PK` | `SK` | `GSI1PK` / `GSI1SK` | Key Attributes |
| --- | --- | --- | --- | --- |
| **PassengerBooking** | `BOOKING#{booking_id}` | `META` | `TRIP_BOOKINGS#{current_trip_id}` / `{priority_rank}#{booking_id}` | `passenger_ref`, `origin_stop_id`, `destination_stop_id`, `preferred_route_id`, `party_size`, `wheelchair_count`, `required_features[]`, `priority_tier`, `earliest_departure`, `max_wait_minutes`, `allocation_status`, `current_trip_id`, `current_allocation_id`, `version`, `data_origin`, `updated_at` |
| **Allocation** | `BOOKING#{booking_id}` | `ALLOC#{created_at_iso}#{allocation_id}` | `TRIP_ALLOCS#{trip_id}` / `{status}#{booking_id}` | `allocation_id`, `trip_id`, `origin_stop_id`, `destination_stop_id`, `origin_seq`, `dest_seq`, `party_size`, `wheelchair_count`, `status` (`CONFIRMED`, `NEEDS_REASSIGNMENT`, `SUPERSEDED`, `RELEASED`), `plan_id`, `reason_code`, `data_origin`, `created_at` |

*(Unassigned bookings have `GSI1PK = BOOKING_STATUS#UNASSIGNED` or `TRIP_BOOKINGS#NONE` so operators can query all unserved passengers directly without `Scan`.)*

### 2.3 Disruptions, Idempotency & Recovery Plans

| Entity | `PK` | `SK` | `GSI1PK` / `GSI1SK` | Key Attributes |
| --- | --- | --- | --- | --- |
| **DisruptionEvent** | `DISRUPTION#{disruption_id}` | `META` | `DISRUPTION_STATUS#{status}` / `{occurred_at_iso}#{disruption_id}` | `event_type`, `trip_id`, `vehicle_id`, `delay_seconds`, `new_seat_capacity`, `new_wheelchair_capacity`, `reason`, `source_sequence`, `producer_id`, `idempotency_key`, `data_origin`, `occurred_at`, `received_at`, `processing_status` |
| **IdempotencyRecord** | `IDEM#{idempotency_key}` | `META` | — | `request_hash` (sha256 hex), `response_status_code`, `response_body_json`, `entity_id`, `created_at`, `ttl_epoch` |
| **RecoveryPlan** | `PLAN#{plan_id}` | `META` | `PLAN_STATUS#{status}` / `{created_at_iso}#{plan_id}` | `disruption_id`, `status` (`PROPOSED`, `APPROVED`, `COMMITTING`, `PARTIALLY_COMMITTED`, `COMMITTED`, `CONFLICT_REQUIRES_OPERATOR`, `REJECTED`), `objective_score`, `weights_json`, `trip_versions_snapshot`, `proposals[]` (or child items if > 200 KB), `committed_allocation_ids[]`, `unassigned_count`, `fulfilled_count`, `requires_operator_approval`, `approved_by`, `data_origin`, `version`, `created_at`, `updated_at` |
| **PlanProposalItem** *(when plan is large)* | `PLAN#{plan_id}` | `PROP#{booking_id}` | — | `from_trip_id`, `to_trip_id`, `wait_minutes`, `cost_breakdown`, `reason_code`, `commit_status` (`PENDING`, `COMMITTED`, `FAILED`) |

### 2.4 Append-Only Audit Log

| Entity | `PK` | `SK` | `GSI2PK` / `GSI2SK` | Key Attributes |
| --- | --- | --- | --- | --- |
| **AuditRecord** | `AUDIT#{yyyy-mm-dd}` | `{ts_iso}#{audit_id}` | `ENTITY#{entity_type}#{entity_id}` / `{ts_iso}#{audit_id}` | `audit_id`, `action` (e.g., `DISRUPTION_APPLIED`, `PLAN_GENERATED`, `ALLOCATION_COMMITTED`, `ALLOCATION_SUPERSEDED`, `EVENT_REJECTED_STALE`, `PLAN_CONFLICT_REPLANNED`), `actor_id`, `actor_role`, `entity_type`, `entity_id`, `correlation_id`, `idempotency_key`, `previous_audit_id`, `data_origin`, `summary`, `details_json`, `recorded_at` |

> **Immutability Rule:** `AuditRecord` items are written exclusively via `PutItem` with `ConditionExpression: attribute_not_exists(PK)`. No `UpdateItem` or `DeleteItem` permissions are required for `AUDIT#*` in normal application code.

---

## 3. Atomic Condition Expressions

### 3.1 Prevent Double Booking & Negative Seats on Allocation Commit

```python
# Reserve seats on target trip
Update = {
    "TableName": table_name,
    "Key": {"PK": f"TRIP#{trip_id}", "SK": "META"},
    "UpdateExpression": (
        "SET reserved_seats = reserved_seats + :seats, "
        "reserved_wheelchair = reserved_wheelchair + :wc, "
        "version = version + :one, "
        "updated_at = :now"
    ),
    "ConditionExpression": (
        "version = :expected_version "
        "AND #status IN (:s_sched, :s_delay, :s_rest) "
        "AND reserved_seats + :seats <= effective_seat_capacity "
        "AND reserved_wheelchair + :wc <= effective_wheelchair_capacity"
    ),
    "ExpressionAttributeNames": {"#status": "status"},
    "ExpressionAttributeValues": {
        ":seats": party_size,
        ":wc": wheelchair_count,
        ":one": 1,
        ":expected_version": snapshot_version,
        ":s_sched": "SCHEDULED",
        ":s_delay": "DELAYED",
        ":s_rest": "RESTORED",
        ":now": now_iso,
    },
}
```

### 3.2 Release Seats Safely (Never Below Zero)

```python
ConditionExpression = (
    "version = :expected_version "
    "AND reserved_seats >= :seats "
    "AND reserved_wheelchair >= :wc"
)
```

### 3.3 Reject Stale Disruption / Telemetry Update

```python
ConditionExpression = (
    "version = :expected_version "
    "AND last_event_sequence < :incoming_sequence "
    "AND #status <> :completed"
)
```

---

## 4. DynamoDB Transaction Size Budget

AWS enforces **max 100 items** and **4 MB** per `TransactWriteItems`.

| Operation | Items Used per Unit | Safe Batch Limit |
| --- | --- | --- |
| Single disruption ingestion | 1 `IDEM` + 1 `TRIP` + 1 `DISRUPTION` + 1 `AUDIT` = **4 items** | Always single txn |
| Recovery plan commit chunk | Per allocation: 1 `BOOKING` update + 1 `ALLOC` put (+ 1 old `ALLOC` update if reassigning) = **3 items**; plus `TRIP` updates & 1 `IDEM` + 1 `AUDIT` | **`MAX_ALLOCATIONS_PER_TXN = 25..40`** (keeps worst-case ≤ 90 items) |

*(Note: Setting `MAX_ALLOCATIONS_PER_TXN = 25` guarantees even when every single allocation supersedes an old allocation and targets a distinct trip, `25*3 + 10 = 85 <= 100` items with safety margin. Let's enforce a dynamic item-count check in Phase 2 repository code so the limit can never be breached.)*

---

## 5. Offline Driver Queue Schema (IndexedDB — Phase 3)

Database: `wintermesh_driver_outbox_v1`  
Object store: `outbox_events` (keyPath: `event_id`)  
Indexes:
- `by_status` on `sync_status`
- `by_vehicle_seq` (unique) on `[vehicle_id, source_sequence]`

```typescript
interface OutboxEvent {
  event_id: string;                // UUIDv4
  idempotency_key: string;         // Stable across retries
  producer_id: string;             // e.g., "driver-device-veh12"
  vehicle_id: string;
  trip_id: string;
  source_sequence: number;         // Monotonic local counter per vehicle
  event_type: "VEHICLE_DELAYED" | "CAPACITY_REDUCED" | "VEHICLE_CANCELLED" | "VEHICLE_RESTORED" | "TELEMETRY";
  payload: Record<string, unknown>;
  data_origin: "LIVE_REPORTED" | "SIMULATED";
  occurred_at: string;             // ISO-8601 UTC when driver created it
  sync_status: "PENDING" | "IN_FLIGHT" | "ACKED" | "REJECTED_TERMINAL";
  attempt_count: number;
  next_retry_at: string | null;
  lease_expires_at: string | null; // Protects against tab crash mid-sync
  last_error_code: string | null;
  server_result: Record<string, unknown> | null;
  created_at: string;
  updated_at: string;
}
```
