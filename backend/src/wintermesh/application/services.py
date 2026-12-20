"""WinterMesh X application services (pure Python, zero boto3 imports).

Handles:
  - Transport network management & vehicle/trip registration
  - Passenger request & active allocation management
  - Idempotent disruption ingestion & multi-device driver updates
  - Recovery plan generation (pure) & safe chunked transactional commit
  - Offline driver batch synchronization with per-item acknowledgements
  - Audit event retrieval & live dashboard metrics
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import asdict, replace
from datetime import datetime, timezone
from typing import Any, Callable

from wintermesh.application.auth import ActorContext, ActorRole, require_role
from wintermesh.application.ports import (
    BookingPersistResult,
    ChunkCommitRequest,
    DisruptionPersistResult,
    NotFoundError,
    PlanCommitSummary,
    RepositoryPort,
    VersionConflictError,
)
from wintermesh.domain.enums import (
    AllocationStatus,
    AuditAction,
    DataOrigin,
    DisruptionType,
    EventProcessingStatus,
    PriorityTier,
    RecoveryPlanStatus,
    TripStatus,
)
from wintermesh.domain.errors import (
    CapacityExceededError,
    IdempotencyConflictError,
    IncompatibleTripError,
    InvalidStateTransitionError,
)
from wintermesh.domain.events import (
    DisruptionEvent,
    DriverSyncEnvelope,
    DriverSyncItemResult,
)
from wintermesh.domain.network import Route, Stop, Trip, Vehicle
from wintermesh.domain.passenger import Allocation, PassengerBooking
from wintermesh.domain.recovery import AuditRecord, RecoveryPlan
from wintermesh.optimizer.feasibility import check_trip_feasibility
from wintermesh.optimizer.recovery import generate_recovery_plan
from wintermesh.simulation.generator import (
    DEFAULT_BASE_TIME,
    SimulationConfig,
    SimulationScenario,
    generate_simulation_scenario,
)

DEFAULT_MAX_ALLOCATIONS_PER_CHUNK = 20


def canonical_request_hash(payload: Any) -> str:
    """Deterministic SHA-256 hex digest for idempotency payload fingerprint validation."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


