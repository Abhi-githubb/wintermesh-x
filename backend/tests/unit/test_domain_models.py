"""Unit tests for WinterMesh X Phase 1 domain models, graph, and invariants."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from wintermesh.domain import (
    AccessibilityFeature,
    Allocation,
    AllocationStatus,
    AuditAction,
    AuditRecord,
    CapacityExceededError,
    ConnectivityState,
    CostBreakdown,
    DataOrigin,
    DisruptionEvent,
    DisruptionType,
    InvalidStateTransitionError,
    InvariantViolationError,
    OptimizerWeights,
    PassengerBooking,
    PriorityTier,
    ReasonCode,
    ReassignmentProposal,
    RecoveryPlan,
    Route,
    RouteStop,
    Stop,
    TransitGraph,
    Trip,
    TripStatus,
    TripStop,
    Vehicle,
    check_all_invariants,
)

pytestmark = pytest.mark.unit

BASE_TIME = datetime(2026, 12, 19, 8, 0, tzinfo=timezone.utc)


def _make_trip(
    trip_id: str = "TRIP-101",
    route_id: str = "ROUTE-A",
    vehicle_id: str = "VEH-01",
    *,
    dep_offset_min: int = 10,
    delay_seconds: int = 0,
    status: TripStatus = TripStatus.SCHEDULED,
    max_seats: int = 20,
    eff_seats: int = 20,
    reserved_seats: int = 0,
    max_wc: int = 2,
    eff_wc: int = 2,
    reserved_wc: int = 0,
    features: frozenset[AccessibilityFeature] = frozenset(
        {AccessibilityFeature.WHEELCHAIR, AccessibilityFeature.HEATED_CABIN}
    ),
    connectivity: ConnectivityState = ConnectivityState.ONLINE,
    weather_risk: float = 0.0,
) -> Trip:
    t0 = BASE_TIME + timedelta(minutes=dep_offset_min)
    return Trip(
        trip_id=trip_id,
        route_id=route_id,
        vehicle_id=vehicle_id,
        stop_times=(
            TripStop("STOP-A", 0, t0, t0, delay_seconds=delay_seconds),
            TripStop(
                "STOP-B",
                1,
                t0 + timedelta(minutes=15),
                t0 + timedelta(minutes=16),
                delay_seconds=delay_seconds,
            ),
            TripStop(
                "STOP-C",
                2,
                t0 + timedelta(minutes=30),
                t0 + timedelta(minutes=31),
                delay_seconds=delay_seconds,
            ),
        ),
        max_seat_capacity=max_seats,
        effective_seat_capacity=eff_seats,
        reserved_seats=reserved_seats,
        max_wheelchair_capacity=max_wc,
        effective_wheelchair_capacity=eff_wc,
        reserved_wheelchair=reserved_wc,
        vehicle_features=features,
        status=status,
        delay_seconds=delay_seconds,
        weather_risk=weather_risk,
        connectivity_state=connectivity,
        updated_at=BASE_TIME,
    )


def _make_booking(
    booking_id: str = "BK-1",
    *,
    origin: str = "STOP-A",
    dest: str = "STOP-C",
    party_size: int = 1,
    wc_count: int = 0,
    features: frozenset[AccessibilityFeature] = frozenset(),
    earliest_offset_min: int = 5,
    max_wait_minutes: int = 45,
) -> PassengerBooking:
    return PassengerBooking(
        booking_id=booking_id,
        passenger_ref=f"PAX-{booking_id}",
        origin_stop_id=origin,
        destination_stop_id=dest,
        earliest_departure=BASE_TIME + timedelta(minutes=earliest_offset_min),
        max_wait_minutes=max_wait_minutes,
        party_size=party_size,
        wheelchair_count=wc_count,
        required_features=features,
        priority_tier=PriorityTier.MEDICAL if wc_count > 0 else PriorityTier.STANDARD,
        updated_at=BASE_TIME,
    )


def test_stop_and_route_validation() -> None:
    s1 = Stop("STOP-A", "Central Hub", 45.5, -73.6, is_heated_shelter=True)
    assert s1.data_origin == DataOrigin.SIMULATED

    with pytest.raises(ValueError, match="lat"):
        Stop("BAD", "Invalid", 95.0, 0.0)

    route = Route(
        route_id="ROUTE-A",
        code="W1",
        name="Winter Express",
        stops=(RouteStop("STOP-A", 0, 0), RouteStop("STOP-B", 1, 900)),
    )
    assert route.sequence_of("STOP-B") == 1
    assert route.sequence_of("STOP-Z") is None

    with pytest.raises(ValueError, match="at least 2"):
        Route("R2", "W2", "Bad", (RouteStop("STOP-A", 0, 0),))

    with pytest.raises(ValueError, match="strictly increasing"):
        Route(
            "R3",
            "W3",
            "Bad Order",
            (RouteStop("STOP-A", 1, 0), RouteStop("STOP-B", 0, 100)),
        )


def test_vehicle_requires_wheelchair_feature_when_capacity_positive() -> None:
    with pytest.raises(ValueError, match="WHEELCHAIR"):
        Vehicle("VEH-01", "Bus 1", seat_capacity=20, wheelchair_capacity=1)

    veh = Vehicle(
        "VEH-01",
        "Bus 1",
        seat_capacity=20,
        wheelchair_capacity=2,
        features=frozenset({AccessibilityFeature.WHEELCHAIR}),
    )
    assert veh.wheelchair_capacity == 2


def test_trip_capacity_guards_and_reliability_score() -> None:
    trip = _make_trip(eff_seats=10, reserved_seats=9, eff_wc=1, reserved_wc=1)
    assert trip.available_seats == 1
    assert trip.available_wheelchair == 0

    trip.reserve(1, 0)  # allowed

    with pytest.raises(CapacityExceededError):
        trip.reserve(2, 0)

    with pytest.raises(CapacityExceededError):
        trip.reserve(1, 1)

    cancelled = _make_trip(status=TripStatus.CANCELLED)
    assert cancelled.available_seats == 0
    with pytest.raises(InvalidStateTransitionError):
        cancelled.reserve(1, 0)

    # Reliability drops cleanly with delay, weather, connectivity, and staleness
    healthy = _make_trip(delay_seconds=0, weather_risk=0.0, connectivity=ConnectivityState.ONLINE)
    degraded = _make_trip(
        delay_seconds=1800,
        weather_risk=0.8,
        connectivity=ConnectivityState.OFFLINE,
    )
    assert healthy.reliability_score() == pytest.approx(1.0)
    assert degraded.reliability_score(stale_telemetry=True) < 0.25
    assert degraded.reliability_score(stale_telemetry=True) >= 0.0


def test_transit_graph_direct_candidate_filtering() -> None:
    graph = TransitGraph()
    t_good = _make_trip("T-GOOD", dep_offset_min=15)
    t_cancelled = _make_trip("T-CANCEL", dep_offset_min=12, status=TripStatus.CANCELLED)
    t_no_wc = _make_trip(
        "T-NO-WC",
        dep_offset_min=11,
        max_wc=0,
        eff_wc=0,
        features=frozenset({AccessibilityFeature.HEATED_CABIN}),
    )
    t_full = _make_trip("T-FULL", dep_offset_min=13, eff_seats=5, reserved_seats=5)
    t_too_late = _make_trip("T-LATE", dep_offset_min=120)
    for t in (t_good, t_cancelled, t_no_wc, t_full, t_too_late):
        graph.add_trip(t)

    wc_booking = _make_booking(
        "BK-WC",
        wc_count=1,
        features=frozenset({AccessibilityFeature.WHEELCHAIR, AccessibilityFeature.HEATED_CABIN}),
        earliest_offset_min=5,
        max_wait_minutes=30,
    )
    candidates = graph.find_direct_candidate_trips(wc_booking, now=BASE_TIME)
    assert [c.trip_id for c in candidates] == ["T-GOOD"]

    # Reverse direction (C -> A) has no direct candidate
    reverse_booking = _make_booking("BK-REV", origin="STOP-C", dest="STOP-A")
    assert graph.find_direct_candidate_trips(reverse_booking, now=BASE_TIME) == []


def test_disruption_event_validation() -> None:
    ev = DisruptionEvent(
        disruption_id="DIS-1",
        event_type=DisruptionType.VEHICLE_DELAYED,
        trip_id="TRIP-101",
        vehicle_id="VEH-01",
        producer_id="driver-1",
        idempotency_key="driver-1:1",
        source_sequence=1,
        occurred_at=BASE_TIME,
        delay_seconds=600,
        data_origin=DataOrigin.LIVE_REPORTED,
    )
    assert ev.data_origin == DataOrigin.LIVE_REPORTED

    with pytest.raises(ValueError, match="delay_seconds > 0"):
        DisruptionEvent(
            disruption_id="DIS-BAD",
            event_type=DisruptionType.VEHICLE_DELAYED,
            trip_id="TRIP-101",
            vehicle_id="VEH-01",
            producer_id="driver-1",
            idempotency_key="driver-1:2",
            source_sequence=2,
            occurred_at=BASE_TIME,
            delay_seconds=0,
        )

    with pytest.raises(ValueError, match="CAPACITY_REDUCED"):
        DisruptionEvent(
            disruption_id="DIS-CAP",
            event_type=DisruptionType.CAPACITY_REDUCED,
            trip_id="TRIP-101",
            vehicle_id="VEH-01",
            producer_id="ops-1",
            idempotency_key="ops-1:1",
            source_sequence=1,
            occurred_at=BASE_TIME,
        )


def test_recovery_plan_and_audit_record() -> None:
    proposal = ReassignmentProposal(
        booking_id="BK-1",
        from_trip_id="TRIP-100",
        to_trip_id="TRIP-101",
        origin_stop_id="STOP-A",
        destination_stop_id="STOP-C",
        origin_seq=0,
        dest_seq=2,
        party_size=1,
        wheelchair_count=0,
        wait_minutes=12.0,
        expected_departure=BASE_TIME + timedelta(minutes=12),
        cost_breakdown=CostBreakdown(24.0, 0.0, 0.0, 0.0, 1.0),
        reason_code=ReasonCode.SAME_ROUTE_NEXT_TRIP,
    )
    plan = RecoveryPlan(
        plan_id="PLAN-1",
        disruption_id="DIS-1",
        proposals=(proposal,),
        unassigned=(),
        objective_score=25.0,
        weights=OptimizerWeights(),
        trip_versions_snapshot={"TRIP-101": 2},
        created_at=BASE_TIME,
        updated_at=BASE_TIME,
    )
    assert plan.fulfilled_count == 1
    assert plan.unassigned_count == 0
    assert plan.requires_operator_approval is True

    audit = AuditRecord(
        audit_id="AUD-1",
        action=AuditAction.PLAN_GENERATED,
        actor_id="system",
        actor_role="OPTIMIZER",
        entity_type="PLAN",
        entity_id="PLAN-1",
        summary="Generated recommendation with 1 fulfilled, 0 unassigned.",
        correlation_id="corr-1",
        data_origin=DataOrigin.SIMULATED,
        recorded_at=BASE_TIME,
    )
    assert audit.action == AuditAction.PLAN_GENERATED


def test_invariants_pass_valid_state_and_catch_violations() -> None:
    vehicle = Vehicle(
        "VEH-01",
        "Bus 1",
        seat_capacity=20,
        wheelchair_capacity=2,
        features=frozenset({AccessibilityFeature.WHEELCHAIR, AccessibilityFeature.HEATED_CABIN}),
    )
    trip = _make_trip(reserved_seats=2, reserved_wc=1)
    booking = _make_booking(
        "BK-1",
        party_size=2,
        wc_count=1,
        features=frozenset({AccessibilityFeature.WHEELCHAIR}),
    )
    alloc = Allocation(
        allocation_id="AL-1",
        booking_id="BK-1",
        trip_id="TRIP-101",
        origin_stop_id="STOP-A",
        destination_stop_id="STOP-C",
        origin_seq=0,
        dest_seq=2,
        party_size=2,
        wheelchair_count=1,
        status=AllocationStatus.CONFIRMED,
        created_at=BASE_TIME,
    )
    assert (
        check_all_invariants(
            trips={"TRIP-101": trip},
            bookings={"BK-1": booking},
            allocations=[alloc],
            vehicles={"VEH-01": vehicle},
        )
        == []
    )

    # Double booking + over-reservation conservation mismatch must be flagged
    dup_alloc = Allocation(
        allocation_id="AL-2",
        booking_id="BK-1",
        trip_id="TRIP-101",
        origin_stop_id="STOP-A",
        destination_stop_id="STOP-C",
        origin_seq=0,
        dest_seq=2,
        party_size=2,
        wheelchair_count=1,
        status=AllocationStatus.CONFIRMED,
        created_at=BASE_TIME,
    )
    with pytest.raises(InvariantViolationError) as exc_info:
        check_all_invariants(
            trips={"TRIP-101": trip},
            bookings={"BK-1": booking},
            allocations=[alloc, dup_alloc],
            vehicles={"VEH-01": vehicle},
            raise_on_error=True,
        )
    joined = " | ".join(exc_info.value.violations)
    assert "INV-04" in joined
    assert "INV-09" in joined

    # Overbooked trip + cancelled trip active assignment caught
    overbooked_cancelled = _make_trip(
        status=TripStatus.CANCELLED,
        eff_seats=1,
        reserved_seats=2,
    )
    violations = check_all_invariants(
        trips={"TRIP-101": overbooked_cancelled},
        bookings={"BK-1": booking},
        allocations=[alloc],
    )
    assert any("INV-02" in v for v in violations)
    assert any("INV-07" in v for v in violations)


def test_naive_datetime_rejected() -> None:
    naive = datetime(2026, 12, 19, 8, 0)
    with pytest.raises(ValueError, match="UTC"):
        PassengerBooking(
            booking_id="BK-NAIVE",
            passenger_ref="PAX-1",
            origin_stop_id="STOP-A",
            destination_stop_id="STOP-B",
            earliest_departure=naive,
        )
