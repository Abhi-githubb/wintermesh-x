"""Thread-safe transactional InMemoryRepository implementing RepositoryPort.

Simulates DynamoDB `TransactWriteItems` semantics (all-or-nothing under RLock,
optimistic version guards, durable idempotency ledger with SHA-256 fingerprint
checks, aggregated per-trip deltas, per-producer sequence watermarks, atomic
chunk progress persistence, and append-only audit log).

Clearly labeled as an in-memory transactional test double — NOT a real DynamoDB
database process.
"""

from __future__ import annotations

import threading
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from wintermesh.application.ports import (
    BookingPersistResult,
    ChunkCommitRequest,
    ChunkCommitResult,
    DisruptionPersistResult,
    NotFoundError,
    VersionConflictError,
)
from wintermesh.domain.enums import (
    AllocationStatus,
    AuditAction,
    DataOrigin,
    DisruptionType,
    EventProcessingStatus,
    RecoveryPlanStatus,
    TripStatus,
)
from wintermesh.domain.errors import (
    CapacityExceededError,
    IdempotencyConflictError,
    InvalidStateTransitionError,
)
from wintermesh.domain.events import DisruptionEvent
from wintermesh.domain.network import Route, Stop, Trip, TripStop, Vehicle
from wintermesh.domain.passenger import Allocation, PassengerBooking
from wintermesh.domain.recovery import AuditRecord, RecoveryPlan