class WinterMeshService:
    """Cohesive application service façade coordinating domain, optimizer, and persistence."""

    def __init__(
        self,
        repo: RepositoryPort,
        *,
        clock: Callable[[], datetime] = _utc_now,
        require_operator_approval: bool = True,
        allow_simulated_data: bool = True,
        max_allocations_per_chunk: int = DEFAULT_MAX_ALLOCATIONS_PER_CHUNK,
        max_stale_seconds: int = 900,
    ) -> None:
        self.repo = repo
        self.clock = clock
        self.require_operator_approval = require_operator_approval
        self.allow_simulated_data = allow_simulated_data
        self.max_allocations_per_chunk = max(1, min(25, max_allocations_per_chunk))
        self.max_stale_seconds = max_stale_seconds

    # ------------------------------------------------------------------
    # Network Management
    # ------------------------------------------------------------------
    def register_stop(self, actor: ActorContext, stop: Stop) -> Stop:
        require_role(actor, {ActorRole.OPERATOR, ActorRole.SIMULATOR})
        self.repo.upsert_stop(stop)
        return stop

    def register_route(self, actor: ActorContext, route: Route) -> Route:
        require_role(actor, {ActorRole.OPERATOR, ActorRole.SIMULATOR})
        self.repo.upsert_route(route)
        return route

    def register_vehicle(self, actor: ActorContext, vehicle: Vehicle) -> Vehicle:
        require_role(actor, {ActorRole.OPERATOR, ActorRole.SIMULATOR})
        self.repo.upsert_vehicle(vehicle)
        return vehicle

    def register_trip(self, actor: ActorContext, trip: Trip) -> Trip:
        require_role(actor, {ActorRole.OPERATOR, ActorRole.SIMULATOR})
        self.repo.register_trip(trip)
        return trip

    def get_network_snapshot(
        self,
        *,
        data_origin: DataOrigin | None = None,
        status: TripStatus | None = None,
    ) -> dict[str, Any]:
        stops = [s for s in self.repo.list_stops() if data_origin is None or s.data_origin == data_origin]
        routes = [r for r in self.repo.list_routes() if data_origin is None or r.data_origin == data_origin]
        vehicles = [v for v in self.repo.list_vehicles() if data_origin is None or v.data_origin == data_origin]
        trips = [
            t for t in self.repo.list_trips()
            if (data_origin is None or t.data_origin == data_origin)
            and (status is None or t.status == status)
        ]
        bookings = [b for b in self.repo.list_bookings() if data_origin is None or b.data_origin == data_origin]
        return {
            "stops": stops,
            "routes": routes,
            "vehicles": vehicles,
            "trips": trips,
            "booking_count": len(bookings),
            "origin_counts": {
                "SIMULATED": sum(1 for t in self.repo.list_trips() if t.data_origin == DataOrigin.SIMULATED),
                "LIVE_REPORTED": sum(1 for t in self.repo.list_trips() if t.data_origin == DataOrigin.LIVE_REPORTED),
            },
        }

    @staticmethod
    def _prefix_scenario_ids(scenario: SimulationScenario, wave_id: str) -> SimulationScenario:
        """Scope trip/vehicle/booking/allocation IDs to a wave so refreshes never
        overwrite active records or require `dynamodb:DeleteItem`."""
        prefix = f"SIM-{wave_id}-"

        def _vid(old: str) -> str:
            return f"{prefix}{old.removeprefix('SIM-')}"

        def _tid(old: str) -> str:
            return f"{prefix}{old.removeprefix('SIM-')}"

        def _bid(old: str) -> str:
            return f"{prefix}{old.removeprefix('SIM-')}"

        def _aid(old: str) -> str:
            return f"{prefix}{old.removeprefix('SIM-')}"

        vehicles = {
            _vid(vid): replace(v, vehicle_id=_vid(vid))
            for vid, v in scenario.vehicles.items()
        }
        trips = {
            _tid(tid): replace(t, trip_id=_tid(tid), vehicle_id=_vid(t.vehicle_id))
            for tid, t in scenario.trips.items()
        }
        allocations = tuple(
            replace(
                a,
                allocation_id=_aid(a.allocation_id),
                booking_id=_bid(a.booking_id),
                trip_id=_tid(a.trip_id),
            )
            for a in scenario.initial_allocations
        )
        bookings = {
            _bid(bid): replace(
                b,
                booking_id=_bid(bid),
                passenger_ref=f"{prefix}{b.passenger_ref.removeprefix('SIM-')}",
                current_trip_id=_tid(b.current_trip_id) if b.current_trip_id else None,
                current_allocation_id=_aid(b.current_allocation_id) if b.current_allocation_id else None,
            )
            for bid, b in scenario.bookings.items()
        }
        return replace(
            scenario,
            vehicles=vehicles,
            trips=trips,
            bookings=bookings,
            initial_allocations=allocations,
        )

    def seed_simulated_scenario(
        self,
        actor: ActorContext,
        *,
        config: SimulationConfig | None = None,
        correlation_id: str | None = None,
        anchor_to_clock: bool = True,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        require_role(actor, {ActorRole.OPERATOR, ActorRole.SIMULATOR})
        if not self.allow_simulated_data:
            raise InvalidStateTransitionError("Simulated data seeding is disabled in this environment.")

        now = self.clock()
        corr = correlation_id or _new_id("corr")
        base_cfg = config or SimulationConfig(num_stops=12, num_vehicles=16, num_bookings=80)
        if anchor_to_clock and base_cfg.base_time == DEFAULT_BASE_TIME:
            effective_cfg = replace(base_cfg, base_time=now.replace(second=0, microsecond=0))
        else:
            effective_cfg = base_cfg

        scenario = generate_simulation_scenario(effective_cfg)
        existing_sim_trips = [
            t for t in self.repo.list_trips() if t.data_origin == DataOrigin.SIMULATED
        ]
        existing_trip_by_id = {t.trip_id: t for t in existing_sim_trips}

        wave_id: str | None = None
        refreshed = False

        if existing_sim_trips:
            expected_trip_count = len(scenario.trips)
            if not force_refresh:
                # 1. Check recent SIMULATED NETWORK_SEEDED audit records for an active future wave
                #    matching this exact preset footprint.
                recent_audits = self.repo.list_audit_records(
                    data_origin=DataOrigin.SIMULATED,
                    limit=500,
                )
                for aud in recent_audits:
                    if aud.action != AuditAction.NETWORK_SEEDED:
                        continue
                    det = aud.details or {}
                    if (
                        det.get("seed") == effective_cfg.seed
                        and det.get("num_stops") == effective_cfg.num_stops
                        and det.get("num_vehicles") == effective_cfg.num_vehicles
                        and det.get("num_bookings") == effective_cfg.num_bookings
                    ):
                        prev_wave = det.get("wave_id")
                        wave_prefix = f"SIM-{prev_wave}-TRIP-" if prev_wave else "SIM-TRIP-"
                        matching_trips = [
                            t for t in existing_sim_trips if t.trip_id.startswith(wave_prefix)
                        ]
                        if len(matching_trips) >= expected_trip_count and all(
                            t.stop_times[0].effective_departure >= now for t in matching_trips
                        ):
                            return {
                                "seed": effective_cfg.seed,
                                "data_origin": DataOrigin.SIMULATED.value,
                                "base_time": det.get("base_time", effective_cfg.base_time.isoformat()),
                                "wave_id": prev_wave,
                                "already_seeded": True,
                                "refreshed": False,
                                "stops": effective_cfg.num_stops,
                                "routes": effective_cfg.num_routes,
                                "vehicles": effective_cfg.num_vehicles,
                                "trips": len(matching_trips),
                                "bookings": effective_cfg.num_bookings,
                                "message": (
                                    "Active future-dated simulated wave already exists; skipped overwrite "
                                    "to preserve seat accounting integrity (INV-09)."
                                ),
                            }

                # 2. Legacy fallback (tables seeded without audit metadata): avoid overwriting
                #    canonical SIM-TRIP-* items that are still scheduled in the future.
                canonical_ids = set(scenario.trips.keys())
                if canonical_ids.issubset(existing_trip_by_id.keys()):
                    canonical_trips = [existing_trip_by_id[tid] for tid in canonical_ids]
                    if all(t.stop_times[0].effective_departure >= now for t in canonical_trips):
                        return {
                            "seed": effective_cfg.seed,
                            "data_origin": DataOrigin.SIMULATED.value,
                            "base_time": min(
                                t.stop_times[0].scheduled_departure for t in canonical_trips
                            ).isoformat(),
                            "wave_id": None,
                            "already_seeded": True,
                            "refreshed": False,
                            "stops": len(scenario.stops),
                            "routes": len(scenario.routes),
                            "vehicles": len(scenario.vehicles),
                            "trips": len(canonical_trips),
                            "bookings": len(scenario.bookings),
                            "message": (
                                "Active future-dated simulated wave already exists; skipped overwrite "
                                "to preserve seat accounting integrity (INV-09)."
                            ),
                        }

            # Existing simulated data is expired, from a different preset, or force_refresh=True.
            # Mint a fresh wave ID so we never overwrite active records or require DeleteItem.
            wave_id = f"W{now.strftime('%Y%m%d%H%M%S')}"
            if any(t.trip_id.startswith(f"SIM-{wave_id}-") for t in existing_sim_trips):
                wave_id = f"{wave_id}-{uuid.uuid4().hex[:4]}"
            scenario = self._prefix_scenario_ids(scenario, wave_id)
            refreshed = True

        for s in scenario.stops.values():
            self.repo.upsert_stop(s)
        for r in scenario.routes.values():
            self.repo.upsert_route(r)
        for v in scenario.vehicles.values():
            self.repo.upsert_vehicle(v)
        for t in scenario.trips.values():
            # Register empty base first so booking reservations maintain INV-09 atomically
            empty_t = Trip(
                trip_id=t.trip_id,
                route_id=t.route_id,
                vehicle_id=t.vehicle_id,
                stop_times=t.stop_times,
                max_seat_capacity=t.max_seat_capacity,
                effective_seat_capacity=t.effective_seat_capacity,
                reserved_seats=0,
                max_wheelchair_capacity=t.max_wheelchair_capacity,
                effective_wheelchair_capacity=t.effective_wheelchair_capacity,
                reserved_wheelchair=0,
                vehicle_features=t.vehicle_features,
                status=t.status,
                delay_seconds=t.delay_seconds,
                weather_risk=t.weather_risk,
                connectivity_state=t.connectivity_state,
                data_origin=DataOrigin.SIMULATED,
                updated_at=now,
            )
            self.repo.register_trip(empty_t)

        alloc_by_booking = {a.booking_id: a for a in scenario.initial_allocations}
        for b in scenario.bookings.values():
            alloc = alloc_by_booking.get(b.booking_id)
            target_tid = alloc.trip_id if alloc else None
            trip_ver = self.repo.get_trip(target_tid).version if (target_tid and self.repo.get_trip(target_tid)) else None
            audit = AuditRecord(
                audit_id=_new_id("aud"),
                action=AuditAction.BOOKING_CREATED,
                actor_id=actor.actor_id,
                actor_role=actor.role.value,
                entity_type="BOOKING",
                entity_id=b.booking_id,
                summary=f"Seeded simulated booking {b.booking_id}.",
                correlation_id=corr,
                data_origin=DataOrigin.SIMULATED,
                recorded_at=now,
            )
            try:
                self.repo.create_booking_atomic(
                    booking=b,
                    trip_id=target_tid,
                    allocation=alloc,
                    expected_trip_version=trip_ver,
                    idempotency_key=f"seed-bk:{effective_cfg.seed}:{wave_id or 'base'}:{b.booking_id}",
                    request_hash=canonical_request_hash({"booking_id": b.booking_id, "trip_id": target_tid}),
                    audit=audit,
                    now=now,
                )
            except (IdempotencyConflictError, CapacityExceededError):
                pass

        self.repo.append_audit_record(
            AuditRecord(
                audit_id=_new_id("aud"),
                action=AuditAction.NETWORK_SEEDED,
                actor_id=actor.actor_id,
                actor_role=actor.role.value,
                entity_type="NETWORK",
                entity_id=f"sim-seed-{effective_cfg.seed}" + (f"-{wave_id}" if wave_id else ""),
                summary=(
                    f"Seeded SIMULATED network: {len(scenario.stops)} stops, "
                    f"{len(scenario.vehicles)} vehicles, {len(scenario.trips)} trips, "
                    f"{len(scenario.bookings)} bookings"
                    f"{f' (wave {wave_id})' if wave_id else ''}."
                ),
                correlation_id=corr,
                data_origin=DataOrigin.SIMULATED,
                details={
                    "seed": effective_cfg.seed,
                    "num_stops": effective_cfg.num_stops,
                    "num_vehicles": effective_cfg.num_vehicles,
                    "num_bookings": effective_cfg.num_bookings,
                    "base_time": effective_cfg.base_time.isoformat(),
                    "wave_id": wave_id,
                    "refreshed": refreshed,
                },
                recorded_at=now,
            )
        )
        return {
            "seed": effective_cfg.seed,
            "data_origin": DataOrigin.SIMULATED.value,
            "base_time": effective_cfg.base_time.isoformat(),
            "wave_id": wave_id,
            "already_seeded": False,
            "refreshed": refreshed,
            "stops": len(scenario.stops),
            "routes": len(scenario.routes),
            "vehicles": len(scenario.vehicles),
            "trips": len(scenario.trips),
            "bookings": len(scenario.bookings),
        }

    # ------------------------------------------------------------------
    # Passenger Requests & Active Allocations
    # ------------------------------------------------------------------
    def create_booking(
        self,
        actor: ActorContext,
        *,
        booking: PassengerBooking,
        preferred_trip_id: str | None,
        idempotency_key: str,
        correlation_id: str | None = None,
    ) -> BookingPersistResult:
        require_role(actor, {ActorRole.OPERATOR, ActorRole.SIMULATOR})
        now = self.clock()
        corr = correlation_id or _new_id("corr")
        req_hash = canonical_request_hash(
            {
                "booking_id": booking.booking_id,
                "passenger_ref": booking.passenger_ref,
                "origin_stop_id": booking.origin_stop_id,
                "destination_stop_id": booking.destination_stop_id,
                "preferred_trip_id": preferred_trip_id,
                "party_size": booking.party_size,
                "wheelchair_count": booking.wheelchair_count,
                "required_features": sorted(f.value for f in booking.required_features),
                "priority_tier": booking.priority_tier.value,
                "earliest_departure": booking.earliest_departure.isoformat(),
                "max_wait_minutes": booking.max_wait_minutes,
                "data_origin": booking.data_origin.value,
            }
        )

        allocation: Allocation | None = None
        expected_trip_ver: int | None = None
        if preferred_trip_id is not None:
            trip = self.repo.get_trip(preferred_trip_id)
            if trip is None:
                raise NotFoundError(f"Trip '{preferred_trip_id}' not found.")
            if not trip.status.is_bookable:
                raise InvalidStateTransitionError(
                    f"Trip '{preferred_trip_id}' is {trip.status.value} and cannot accept reservations."
                )
            feas = check_trip_feasibility(booking, trip, now=now)
            if not feas.is_feasible:
                if feas.reason_code and "CAPACITY" in feas.reason_code.value:
                    raise CapacityExceededError(feas.detail, details={"trip_id": preferred_trip_id})
                raise IncompatibleTripError(feas.detail, details={"trip_id": preferred_trip_id})
            assert feas.origin_stop is not None and feas.dest_stop is not None
            expected_trip_ver = trip.version
            alloc_id = _new_id("al")
            allocation = Allocation(
                allocation_id=alloc_id,
                booking_id=booking.booking_id,
                trip_id=trip.trip_id,
                origin_stop_id=booking.origin_stop_id,
                destination_stop_id=booking.destination_stop_id,
                origin_seq=feas.origin_stop.sequence,
                dest_seq=feas.dest_stop.sequence,
                party_size=booking.party_size,
                wheelchair_count=booking.wheelchair_count,
                status=AllocationStatus.CONFIRMED,
                data_origin=booking.data_origin,
                created_at=now,
            )
            booking = PassengerBooking(
                booking_id=booking.booking_id,
                passenger_ref=booking.passenger_ref,
                origin_stop_id=booking.origin_stop_id,
                destination_stop_id=booking.destination_stop_id,
                earliest_departure=booking.earliest_departure,
                max_wait_minutes=booking.max_wait_minutes,
                party_size=booking.party_size,
                wheelchair_count=booking.wheelchair_count,
                required_features=booking.required_features,
                priority_tier=booking.priority_tier,
                preferred_route_id=booking.preferred_route_id or trip.route_id,
                allocation_status=AllocationStatus.CONFIRMED,
                current_trip_id=trip.trip_id,
                current_allocation_id=alloc_id,
                version=1,
                data_origin=booking.data_origin,
                updated_at=now,
            )

        audit = AuditRecord(
            audit_id=_new_id("aud"),
            action=AuditAction.BOOKING_CREATED,
            actor_id=actor.actor_id,
            actor_role=actor.role.value,
            entity_type="BOOKING",
            entity_id=booking.booking_id,
            summary=(
                f"Created booking {booking.booking_id} on {preferred_trip_id}"
                if preferred_trip_id
                else f"Created unassigned booking {booking.booking_id}"
            ),
            correlation_id=corr,
            idempotency_key=idempotency_key,
            data_origin=booking.data_origin,
            recorded_at=now,
        )
        return self.repo.create_booking_atomic(
            booking=booking,
            trip_id=preferred_trip_id,
            allocation=allocation,
            expected_trip_version=expected_trip_ver,
            idempotency_key=idempotency_key,
            request_hash=req_hash,
            audit=audit,
            now=now,
        )

    def release_booking_allocation(
        self,
        actor: ActorContext,
        *,
        booking_id: str,
        idempotency_key: str,
        correlation_id: str | None = None,
    ) -> tuple[PassengerBooking, bool]:
        require_role(actor, {ActorRole.OPERATOR})
        now = self.clock()
        corr = correlation_id or _new_id("corr")
        req_hash = canonical_request_hash({"action": "release", "booking_id": booking_id})
        audit = AuditRecord(
            audit_id=_new_id("aud"),
            action=AuditAction.ALLOCATION_RELEASED,
            actor_id=actor.actor_id,
            actor_role=actor.role.value,
            entity_type="BOOKING",
            entity_id=booking_id,
            summary=f"Released active allocation for booking {booking_id}.",
            correlation_id=corr,
            idempotency_key=idempotency_key,
            data_origin=DataOrigin.LIVE_REPORTED,
            recorded_at=now,
        )
        return self.repo.release_allocation_atomic(
            booking_id=booking_id,
            idempotency_key=idempotency_key,
            request_hash=req_hash,
            audit=audit,
            now=now,
        )

    # ------------------------------------------------------------------
    # Disruptions, Driver Updates & Replanning
    # ------------------------------------------------------------------
    def ingest_disruption(
        self,
        actor: ActorContext,
        *,
        event: DisruptionEvent,
        expected_trip_version: int | None = None,
        auto_replan: bool = True,
        correlation_id: str | None = None,
    ) -> tuple[DisruptionPersistResult, RecoveryPlan | None]:
        require_role(actor, {ActorRole.OPERATOR, ActorRole.DRIVER, ActorRole.SIMULATOR})
        now = self.clock()
        corr = correlation_id or _new_id("corr")
        req_hash = canonical_request_hash(
            {
                "event_type": event.event_type.value,
                "trip_id": event.trip_id,
                "vehicle_id": event.vehicle_id,
                "producer_id": event.producer_id,
                "source_sequence": event.source_sequence,
                "delay_seconds": event.delay_seconds,
                "new_seat_capacity": event.new_seat_capacity,
                "new_wheelchair_capacity": event.new_wheelchair_capacity,
                "occurred_at": event.occurred_at.isoformat(),
                "reason": event.reason,
                "data_origin": event.data_origin.value,
            }
        )
        audit = AuditRecord(
            audit_id=_new_id("aud"),
            action=AuditAction.DISRUPTION_APPLIED,
            actor_id=actor.actor_id,
            actor_role=actor.role.value,
            entity_type="TRIP",
            entity_id=event.trip_id,
            summary=f"{event.event_type.value} on {event.trip_id} (producer={event.producer_id}, seq={event.source_sequence})",
            correlation_id=corr,
            idempotency_key=event.idempotency_key,
            data_origin=event.data_origin,
            details={"disruption_id": event.disruption_id, "reason": event.reason},
            recorded_at=now,
        )
        result = self.repo.apply_disruption_atomic(
            event=event,
            request_hash=req_hash,
            expected_trip_version=expected_trip_version,
            audit=audit,
            now=now,
            max_stale_seconds=self.max_stale_seconds,
        )

        plan: RecoveryPlan | None = None
        if (
            auto_replan
            and result.processing_status == EventProcessingStatus.APPLIED
            and result.trip is not None
        ):
            plan = self.generate_plan_from_current_state(
                actor,
                disruption_id=event.disruption_id,
                data_origin=event.data_origin,
                correlation_id=corr,
            )
        return result, plan

    def generate_plan_from_current_state(
        self,
        actor: ActorContext,
        *,
        disruption_id: str | None = None,
        data_origin: DataOrigin = DataOrigin.LIVE_REPORTED,
        correlation_id: str | None = None,
        time_budget_ms: float | None = 5000.0,
    ) -> RecoveryPlan:
        require_role(actor, {ActorRole.OPERATOR, ActorRole.DRIVER, ActorRole.SIMULATOR})
        now = self.clock()
        corr = correlation_id or _new_id("corr")

        trips = {t.trip_id: t for t in self.repo.list_trips()}
        bookings = {b.booking_id: b for b in self.repo.list_bookings()}
        allocations = self.repo.list_allocations()
        snapshot_ver = sum(t.version for t in trips.values()) or 1

        outcome = generate_recovery_plan(
            plan_id=_new_id("plan"),
            trips=trips,
            bookings=bookings,
            allocations=allocations,
            events=[],  # Current repo state already reflects applied disruptions!
            now=now,
            network_snapshot_version=snapshot_ver,
            time_budget_ms=time_budget_ms,
            include_unassigned_bookings=True,
            data_origin=data_origin,
        )
        plan = outcome.plan
        if disruption_id is not None:
            # Attach originating disruption_id cleanly
            plan = RecoveryPlan(
                plan_id=plan.plan_id,
                disruption_id=disruption_id,
                proposals=plan.proposals,
                unassigned=plan.unassigned,
                objective_score=plan.objective_score,
                weights=plan.weights,
                trip_versions_snapshot=plan.trip_versions_snapshot,
                status=plan.status,
                requires_operator_approval=self.require_operator_approval,
                preserved_allocation_ids=plan.preserved_allocation_ids,
                network_snapshot_version=plan.network_snapshot_version,
                affected_passenger_count=plan.affected_passenger_count,
                reassigned_count=plan.reassigned_count,
                total_delay_minutes=plan.total_delay_minutes,
                capacity_utilization=plan.capacity_utilization,
                execution_time_ms=plan.execution_time_ms,
                optimization_method=plan.optimization_method,
                is_globally_optimal=plan.is_globally_optimal,
                is_feasible=plan.is_feasible,
                validation_errors=plan.validation_errors,
                time_budget_exceeded=plan.time_budget_exceeded,
                data_origin=plan.data_origin,
                created_at=plan.created_at,
                updated_at=plan.updated_at,
            )

        audit = AuditRecord(
            audit_id=_new_id("aud"),
            action=AuditAction.PLAN_GENERATED,
            actor_id=actor.actor_id,
            actor_role=actor.role.value,
            entity_type="PLAN",
            entity_id=plan.plan_id,
            summary=(
                f"Generated plan {plan.plan_id}: {plan.fulfilled_count} proposed, "
                f"{plan.unassigned_count} unassigned ({plan.optimization_method.value})."
            ),
            correlation_id=corr,
            data_origin=data_origin,
            details={
                "disruption_id": disruption_id,
                "is_globally_optimal": plan.is_globally_optimal,
                "is_feasible": plan.is_feasible,
            },
            recorded_at=now,
        )
        self.repo.save_recovery_plan(plan, audit=audit)
        return plan

    def commit_plan(
        self,
        actor: ActorContext,
        *,
        plan_id: str,
        operator_note: str = "",
        correlation_id: str | None = None,
    ) -> PlanCommitSummary:
        """Commit a RecoveryPlan in safe bounded atomic chunks.

        IMPORTANT:
          - Never reuses stale snapshot versions across successful chunks.
          - Revalidates fresh trip and booking versions immediately before each chunk.
          - Persists chunk progress atomically with each chunk.
          - Never claims multi-chunk plans are globally atomic.
          - Safe to retry: already-committed booking IDs are skipped automatically.
        """
        require_role(actor, {ActorRole.OPERATOR})
        plan = self.repo.get_recovery_plan(plan_id)
        if plan is None:
            raise NotFoundError(f"RecoveryPlan '{plan_id}' not found.")
        if plan.status == RecoveryPlanStatus.REJECTED:
            raise InvalidStateTransitionError(f"RecoveryPlan '{plan_id}' was rejected and cannot be committed.")
        if not plan.is_feasible:
            raise InvalidStateTransitionError(
                f"RecoveryPlan '{plan_id}' failed feasibility validation: {'; '.join(plan.validation_errors)}"
            )

        completed_ids = self.repo.get_plan_completed_booking_ids(plan_id)
        pending_proposals = [p for p in plan.proposals if p.booking_id not in completed_ids]

        if not pending_proposals:
            return PlanCommitSummary(
                plan_id=plan_id,
                status=RecoveryPlanStatus.COMMITTED,
                is_globally_atomic=(len(plan.proposals) <= self.max_allocations_per_chunk),
                total_chunks=max(1, (len(plan.proposals) + self.max_allocations_per_chunk - 1) // self.max_allocations_per_chunk),
                chunks_committed=0,
                committed_booking_ids=tuple(sorted(completed_ids)),
                pending_booking_ids=(),
            )

        chunks = [
            pending_proposals[i : i + self.max_allocations_per_chunk]
            for i in range(0, len(pending_proposals), self.max_allocations_per_chunk)
        ]
        is_globally_atomic = len(chunks) == 1 and len(completed_ids) == 0
        corr = correlation_id or _new_id("corr")
        chunks_done = 0
        audit_ids: list[str] = []

        for idx, chunk in enumerate(chunks):
            now = self.clock()
            # ALWAYS read fresh current plan/trip/booking versions before EACH chunk!
            fresh_plan = self.repo.get_recovery_plan(plan_id)
            assert fresh_plan is not None
            trip_ids = {p.to_trip_id for p in chunk} | {
                p.from_trip_id for p in chunk if p.from_trip_id is not None
            }
            fresh_trip_versions: dict[str, int] = {}
            for tid in sorted(trip_ids):
                t = self.repo.get_trip(tid)
                if t is None:
                    raise NotFoundError(f"Trip '{tid}' disappeared before commit.")
                fresh_trip_versions[tid] = t.version

            fresh_booking_versions: dict[str, int] = {}
            for p in chunk:
                b = self.repo.get_booking(p.booking_id)
                if b is None:
                    raise NotFoundError(f"Booking '{p.booking_id}' disappeared before commit.")
                fresh_booking_versions[p.booking_id] = b.version

            chunk_key = f"plan-commit:{plan_id}:chunk:{'-'.join(sorted(p.booking_id for p in chunk))}"
            chunk_key_digest = f"plan-commit:{plan_id}:{hashlib.sha256(chunk_key.encode()).hexdigest()[:16]}"
            req_hash = canonical_request_hash(
                {
                    "plan_id": plan_id,
                    "booking_ids": sorted(p.booking_id for p in chunk),
                    "to_trips": {p.booking_id: p.to_trip_id for p in chunk},
                }
            )
            req = ChunkCommitRequest(
                plan_id=plan_id,
                chunk_index=idx,
                chunk_idempotency_key=chunk_key_digest,
                request_hash=req_hash,
                proposals=tuple(chunk),
                expected_plan_version=fresh_plan.version,
                expected_trip_versions=fresh_trip_versions,
                expected_booking_versions=fresh_booking_versions,
                actor_id=actor.actor_id,
                actor_role=actor.role.value,
                correlation_id=corr,
                now=now,
                is_final_chunk=(idx == len(chunks) - 1),
                operator_note=operator_note,
                data_origin=plan.data_origin,
            )
            try:
                res = self.repo.commit_plan_chunk_atomic(req)
                completed_ids.update(res.committed_booking_ids)
                chunks_done += 1
                audit_ids.append(res.audit_id)
            except (VersionConflictError, CapacityExceededError, InvalidStateTransitionError) as exc:
                remaining = tuple(
                    sorted(p.booking_id for p in plan.proposals if p.booking_id not in completed_ids)
                )
                status = (
                    RecoveryPlanStatus.PARTIALLY_COMMITTED
                    if completed_ids
                    else RecoveryPlanStatus.CONFLICT_REQUIRES_OPERATOR
                )
                return PlanCommitSummary(
                    plan_id=plan_id,
                    status=status,
                    is_globally_atomic=False,
                    total_chunks=len(chunks),
                    chunks_committed=chunks_done,
                    committed_booking_ids=tuple(sorted(completed_ids)),
                    pending_booking_ids=remaining,
                    failed_chunk_index=idx,
                    error_code=getattr(exc, "code", "COMMIT_CONFLICT"),
                    error_message=str(exc),
                    audit_ids=tuple(audit_ids),
                )

        return PlanCommitSummary(
            plan_id=plan_id,
            status=RecoveryPlanStatus.COMMITTED,
            is_globally_atomic=is_globally_atomic,
            total_chunks=len(chunks),
            chunks_committed=chunks_done,
            committed_booking_ids=tuple(sorted(completed_ids)),
            pending_booking_ids=(),
            audit_ids=tuple(audit_ids),
        )

    def reject_plan(
        self,
        actor: ActorContext,
        *,
        plan_id: str,
        reason: str,
        correlation_id: str | None = None,
    ) -> RecoveryPlan:
        require_role(actor, {ActorRole.OPERATOR})
        now = self.clock()
        corr = correlation_id or _new_id("corr")
        audit = AuditRecord(
            audit_id=_new_id("aud"),
            action=AuditAction.PLAN_REJECTED,
            actor_id=actor.actor_id,
            actor_role=actor.role.value,
            entity_type="PLAN",
            entity_id=plan_id,
            summary=f"Rejected recovery plan {plan_id}: {reason}",
            correlation_id=corr,
            data_origin=DataOrigin.LIVE_REPORTED,
            recorded_at=now,
        )
        return self.repo.reject_recovery_plan(
            plan_id=plan_id,
            actor_id=actor.actor_id,
            reason=reason,
            audit=audit,
            now=now,
        )

    # ------------------------------------------------------------------
    # Offline Driver Batch Synchronization
    # ------------------------------------------------------------------
    def process_driver_sync_batch(
        self,
        actor: ActorContext,
        *,
        device_id: str,
        envelopes: list[DriverSyncEnvelope],
        correlation_id: str | None = None,
    ) -> list[DriverSyncItemResult]:
        """Process offline driver events independently per producer in ascending sequence order.

        Sequence numbers are scoped per `producer_id` — NEVER compared globally across devices.
        Each item returns `should_dequeue=True` only when durably handled or terminally rejected.
        """
        require_role(actor, {ActorRole.DRIVER, ActorRole.OPERATOR})
        corr = correlation_id or _new_id("corr")
        ordered = sorted(
            envelopes,
            key=lambda e: (e.producer_id, e.source_sequence, e.occurred_at, e.event_id),
        )
        results: list[DriverSyncItemResult] = []
        for env in ordered:
            ev = DisruptionEvent(
                disruption_id=_new_id("dis"),
                event_type=env.event_type,
                trip_id=env.trip_id,
                vehicle_id=env.vehicle_id,
                producer_id=env.producer_id,
                idempotency_key=env.idempotency_key,
                source_sequence=env.source_sequence,
                occurred_at=env.occurred_at,
                delay_seconds=env.delay_seconds,
                new_seat_capacity=env.new_seat_capacity,
                new_wheelchair_capacity=env.new_wheelchair_capacity,
                reason=env.reason,
                is_offline_replay=env.is_offline_replay,
                data_origin=env.data_origin,
            )
            try:
                res, _ = self.ingest_disruption(
                    actor,
                    event=ev,
                    auto_replan=False,
                    correlation_id=corr,
                )
                trip_seqs = self.repo.get_trip_producer_sequences(env.trip_id)
                results.append(
                    DriverSyncItemResult(
                        event_id=env.event_id,
                        idempotency_key=env.idempotency_key,
                        status=res.processing_status,
                        should_dequeue=True,
                        reason_code=res.reason_code,
                        server_trip_sequence=trip_seqs.get(env.producer_id),
                        disruption_id=res.disruption_id,
                    )
                )
            except IdempotencyConflictError:
                results.append(
                    DriverSyncItemResult(
                        event_id=env.event_id,
                        idempotency_key=env.idempotency_key,
                        status=EventProcessingStatus.REJECTED_VALIDATION,
                        should_dequeue=True,
                        reason_code="IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_PAYLOAD",
                    )
                )
            except NotFoundError:
                results.append(
                    DriverSyncItemResult(
                        event_id=env.event_id,
                        idempotency_key=env.idempotency_key,
                        status=EventProcessingStatus.REJECTED_VALIDATION,
                        should_dequeue=True,
                        reason_code="TRIP_NOT_FOUND",
                    )
                )
        return results

    # ------------------------------------------------------------------
    # Audit & Dashboard Metrics
    # ------------------------------------------------------------------
    def get_dashboard_metrics(self) -> dict[str, Any]:
        trips = self.repo.list_trips()
        bookings = self.repo.list_bookings()
        plans = self.repo.list_recovery_plans()
        disruptions = self.repo.list_disruptions()

        bookable_trips = [t for t in trips if t.status.is_bookable]
        total_seats = sum(t.effective_seat_capacity for t in bookable_trips)
        used_seats = sum(t.reserved_seats for t in bookable_trips)
        wc_remaining = sum(t.available_wheelchair for t in bookable_trips)

        by_status: dict[str, int] = {}
        for t in trips:
            by_status[t.status.value] = by_status.get(t.status.value, 0) + 1

        by_alloc_status: dict[str, int] = {}
        for b in bookings:
            by_alloc_status[b.allocation_status.value] = (
                by_alloc_status.get(b.allocation_status.value, 0) + 1
            )

        by_priority: dict[str, dict[str, int]] = {}
        for prio in PriorityTier:
            tier_b = [b for b in bookings if b.priority_tier == prio]
            by_priority[prio.value] = {
                "total": len(tier_b),
                "confirmed": sum(1 for b in tier_b if b.allocation_status == AllocationStatus.CONFIRMED),
                "unassigned_or_needs_reassignment": sum(
                    1
                    for b in tier_b
                    if b.allocation_status
                    in {AllocationStatus.UNASSIGNED, AllocationStatus.NEEDS_REASSIGNMENT}
                ),
            }

        return {
            "computed_at": self.clock().isoformat(),
            "trips_total": len(trips),
            "trips_by_status": by_status,
            "total_bookable_seats": total_seats,
            "reserved_seats": used_seats,
            "capacity_utilization": round(used_seats / total_seats, 4) if total_seats > 0 else 0.0,
            "accessible_capacity_remaining": wc_remaining,
            "bookings_total": len(bookings),
            "bookings_by_allocation_status": by_alloc_status,
            "bookings_by_priority_tier": by_priority,
            "disruptions_total": len(disruptions),
            "plans_total": len(plans),
            "plans_pending_approval": sum(
                1 for p in plans if p.status == RecoveryPlanStatus.PROPOSED
            ),
            "plans_partially_committed": sum(
                1 for p in plans if p.status == RecoveryPlanStatus.PARTIALLY_COMMITTED
            ),
            "origin_counts": {
                "SIMULATED_TRIPS": sum(1 for t in trips if t.data_origin == DataOrigin.SIMULATED),
                "LIVE_REPORTED_TRIPS": sum(1 for t in trips if t.data_origin == DataOrigin.LIVE_REPORTED),
            },
        }
