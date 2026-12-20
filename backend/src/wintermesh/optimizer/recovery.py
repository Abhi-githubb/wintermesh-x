"""Disruption Recovery Engine and Recovery Plan Generator (pure planning).

Applies one or more DisruptionEvents to an isolated in-memory snapshot,
identifies ONLY affected active reservations for replacement, preserves
unaffected reservations untouched, runs the optimization engine (or optional
baseline strategy for benchmarking), validates every proposed assignment
against hard invariants, and returns a structured `RecoveryPlan`.

Commit logic is intentionally separate: this module NEVER mutates the caller's
dictionaries or performs database writes.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Callable

from wintermesh.domain.enums import (
    AccessibilityFeature,
    AllocationStatus,
    DataOrigin,
    DisruptionType,
    OptimizationMethod,
    PriorityTier,
    RecoveryPlanStatus,
    TripStatus,
)
from wintermesh.domain.events import DisruptionEvent
from wintermesh.domain.network import Trip, TripStop
from wintermesh.domain.passenger import Allocation, PassengerBooking
from wintermesh.domain.recovery import (
    OptimizerWeights,
    RecoveryPlan,
)
from wintermesh.optimizer.engine import OptimizationOutput, optimize_assignments
from wintermesh.optimizer.feasibility import check_trip_feasibility

_PRIORITY_RANK: dict[PriorityTier, int] = {
    PriorityTier.MEDICAL: 0,
    PriorityTier.ACCESSIBLE: 1,
    PriorityTier.SENIOR_OR_YOUTH: 2,
    PriorityTier.STANDARD: 3,
}


@dataclass(frozen=True, slots=True)
class RecoveryOutcome:
    """Complete pure-planning output from `generate_recovery_plan`."""

    plan: RecoveryPlan
    projected_trips: dict[str, Trip]
    affected_booking_ids: tuple[str, ...]
    preserved_allocation_ids: tuple[str, ...]
    applied_event_ids: tuple[str, ...]
    ignored_event_ids: tuple[str, ...]


def _apply_delay_to_stops(trip: Trip, delay_seconds: int) -> tuple[TripStop, ...]:
    return tuple(replace(st, delay_seconds=delay_seconds) for st in trip.stop_times)


def _apply_events_to_snapshot(
    trips: dict[str, Trip],
    events: list[DisruptionEvent],
    *,
    now: datetime,
) -> tuple[dict[str, Trip], list[str], list[str]]:
    """Apply unique, non-stale events in deterministic (occurred_at, source_sequence, id) order."""
    working = dict(trips)
    seen_idem_keys: set[str] = set()
    applied_ids: list[str] = []
    ignored_ids: list[str] = []

    ordered_events = sorted(
        events, key=lambda e: (e.occurred_at, e.source_sequence, e.disruption_id)
    )
    for ev in ordered_events:
        if ev.idempotency_key in seen_idem_keys:
            ignored_ids.append(ev.disruption_id)
            continue
        seen_idem_keys.add(ev.idempotency_key)

        trip = working.get(ev.trip_id)
        if trip is None:
            ignored_ids.append(ev.disruption_id)
            continue

        # Reject stale sequence updates and completed trips
        if ev.source_sequence <= trip.last_event_sequence or trip.status == TripStatus.COMPLETED:
            ignored_ids.append(ev.disruption_id)
            continue

        if ev.event_type == DisruptionType.VEHICLE_CANCELLED:
            working[ev.trip_id] = replace(
                trip,
                status=TripStatus.CANCELLED,
                effective_seat_capacity=0,
                effective_wheelchair_capacity=0,
                last_event_sequence=ev.source_sequence,
                version=trip.version + 1,
                updated_at=max(trip.updated_at, now),
            )
            applied_ids.append(ev.disruption_id)

        elif ev.event_type == DisruptionType.VEHICLE_DELAYED:
            if trip.status in {TripStatus.CANCELLED, TripStatus.OUT_OF_SERVICE}:
                ignored_ids.append(ev.disruption_id)
                continue
            working[ev.trip_id] = replace(
                trip,
                status=TripStatus.DELAYED,
                delay_seconds=ev.delay_seconds,
                stop_times=_apply_delay_to_stops(trip, ev.delay_seconds),
                last_event_sequence=ev.source_sequence,
                version=trip.version + 1,
                updated_at=max(trip.updated_at, now),
            )
            applied_ids.append(ev.disruption_id)

        elif ev.event_type == DisruptionType.CAPACITY_REDUCED:
            if trip.status in {TripStatus.CANCELLED, TripStatus.OUT_OF_SERVICE}:
                ignored_ids.append(ev.disruption_id)
                continue
            new_seats = (
                min(trip.max_seat_capacity, ev.new_seat_capacity)
                if ev.new_seat_capacity is not None
                else trip.effective_seat_capacity
            )
            new_wc = (
                min(trip.max_wheelchair_capacity, ev.new_wheelchair_capacity)
                if ev.new_wheelchair_capacity is not None
                else trip.effective_wheelchair_capacity
            )
            working[ev.trip_id] = replace(
                trip,
                effective_seat_capacity=new_seats,
                effective_wheelchair_capacity=new_wc,
                last_event_sequence=ev.source_sequence,
                version=trip.version + 1,
                updated_at=max(trip.updated_at, now),
            )
            applied_ids.append(ev.disruption_id)

        elif ev.event_type == DisruptionType.VEHICLE_RESTORED:
            if trip.status not in {
                TripStatus.CANCELLED,
                TripStatus.OUT_OF_SERVICE,
                TripStatus.DELAYED,
                TripStatus.SCHEDULED,
            }:
                ignored_ids.append(ev.disruption_id)
                continue
            restored_seats = (
                min(trip.max_seat_capacity, ev.new_seat_capacity)
                if ev.new_seat_capacity is not None
                else trip.max_seat_capacity
            )
            restored_wc = (
                min(trip.max_wheelchair_capacity, ev.new_wheelchair_capacity)
                if ev.new_wheelchair_capacity is not None
                else trip.max_wheelchair_capacity
            )
            working[ev.trip_id] = replace(
                trip,
                status=TripStatus.RESTORED,
                delay_seconds=ev.delay_seconds,
                stop_times=_apply_delay_to_stops(trip, ev.delay_seconds),
                effective_seat_capacity=restored_seats,
                effective_wheelchair_capacity=restored_wc,
                last_event_sequence=ev.source_sequence,
                version=trip.version + 1,
                updated_at=max(trip.updated_at, now),
            )
            applied_ids.append(ev.disruption_id)

    return working, applied_ids, ignored_ids


def _retention_priority_key(booking: PassengerBooking) -> tuple[int, int, str]:
    """Passengers retained during capacity reduction: wheelchair & higher priority first."""
    is_non_wc = (
        0
        if (
            booking.wheelchair_count > 0
            or AccessibilityFeature.WHEELCHAIR in booking.required_features
        )
        else 1
    )
    return (is_non_wc, _PRIORITY_RANK[booking.priority_tier], booking.booking_id)


def _validate_proposed_plan(
    proposals,
    base_trips: dict[str, Trip],
    bookings: dict[str, PassengerBooking],
    *,
    now: datetime,
    exclude_trip_ids: set[str],
) -> tuple[bool, tuple[str, ...]]:
    """Independently verify zero overbooking, zero duplicates, and full compatibility."""
    errors: list[str] = []
    seen_bookings: set[str] = set()
    added_seats: dict[str, int] = {}
    added_wc: dict[str, int] = {}

    for prop in proposals:
        if prop.booking_id in seen_bookings:
            errors.append(f"Duplicate proposal for booking {prop.booking_id}.")
        seen_bookings.add(prop.booking_id)

        booking = bookings.get(prop.booking_id)
        trip = base_trips.get(prop.to_trip_id)
        if booking is None:
            errors.append(f"Proposal references unknown booking {prop.booking_id}.")
            continue
        if trip is None:
            errors.append(f"Proposal references unknown trip {prop.to_trip_id}.")
            continue
        if prop.to_trip_id in exclude_trip_ids or not trip.status.is_bookable:
            errors.append(
                f"Proposal assigns booking {prop.booking_id} to unavailable trip {prop.to_trip_id}."
            )
            continue

        feas = check_trip_feasibility(
            booking,
            trip,
            now=now,
            available_seats=trip.available_seats,
            available_wheelchair=trip.available_wheelchair,
            exclude_trip_ids=exclude_trip_ids,
        )
        if not feas.is_feasible:
            errors.append(
                f"Infeasible proposal ({prop.booking_id} -> {prop.to_trip_id}): {feas.detail}"
            )
        added_seats[prop.to_trip_id] = added_seats.get(prop.to_trip_id, 0) + prop.party_size
        added_wc[prop.to_trip_id] = added_wc.get(prop.to_trip_id, 0) + prop.wheelchair_count

    for tid, extra_s in added_seats.items():
        trip = base_trips[tid]
        if trip.reserved_seats + extra_s > trip.effective_seat_capacity:
            errors.append(
                f"Trip {tid} would overbook seats "
                f"({trip.reserved_seats + extra_s}/{trip.effective_seat_capacity})."
            )
    for tid, extra_w in added_wc.items():
        trip = base_trips[tid]
        if trip.reserved_wheelchair + extra_w > trip.effective_wheelchair_capacity:
            errors.append(
                f"Trip {tid} would overbook wheelchair bays "
                f"({trip.reserved_wheelchair + extra_w}/{trip.effective_wheelchair_capacity})."
            )

    return (len(errors) == 0, tuple(errors))


def _compute_utilization(trips: dict[str, Trip]) -> float:
    total_cap = sum(t.effective_seat_capacity for t in trips.values() if t.status.is_bookable)
    if total_cap <= 0:
        return 0.0
    total_used = sum(t.reserved_seats for t in trips.values() if t.status.is_bookable)
    return round(min(1.0, total_used / total_cap), 4)


def generate_recovery_plan(
    *,
    plan_id: str,
    trips: dict[str, Trip],
    bookings: dict[str, PassengerBooking],
    allocations: list[Allocation],
    events: list[DisruptionEvent],
    now: datetime,
    network_snapshot_version: int = 1,
    weights: OptimizerWeights | None = None,
    time_budget_ms: float | None = 5000.0,
    include_unassigned_bookings: bool = True,
    data_origin: DataOrigin = DataOrigin.SIMULATED,
    solver_fn: Callable[..., OptimizationOutput] | None = None,
) -> RecoveryOutcome:
    """Compute a complete disruption recovery plan without mutating committed state.

    Supports single or multiple simultaneous disruption events while preserving
    every unaffected active reservation.
    """
    active_weights = weights or OptimizerWeights()
    updated_trips, applied_ids, ignored_ids = _apply_events_to_snapshot(trips, events, now=now)

    # Identify active allocations per trip (sorted deterministically)
    active_by_trip: dict[str, list[Allocation]] = {}
    for alloc in sorted(allocations, key=lambda a: (a.trip_id, a.booking_id, a.allocation_id)):
        if alloc.status == AllocationStatus.CONFIRMED:
            active_by_trip.setdefault(alloc.trip_id, []).append(alloc)

    affected_allocs: list[Allocation] = []
    preserved_allocs: list[Allocation] = []
    cancelled_trip_ids = {
        tid for tid, t in updated_trips.items() if not t.status.is_bookable
    }

    for tid, trip in sorted(updated_trips.items()):
        trip_allocs = active_by_trip.get(tid, [])
        if not trip_allocs:
            continue

        # 1. Cancelled / unavailable trip -> replace ALL active reservations
        if not trip.status.is_bookable:
            affected_allocs.extend(trip_allocs)
            continue

        # 2. Check delay-window breaches first (preserve passengers still within max wait)
        still_on_trip: list[Allocation] = []
        for alloc in trip_allocs:
            booking = bookings.get(alloc.booking_id)
            if booking is None:
                preserved_allocs.append(alloc)
                continue
            origin_st = trip.get_stop_time(alloc.origin_stop_id)
            if origin_st is None:
                affected_allocs.append(alloc)
                continue
            latest_allowed = booking.earliest_departure + timedelta(minutes=booking.max_wait_minutes)
            if origin_st.effective_departure > latest_allowed:
                affected_allocs.append(alloc)
            else:
                still_on_trip.append(alloc)

        # 3. Check capacity reduction overflow (keep wheelchair & priority passengers first)
        kept_seats = 0
        kept_wc = 0
        prioritized = sorted(
            still_on_trip,
            key=lambda a: (
                _retention_priority_key(bookings[a.booking_id])
                if a.booking_id in bookings
                else (2, 99, a.booking_id)
            ),
        )
        for alloc in prioritized:
            if (
                kept_seats + alloc.party_size <= trip.effective_seat_capacity
                and kept_wc + alloc.wheelchair_count <= trip.effective_wheelchair_capacity
            ):
                kept_seats += alloc.party_size
                kept_wc += alloc.wheelchair_count
                preserved_allocs.append(alloc)
            else:
                affected_allocs.append(alloc)

    # Build clean planning snapshot of trip loads reflecting ONLY preserved allocations
    preserved_seats: dict[str, int] = {}
    preserved_wc: dict[str, int] = {}
    preserved_booking_ids: set[str] = set()
    for alloc in preserved_allocs:
        preserved_booking_ids.add(alloc.booking_id)
        preserved_seats[alloc.trip_id] = preserved_seats.get(alloc.trip_id, 0) + alloc.party_size
        preserved_wc[alloc.trip_id] = preserved_wc.get(alloc.trip_id, 0) + alloc.wheelchair_count

    planning_trips: dict[str, Trip] = {
        tid: replace(
            trip,
            reserved_seats=preserved_seats.get(tid, 0),
            reserved_wheelchair=preserved_wc.get(tid, 0),
        )
        for tid, trip in updated_trips.items()
    }

    # Affected bookings = active allocations displaced + (optional) already-unassigned bookings
    affected_booking_ids_set: set[str] = {
        a.booking_id for a in affected_allocs if a.booking_id in bookings
    }
    current_trip_map: dict[str, str | None] = {
        a.booking_id: a.trip_id for a in affected_allocs
    }

    if include_unassigned_bookings:
        for b in bookings.values():
            if b.booking_id not in preserved_booking_ids and b.booking_id not in affected_booking_ids_set:
                if b.allocation_status in {
                    AllocationStatus.UNASSIGNED,
                    AllocationStatus.NEEDS_REASSIGNMENT,
                }:
                    affected_booking_ids_set.add(b.booking_id)
                    current_trip_map.setdefault(b.booking_id, b.current_trip_id)

    affected_bookings = [
        bookings[bid] for bid in sorted(affected_booking_ids_set)
    ]

    trip_versions_snapshot = {tid: t.version for tid, t in sorted(updated_trips.items())}
    preserved_alloc_ids = tuple(sorted(a.allocation_id for a in preserved_allocs))

    # No affected passengers -> fast deterministic NO-OP plan
    if not affected_bookings:
        plan = RecoveryPlan(
            plan_id=plan_id,
            disruption_id=events[0].disruption_id if len(events) == 1 else None,
            proposals=(),
            unassigned=(),
            objective_score=0.0,
            weights=active_weights,
            trip_versions_snapshot=trip_versions_snapshot,
            status=RecoveryPlanStatus.PROPOSED,
            requires_operator_approval=True,
            preserved_allocation_ids=preserved_alloc_ids,
            network_snapshot_version=network_snapshot_version,
            affected_passenger_count=0,
            reassigned_count=0,
            total_delay_minutes=0.0,
            capacity_utilization=_compute_utilization(planning_trips),
            execution_time_ms=0.0,
            optimization_method=OptimizationMethod.NO_OP_NO_AFFECTED,
            is_globally_optimal=True,
            is_feasible=True,
            validation_errors=(),
            data_origin=data_origin,
            created_at=now,
            updated_at=now,
        )
        return RecoveryOutcome(
            plan=plan,
            projected_trips=planning_trips,
            affected_booking_ids=(),
            preserved_allocation_ids=preserved_alloc_ids,
            applied_event_ids=tuple(applied_ids),
            ignored_event_ids=tuple(ignored_ids),
        )

    # Execute optimizer (or injected baseline solver for benchmarking)
    if solver_fn is not None:
        opt_out = solver_fn(
            affected_bookings,
            list(planning_trips.values()),
            now=now,
            current_trip_map=current_trip_map,
            weights=active_weights,
            exclude_trip_ids=cancelled_trip_ids,
        )
    else:
        opt_out = optimize_assignments(
            affected_bookings,
            list(planning_trips.values()),
            now=now,
            current_trip_map=current_trip_map,
            weights=active_weights,
            exclude_trip_ids=cancelled_trip_ids,
            time_budget_ms=time_budget_ms,
        )

    is_feasible, validation_errors = _validate_proposed_plan(
        opt_out.proposals,
        planning_trips,
        bookings,
        now=now,
        exclude_trip_ids=cancelled_trip_ids,
    )

    # Project final utilization including proposed seats (without mutating input trips!)
    projected_seats = dict(preserved_seats)
    projected_wc = dict(preserved_wc)
    for prop in opt_out.proposals:
        projected_seats[prop.to_trip_id] = projected_seats.get(prop.to_trip_id, 0) + prop.party_size
        projected_wc[prop.to_trip_id] = projected_wc.get(prop.to_trip_id, 0) + prop.wheelchair_count

    projected_trips = {
        tid: replace(
            trip,
            reserved_seats=projected_seats.get(tid, 0),
            reserved_wheelchair=projected_wc.get(tid, 0),
        )
        for tid, trip in updated_trips.items()
    }

    plan = RecoveryPlan(
        plan_id=plan_id,
        disruption_id=events[0].disruption_id if len(events) == 1 else None,
        proposals=opt_out.proposals,
        unassigned=opt_out.unassigned,
        objective_score=opt_out.objective_score,
        weights=active_weights,
        trip_versions_snapshot=trip_versions_snapshot,
        status=RecoveryPlanStatus.PROPOSED,
        requires_operator_approval=True,
        preserved_allocation_ids=preserved_alloc_ids,
        network_snapshot_version=network_snapshot_version,
        affected_passenger_count=len(affected_bookings),
        reassigned_count=opt_out.reassigned_count,
        total_delay_minutes=opt_out.total_delay_minutes,
        capacity_utilization=_compute_utilization(projected_trips),
        execution_time_ms=opt_out.execution_time_ms,
        optimization_method=opt_out.optimization_method,
        is_globally_optimal=opt_out.is_globally_optimal,
        is_feasible=is_feasible,
        validation_errors=validation_errors,
        time_budget_exceeded=opt_out.time_budget_exceeded,
        data_origin=data_origin,
        created_at=now,
        updated_at=now,
    )

    return RecoveryOutcome(
        plan=plan,
        projected_trips=projected_trips,
        affected_booking_ids=tuple(sorted(affected_booking_ids_set)),
        preserved_allocation_ids=preserved_alloc_ids,
        applied_event_ids=tuple(applied_ids),
        ignored_event_ids=tuple(ignored_ids),
    )