class InMemoryRepository:
    """Thread-safe transactional store matching DynamoDB single-table invariants."""

    def __init__(self, *, fail_on_chunk_index: int | None = None) -> None:
        self._lock = threading.RLock()
        self.stops: dict[str, Stop] = {}
        self.routes: dict[str, Route] = {}
        self.vehicles: dict[str, Vehicle] = {}
        self.trips: dict[str, Trip] = {}
        self.trip_producer_seqs: dict[str, dict[str, int]] = {}
        self.bookings: dict[str, PassengerBooking] = {}
        self.allocations: dict[str, Allocation] = {}
        self.disruptions: list[DisruptionEvent] = []
        self.plans: dict[str, RecoveryPlan] = {}
        self.plan_completed_bookings: dict[str, set[str]] = {}
        self.idempotency: dict[str, tuple[str, int, dict[str, Any], str]] = {}
        self.audit_log: list[AuditRecord] = []
        # Fault-injection hook (optional, for testing partial multi-chunk failures)
        self.fail_on_chunk_index = fail_on_chunk_index
        self._fault_triggered = False

    # ------------------------------------------------------------------
    # Network Entities
    # ------------------------------------------------------------------
    def upsert_stop(self, stop: Stop) -> None:
        with self._lock:
            self.stops[stop.stop_id] = stop

    def list_stops(self) -> list[Stop]:
        with self._lock:
            return sorted(self.stops.values(), key=lambda s: s.stop_id)

    def upsert_route(self, route: Route) -> None:
        with self._lock:
            self.routes[route.route_id] = route

    def list_routes(self) -> list[Route]:
        with self._lock:
            return sorted(self.routes.values(), key=lambda r: r.route_id)

    def upsert_vehicle(self, vehicle: Vehicle) -> None:
        with self._lock:
            self.vehicles[vehicle.vehicle_id] = vehicle

    def get_vehicle(self, vehicle_id: str) -> Vehicle | None:
        with self._lock:
            return self.vehicles.get(vehicle_id)

    def list_vehicles(self) -> list[Vehicle]:
        with self._lock:
            return sorted(self.vehicles.values(), key=lambda v: v.vehicle_id)

    def register_trip(self, trip: Trip) -> None:
        with self._lock:
            self.trips[trip.trip_id] = trip
            self.trip_producer_seqs.setdefault(trip.trip_id, {})

    def get_trip(self, trip_id: str) -> Trip | None:
        with self._lock:
            return self.trips.get(trip_id)

    def list_trips(self) -> list[Trip]:
        with self._lock:
            return sorted(self.trips.values(), key=lambda t: t.trip_id)

    def get_trip_producer_sequences(self, trip_id: str) -> dict[str, int]:
        with self._lock:
            return dict(self.trip_producer_seqs.get(trip_id, {}))

    # ------------------------------------------------------------------
    # Bookings & Allocations
    # ------------------------------------------------------------------
    def get_booking(self, booking_id: str) -> PassengerBooking | None:
        with self._lock:
            return self.bookings.get(booking_id)

    def list_bookings(self, *, trip_id: str | None = None) -> list[PassengerBooking]:
        with self._lock:
            vals = self.bookings.values()
            if trip_id is not None:
                vals = [b for b in vals if b.current_trip_id == trip_id]
            return sorted(vals, key=lambda b: b.booking_id)

    def list_allocations(self, *, trip_id: str | None = None) -> list[Allocation]:
        with self._lock:
            vals = self.allocations.values()
            if trip_id is not None:
                vals = [a for a in vals if a.trip_id == trip_id]
            return sorted(vals, key=lambda a: (a.created_at, a.allocation_id))

    def _check_idem(self, key: str, request_hash: str) -> dict[str, Any] | None:
        existing = self.idempotency.get(key)
        if existing is None:
            return None
        stored_hash, _code, body, _eid = existing
        if stored_hash != request_hash:
            raise IdempotencyConflictError(
                f"Idempotency key '{key}' was already used with a different request payload."
            )
        return body

    def create_booking_atomic(
        self,
        *,
        booking: PassengerBooking,
        trip_id: str | None,
        allocation: Allocation | None,
        expected_trip_version: int | None,
        idempotency_key: str,
        request_hash: str,
        audit: AuditRecord,
        now: datetime,
    ) -> BookingPersistResult:
        with self._lock:
            replay = self._check_idem(idempotency_key, request_hash)
            if replay is not None:
                prev_b = self.bookings[booking.booking_id]
                prev_a = (
                    self.allocations.get(prev_b.current_allocation_id)
                    if prev_b.current_allocation_id
                    else None
                )
                return BookingPersistResult(
                    booking=prev_b, allocation=prev_a, replayed=True, stored_response=replay
                )

            if booking.booking_id in self.bookings:
                raise VersionConflictError(
                    f"Booking '{booking.booking_id}' already exists.",
                    details={"booking_id": booking.booking_id},
                )

            if trip_id is not None and allocation is not None:
                trip = self.trips.get(trip_id)
                if trip is None:
                    raise NotFoundError(f"Trip '{trip_id}' not found.")
                if expected_trip_version is not None and trip.version != expected_trip_version:
                    raise VersionConflictError(
                        f"Trip '{trip_id}' version mismatch (expected {expected_trip_version}, actual {trip.version}).",
                        details={"trip_id": trip_id, "expected": expected_trip_version, "actual": trip.version},
                    )
                if not trip.status.is_bookable:
                    raise InvalidStateTransitionError(
                        f"Cancelled/unavailable trip '{trip_id}' cannot receive confirmed reservations."
                    )
                if trip.reserved_seats + allocation.party_size > trip.effective_seat_capacity:
                    raise CapacityExceededError(
                        f"Trip '{trip_id}' lacks {allocation.party_size} seat(s) "
                        f"(available: {trip.available_seats}).",
                        details={"trip_id": trip_id, "available_seats": trip.available_seats},
                    )
                if trip.reserved_wheelchair + allocation.wheelchair_count > trip.effective_wheelchair_capacity:
                    raise CapacityExceededError(
                        f"Trip '{trip_id}' lacks {allocation.wheelchair_count} wheelchair bay(s).",
                        details={"trip_id": trip_id, "available_wheelchair": trip.available_wheelchair},
                    )
                self.trips[trip_id] = replace(
                    trip,
                    reserved_seats=trip.reserved_seats + allocation.party_size,
                    reserved_wheelchair=trip.reserved_wheelchair + allocation.wheelchair_count,
                    version=trip.version + 1,
                    updated_at=now,
                )
                self.allocations[allocation.allocation_id] = allocation

            self.bookings[booking.booking_id] = booking
            self.audit_log.append(audit)
            summary = {
                "booking_id": booking.booking_id,
                "allocation_id": allocation.allocation_id if allocation else None,
                "trip_id": trip_id,
                "allocation_status": booking.allocation_status.value,
            }
            self.idempotency[idempotency_key] = (request_hash, 201, summary, booking.booking_id)
            return BookingPersistResult(booking=booking, allocation=allocation, replayed=False)

    def release_allocation_atomic(
        self,
        *,
        booking_id: str,
        idempotency_key: str,
        request_hash: str,
        audit: AuditRecord,
        now: datetime,
    ) -> tuple[PassengerBooking, bool]:
        with self._lock:
            replay = self._check_idem(idempotency_key, request_hash)
            if replay is not None:
                return self.bookings[booking_id], True

            booking = self.bookings.get(booking_id)
            if booking is None:
                raise NotFoundError(f"Booking '{booking_id}' not found.")
            if booking.current_allocation_id and booking.current_trip_id:
                alloc = self.allocations.get(booking.current_allocation_id)
                trip = self.trips.get(booking.current_trip_id)
                if alloc and alloc.status == AllocationStatus.CONFIRMED:
                    self.allocations[alloc.allocation_id] = replace(
                        alloc, status=AllocationStatus.RELEASED
                    )
                    if trip and trip.reserved_seats >= alloc.party_size and trip.reserved_wheelchair >= alloc.wheelchair_count:
                        self.trips[trip.trip_id] = replace(
                            trip,
                            reserved_seats=trip.reserved_seats - alloc.party_size,
                            reserved_wheelchair=trip.reserved_wheelchair - alloc.wheelchair_count,
                            version=trip.version + 1,
                            updated_at=now,
                        )
            updated = replace(
                booking,
                allocation_status=AllocationStatus.RELEASED,
                current_trip_id=None,
                current_allocation_id=None,
                version=booking.version + 1,
                updated_at=now,
            )
            self.bookings[booking_id] = updated
            self.audit_log.append(audit)
            self.idempotency[idempotency_key] = (
                request_hash,
                200,
                {"booking_id": booking_id, "allocation_status": AllocationStatus.RELEASED.value},
                booking_id,
            )
            return updated, False

    # ------------------------------------------------------------------
    # Disruptions & Per-Producer Ordering
    # ------------------------------------------------------------------
    def apply_disruption_atomic(
        self,
        *,
        event: DisruptionEvent,
        request_hash: str,
        expected_trip_version: int | None,
        audit: AuditRecord,
        now: datetime,
        max_stale_seconds: int = 900,
    ) -> DisruptionPersistResult:
        with self._lock:
            replay = self._check_idem(event.idempotency_key, request_hash)
            if replay is not None:
                return DisruptionPersistResult(
                    disruption_id=str(replay["disruption_id"]),
                    processing_status=EventProcessingStatus.DUPLICATE_IGNORED,
                    trip=self.trips.get(event.trip_id),
                    replayed=True,
                    server_revision=replay.get("server_revision"),
                    stored_response=replay,
                )

            trip = self.trips.get(event.trip_id)
            if trip is None:
                raise NotFoundError(f"Trip '{event.trip_id}' not found.")

            # Authoritative server version check if caller requested CAS semantics
            if expected_trip_version is not None and trip.version != expected_trip_version:
                raise VersionConflictError(
                    f"Trip '{event.trip_id}' version mismatch (expected {expected_trip_version}, actual {trip.version}).",
                    details={"trip_id": event.trip_id, "expected": expected_trip_version, "actual": trip.version},
                )

            # Per-producer monotonic sequence check (NEVER compares sequences across devices!)
            p_seqs = self.trip_producer_seqs.setdefault(event.trip_id, {})
            last_producer_seq = p_seqs.get(event.producer_id, 0)
            if event.source_sequence <= last_producer_seq:
                body = {
                    "disruption_id": event.disruption_id,
                    "processing_status": EventProcessingStatus.REJECTED_STALE.value,
                    "reason_code": "STALE_PRODUCER_SEQUENCE",
                    "server_revision": trip.version,
                }
                self.idempotency[event.idempotency_key] = (
                    request_hash,
                    200,
                    body,
                    event.disruption_id,
                )
                self.audit_log.append(
                    replace(
                        audit,
                        action=AuditAction.EVENT_REJECTED_STALE,
                        summary=(
                            f"Rejected stale update on {event.trip_id} from {event.producer_id}: "
                            f"seq {event.source_sequence} <= {last_producer_seq}"
                        ),
                    )
                )
                return DisruptionPersistResult(
                    disruption_id=event.disruption_id,
                    processing_status=EventProcessingStatus.REJECTED_STALE,
                    trip=trip,
                    reason_code="STALE_PRODUCER_SEQUENCE",
                    server_revision=trip.version,
                )

            # Live non-offline timestamp staleness guard
            if (
                event.data_origin == DataOrigin.LIVE_REPORTED
                and not event.is_offline_replay
                and (now - event.occurred_at).total_seconds() > max_stale_seconds
            ):
                body = {
                    "disruption_id": event.disruption_id,
                    "processing_status": EventProcessingStatus.REJECTED_STALE_TIMESTAMP.value,
                    "reason_code": "STALE_TIMESTAMP",
                    "server_revision": trip.version,
                }
                self.idempotency[event.idempotency_key] = (
                    request_hash,
                    200,
                    body,
                    event.disruption_id,
                )
                return DisruptionPersistResult(
                    disruption_id=event.disruption_id,
                    processing_status=EventProcessingStatus.REJECTED_STALE_TIMESTAMP,
                    trip=trip,
                    reason_code="STALE_TIMESTAMP",
                    server_revision=trip.version,
                )

            # State transition guards
            if trip.status == TripStatus.COMPLETED or (
                event.event_type in {DisruptionType.VEHICLE_DELAYED, DisruptionType.CAPACITY_REDUCED}
                and trip.status in {TripStatus.CANCELLED, TripStatus.OUT_OF_SERVICE}
            ):
                body = {
                    "disruption_id": event.disruption_id,
                    "processing_status": EventProcessingStatus.REJECTED_INVALID_TRANSITION.value,
                    "reason_code": "INVALID_TRIP_STATE_TRANSITION",
                    "server_revision": trip.version,
                }
                self.idempotency[event.idempotency_key] = (
                    request_hash,
                    200,
                    body,
                    event.disruption_id,
                )
                return DisruptionPersistResult(
                    disruption_id=event.disruption_id,
                    processing_status=EventProcessingStatus.REJECTED_INVALID_TRANSITION,
                    trip=trip,
                    reason_code="INVALID_TRIP_STATE_TRANSITION",
                    server_revision=trip.version,
                )

            # Detect multi-device conflict (another producer already modified trip earlier)
            other_producers = {pid for pid in p_seqs if pid != event.producer_id}
            conflict_detected = bool(other_producers)

            if event.event_type == DisruptionType.VEHICLE_CANCELLED:
                new_trip = replace(
                    trip,
                    status=TripStatus.CANCELLED,
                    effective_seat_capacity=0,
                    effective_wheelchair_capacity=0,
                    last_event_sequence=max(trip.last_event_sequence, event.source_sequence),
                    version=trip.version + 1,
                    updated_at=now,
                )
            elif event.event_type == DisruptionType.VEHICLE_DELAYED:
                new_stops = tuple(
                    TripStop(st.stop_id, st.sequence, st.scheduled_arrival, st.scheduled_departure, event.delay_seconds)
                    for st in trip.stop_times
                )
                new_trip = replace(
                    trip,
                    status=TripStatus.DELAYED,
                    delay_seconds=event.delay_seconds,
                    stop_times=new_stops,
                    last_event_sequence=max(trip.last_event_sequence, event.source_sequence),
                    version=trip.version + 1,
                    updated_at=now,
                )
            elif event.event_type == DisruptionType.CAPACITY_REDUCED:
                new_seats = (
                    min(trip.max_seat_capacity, event.new_seat_capacity)
                    if event.new_seat_capacity is not None
                    else trip.effective_seat_capacity
                )
                new_wc = (
                    min(trip.max_wheelchair_capacity, event.new_wheelchair_capacity)
                    if event.new_wheelchair_capacity is not None
                    else trip.effective_wheelchair_capacity
                )
                new_trip = replace(
                    trip,
                    effective_seat_capacity=new_seats,
                    effective_wheelchair_capacity=new_wc,
                    last_event_sequence=max(trip.last_event_sequence, event.source_sequence),
                    version=trip.version + 1,
                    updated_at=now,
                )
            else:  # VEHICLE_RESTORED
                new_stops = tuple(
                    TripStop(st.stop_id, st.sequence, st.scheduled_arrival, st.scheduled_departure, event.delay_seconds)
                    for st in trip.stop_times
                )
                new_trip = replace(
                    trip,
                    status=TripStatus.RESTORED,
                    delay_seconds=event.delay_seconds,
                    stop_times=new_stops,
                    effective_seat_capacity=(
                        min(trip.max_seat_capacity, event.new_seat_capacity)
                        if event.new_seat_capacity is not None
                        else trip.max_seat_capacity
                    ),
                    effective_wheelchair_capacity=(
                        min(trip.max_wheelchair_capacity, event.new_wheelchair_capacity)
                        if event.new_wheelchair_capacity is not None
                        else trip.max_wheelchair_capacity
                    ),
                    last_event_sequence=max(trip.last_event_sequence, event.source_sequence),
                    version=trip.version + 1,
                    updated_at=now,
                )

            p_seqs[event.producer_id] = event.source_sequence
            self.trips[event.trip_id] = new_trip
            self.disruptions.append(event)
            audit_details = dict(audit.details)
            audit_details["multi_device_conflict"] = conflict_detected
            audit_details["server_revision"] = new_trip.version
            self.audit_log.append(replace(audit, details=audit_details))
            body = {
                "disruption_id": event.disruption_id,
                "processing_status": EventProcessingStatus.APPLIED.value,
                "server_revision": new_trip.version,
                "conflict_detected": conflict_detected,
            }
            self.idempotency[event.idempotency_key] = (
                request_hash,
                201,
                body,
                event.disruption_id,
            )
            return DisruptionPersistResult(
                disruption_id=event.disruption_id,
                processing_status=EventProcessingStatus.APPLIED,
                trip=new_trip,
                conflict_detected=conflict_detected,
                server_revision=new_trip.version,
                stored_response=body,
            )

    def list_disruptions(self) -> list[DisruptionEvent]:
        with self._lock:
            return list(self.disruptions)

    # ------------------------------------------------------------------
    # Recovery Plans & Safe Chunked Atomic Commit
    # ------------------------------------------------------------------
    def save_recovery_plan(
        self,
        plan: RecoveryPlan,
        *,
        audit: AuditRecord | None = None,
    ) -> None:
        with self._lock:
            self.plans[plan.plan_id] = plan
            self.plan_completed_bookings.setdefault(plan.plan_id, set())
            if audit is not None:
                self.audit_log.append(audit)

    def get_recovery_plan(self, plan_id: str) -> RecoveryPlan | None:
        with self._lock:
            return self.plans.get(plan_id)

    def list_recovery_plans(self, *, status: RecoveryPlanStatus | None = None) -> list[RecoveryPlan]:
        with self._lock:
            vals = self.plans.values()
            if status is not None:
                vals = [p for p in vals if p.status == status]
            return sorted(vals, key=lambda p: (p.created_at, p.plan_id), reverse=True)

    def get_plan_completed_booking_ids(self, plan_id: str) -> set[str]:
        with self._lock:
            return set(self.plan_completed_bookings.get(plan_id, set()))

    def commit_plan_chunk_atomic(self, request: ChunkCommitRequest) -> ChunkCommitResult:
        with self._lock:
            # 1. Durable idempotency replay check
            replay = self._check_idem(request.chunk_idempotency_key, request.request_hash)
            plan = self.plans.get(request.plan_id)
            if plan is None:
                raise NotFoundError(f"RecoveryPlan '{request.plan_id}' not found.")
            if replay is not None:
                return ChunkCommitResult(
                    chunk_index=request.chunk_index,
                    replayed=True,
                    plan=plan,
                    committed_booking_ids=tuple(replay["committed_booking_ids"]),
                    committed_allocation_ids=tuple(replay["committed_allocation_ids"]),
                    updated_trip_versions={t.trip_id: t.version for t in self.trips.values()},
                    audit_id=str(replay["audit_id"]),
                )

            # Optional fault injection to deterministically test partial multi-chunk failure
            if (
                self.fail_on_chunk_index is not None
                and request.chunk_index == self.fail_on_chunk_index
                and not self._fault_triggered
            ):
                self._fault_triggered = True
                raise VersionConflictError(
                    f"Simulated chunk failure on chunk {request.chunk_index} for recovery testing."
                )

            # 2. Validate plan version
            if plan.version != request.expected_plan_version:
                raise VersionConflictError(
                    f"Plan '{request.plan_id}' version mismatch "
                    f"(expected {request.expected_plan_version}, actual {plan.version})."
                )

            # 3. Aggregate seat/wheelchair deltas per trip_id (same discipline as DynamoDB!)
            seat_deltas: dict[str, int] = {}
            wc_deltas: dict[str, int] = {}
            for prop in request.proposals:
                if prop.from_trip_id and prop.from_trip_id != prop.to_trip_id:
                    booking = self.bookings.get(prop.booking_id)
                    if (
                        booking is not None
                        and booking.current_allocation_id is not None
                        and booking.current_trip_id == prop.from_trip_id
                    ):
                        old_alloc = self.allocations.get(booking.current_allocation_id)
                        if old_alloc and old_alloc.status == AllocationStatus.CONFIRMED:
                            seat_deltas[prop.from_trip_id] = seat_deltas.get(prop.from_trip_id, 0) - old_alloc.party_size
                            wc_deltas[prop.from_trip_id] = wc_deltas.get(prop.from_trip_id, 0) - old_alloc.wheelchair_count
                seat_deltas[prop.to_trip_id] = seat_deltas.get(prop.to_trip_id, 0) + prop.party_size
                wc_deltas[prop.to_trip_id] = wc_deltas.get(prop.to_trip_id, 0) + prop.wheelchair_count

            # 4. Validate ALL trips & bookings BEFORE applying ANY mutation (atomic check phase)
            target_trip_ids = {p.to_trip_id for p in request.proposals}
            for tid, expected_ver in request.expected_trip_versions.items():
                trip = self.trips.get(tid)
                if trip is None:
                    raise NotFoundError(f"Trip '{tid}' not found.")
                if trip.version != expected_ver:
                    raise VersionConflictError(
                        f"Trip '{tid}' version changed (expected {expected_ver}, actual {trip.version})."
                    )
                if tid in target_trip_ids and not trip.status.is_bookable:
                    raise InvalidStateTransitionError(
                        f"Cannot allocate to unavailable/cancelled trip '{tid}' ({trip.status.value})."
                    )
                new_seats = trip.reserved_seats + seat_deltas.get(tid, 0)
                new_wc = trip.reserved_wheelchair + wc_deltas.get(tid, 0)
                if new_seats < 0 or new_wc < 0:
                    raise InvalidStateTransitionError(
                        f"Trip '{tid}' release would result in negative reserved count."
                    )
                if tid in target_trip_ids and new_seats > trip.effective_seat_capacity:
                    raise CapacityExceededError(
                        f"Trip '{tid}' would overbook seats ({new_seats}/{trip.effective_seat_capacity})."
                    )
                if tid in target_trip_ids and new_wc > trip.effective_wheelchair_capacity:
                    raise CapacityExceededError(
                        f"Trip '{tid}' would overbook wheelchair bays ({new_wc}/{trip.effective_wheelchair_capacity})."
                    )

            for prop in request.proposals:
                booking = self.bookings.get(prop.booking_id)
                if booking is None:
                    raise NotFoundError(f"Booking '{prop.booking_id}' not found.")
                expected_bv = request.expected_booking_versions.get(prop.booking_id)
                if expected_bv is not None and booking.version != expected_bv:
                    raise VersionConflictError(
                        f"Booking '{prop.booking_id}' version mismatch "
                        f"(expected {expected_bv}, actual {booking.version})."
                    )

            # 5. Apply ALL mutations atomically (already holding self._lock)
            updated_trip_versions: dict[str, int] = {}
            for tid in sorted(request.expected_trip_versions):
                trip = self.trips[tid]
                new_trip = replace(
                    trip,
                    reserved_seats=trip.reserved_seats + seat_deltas.get(tid, 0),
                    reserved_wheelchair=trip.reserved_wheelchair + wc_deltas.get(tid, 0),
                    version=trip.version + 1,
                    updated_at=request.now,
                )
                self.trips[tid] = new_trip
                updated_trip_versions[tid] = new_trip.version

            new_alloc_ids: list[str] = []
            new_booking_ids: list[str] = []
            for prop in request.proposals:
                booking = self.bookings[prop.booking_id]
                if booking.current_allocation_id:
                    old_a = self.allocations.get(booking.current_allocation_id)
                    if old_a and old_a.status == AllocationStatus.CONFIRMED:
                        self.allocations[old_a.allocation_id] = replace(
                            old_a, status=AllocationStatus.SUPERSEDED
                        )
                aid = f"al-{uuid.uuid4().hex[:12]}"
                new_alloc = Allocation(
                    allocation_id=aid,
                    booking_id=prop.booking_id,
                    trip_id=prop.to_trip_id,
                    origin_stop_id=prop.origin_stop_id,
                    destination_stop_id=prop.destination_stop_id,
                    origin_seq=prop.origin_seq,
                    dest_seq=prop.dest_seq,
                    party_size=prop.party_size,
                    wheelchair_count=prop.wheelchair_count,
                    status=AllocationStatus.CONFIRMED,
                    plan_id=request.plan_id,
                    reason_code=prop.reason_code,
                    data_origin=request.data_origin,
                    created_at=request.now,
                )
                self.allocations[aid] = new_alloc
                self.bookings[prop.booking_id] = replace(
                    booking,
                    allocation_status=AllocationStatus.CONFIRMED,
                    current_trip_id=prop.to_trip_id,
                    current_allocation_id=aid,
                    version=booking.version + 1,
                    updated_at=request.now,
                )
                new_alloc_ids.append(aid)
                new_booking_ids.append(prop.booking_id)

            completed = self.plan_completed_bookings.setdefault(request.plan_id, set())
            completed.update(new_booking_ids)
            all_committed_allocs = tuple(plan.committed_allocation_ids) + tuple(new_alloc_ids)
            new_status = (
                RecoveryPlanStatus.COMMITTED
                if len(completed) >= len(plan.proposals)
                else RecoveryPlanStatus.PARTIALLY_COMMITTED
            )
            updated_plan = replace(
                plan,
                status=new_status,
                approved_by=request.actor_id,
                committed_allocation_ids=all_committed_allocs,
                version=plan.version + 1,
                updated_at=request.now,
            )
            self.plans[request.plan_id] = updated_plan

            audit_id = f"aud-{uuid.uuid4().hex[:12]}"
            self.audit_log.append(
                AuditRecord(
                    audit_id=audit_id,
                    action=AuditAction.ALLOCATION_COMMITTED,
                    actor_id=request.actor_id,
                    actor_role=request.actor_role,
                    entity_type="PLAN",
                    entity_id=request.plan_id,
                    summary=(
                        f"Committed chunk {request.chunk_index} ({len(new_booking_ids)} allocations); "
                        f"plan status={new_status.value}."
                    ),
                    correlation_id=request.correlation_id,
                    idempotency_key=request.chunk_idempotency_key,
                    data_origin=request.data_origin,
                    details={
                        "chunk_index": request.chunk_index,
                        "committed_booking_ids": new_booking_ids,
                        "operator_note": request.operator_note,
                    },
                    recorded_at=request.now,
                )
            )
            self.idempotency[request.chunk_idempotency_key] = (
                request.request_hash,
                200,
                {
                    "committed_booking_ids": new_booking_ids,
                    "committed_allocation_ids": new_alloc_ids,
                    "audit_id": audit_id,
                },
                request.plan_id,
            )
            return ChunkCommitResult(
                chunk_index=request.chunk_index,
                replayed=False,
                plan=updated_plan,
                committed_booking_ids=tuple(new_booking_ids),
                committed_allocation_ids=tuple(new_alloc_ids),
                updated_trip_versions=updated_trip_versions,
                audit_id=audit_id,
            )

    def reject_recovery_plan(
        self,
        *,
        plan_id: str,
        actor_id: str,
        reason: str,
        audit: AuditRecord,
        now: datetime,
    ) -> RecoveryPlan:
        with self._lock:
            plan = self.plans.get(plan_id)
            if plan is None:
                raise NotFoundError(f"RecoveryPlan '{plan_id}' not found.")
            if plan.status in {RecoveryPlanStatus.COMMITTED, RecoveryPlanStatus.PARTIALLY_COMMITTED}:
                raise InvalidStateTransitionError(
                    f"Cannot reject plan '{plan_id}' in status {plan.status.value}."
                )
            updated = replace(
                plan,
                status=RecoveryPlanStatus.REJECTED,
                approved_by=actor_id,
                version=plan.version + 1,
                updated_at=now,
            )
            self.plans[plan_id] = updated
            self.audit_log.append(audit)
            return updated

    # ------------------------------------------------------------------
    # Audit Log (Append-Only)
    # ------------------------------------------------------------------
    def append_audit_record(self, record: AuditRecord) -> None:
        with self._lock:
            self.audit_log.append(record)

    def list_audit_records(
        self,
        *,
        date_prefix: str | None = None,
        entity_type: str | None = None,
        entity_id: str | None = None,
        data_origin: DataOrigin | None = None,
        limit: int = 100,
    ) -> list[AuditRecord]:
        with self._lock:
            out: list[AuditRecord] = []
            for r in reversed(self.audit_log):
                if date_prefix and not r.recorded_at.date().isoformat().startswith(date_prefix):
                    continue
                if entity_type and r.entity_type != entity_type:
                    continue
                if entity_id and r.entity_id != entity_id:
                    continue
                if data_origin and r.data_origin != data_origin:
                    continue
                out.append(r)
                if len(out) >= limit:
                    break
            return out
