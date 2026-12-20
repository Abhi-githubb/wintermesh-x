"""Unit tests for Optimization Engine and Disruption Recovery Engine edge cases."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from wintermesh.domain import (
    AccessibilityFeature,
    Allocation,
    AllocationStatus,
    DataOrigin,
    DisruptionEvent,
    DisruptionType,
    OptimizationMethod,
    PassengerBooking,
    PriorityTier,
    ReasonCode,
    Trip,
    TripStatus,
    TripStop,
)
from wintermesh.optimizer import generate_recovery_plan, optimize_assignments

pytestmark = pytest.mark.unit

BASE = datetime(2026, 12, 19, 8, 0, tzinfo=timezone.utc)


def _trip(
    tid: str,
    dep_min: int,
    *,
    seats: int = 10,
    reserved_seats: int = 0,
    wc: int = 0,
    reserved_wc: int = 0,
    status: TripStatus = TripStatus.SCHEDULED,
    delay_sec: int = 0,
    seq: int = 0,
    stops: tuple[str, ...] = ("A", "B", "C"),
    route_id: str = "R1",
) -> Trip:
    t0 = BASE + timedelta(minutes=dep_min)
    feats = frozenset({AccessibilityFeature.WHEELCHAIR}) if wc > 0 else frozenset()
    return Trip(
        trip_id=tid,
        route_id=route_id,
        vehicle_id=f"V-{tid}",
        stop_times=tuple(
            TripStop(
                sid,
                idx,
                t0 + timedelta(minutes=idx * 10),
                t0 + timedelta(minutes=idx * 10 + 1),
                delay_seconds=delay_sec,
            )
            for idx, sid in enumerate(stops)
        ),
        max_seat_capacity=seats,
        effective_seat_capacity=seats,
        reserved_seats=reserved_seats,
        max_wheelchair_capacity=wc,
        effective_wheelchair_capacity=wc,
        reserved_wheelchair=reserved_wc,
        vehicle_features=feats,
        status=status,
        delay_seconds=delay_sec,
        last_event_sequence=seq,
        updated_at=BASE,
    )


def _booking(
    bid: str,
    *,
    origin: str = "A",
    dest: str = "C",
    earliest_min: int = 0,
    max_wait: int = 60,
    party_size: int = 1,
    wc_count: int = 0,
    prio: PriorityTier = PriorityTier.STANDARD,
    cur_trip: str | None = None,
    alloc_status: AllocationStatus = AllocationStatus.CONFIRMED,
) -> PassengerBooking:
    feats = frozenset({AccessibilityFeature.WHEELCHAIR}) if wc_count > 0 else frozenset()
    return PassengerBooking(
        booking_id=bid,
        passenger_ref=f"PAX-{bid}",
        origin_stop_id=origin,
        destination_stop_id=dest,
        earliest_departure=BASE + timedelta(minutes=earliest_min),
        max_wait_minutes=max_wait,
        party_size=party_size,
        wheelchair_count=wc_count,
        required_features=feats,
        priority_tier=prio,
        current_trip_id=cur_trip,
        allocation_status=alloc_status,
        updated_at=BASE,
    )


def _alloc(aid: str, bid: str, tid: str, *, party_size: int = 1, wc_count: int = 0) -> Allocation:
    return Allocation(
        allocation_id=aid,
        booking_id=bid,
        trip_id=tid,
        origin_stop_id="A",
        destination_stop_id="C",
        origin_seq=0,
        dest_seq=2,
        party_size=party_size,
        wheelchair_count=wc_count,
        status=AllocationStatus.CONFIRMED,
        created_at=BASE,
    )


def test_empty_network_and_no_affected_passengers() -> None:
    empty_outcome = generate_recovery_plan(
        plan_id="PLAN-EMPTY",
        trips={},
        bookings={},
        allocations=[],
        events=[],
        now=BASE,
    )
    assert empty_outcome.plan.affected_passenger_count == 0
    assert empty_outcome.plan.optimization_method == OptimizationMethod.NO_OP_NO_AFFECTED
    assert empty_outcome.plan.is_feasible is True

    # Small delay still within passenger max_wait_minutes -> unaffected passenger preserved!
    t1 = _trip("T1", dep_min=10, seats=5, reserved_seats=1)
    b1 = _booking("B1", earliest_min=0, max_wait=30, cur_trip="T1")
    a1 = _alloc("AL1", "B1", "T1")
    ev = DisruptionEvent(
        disruption_id="D1",
        event_type=DisruptionType.VEHICLE_DELAYED,
        trip_id="T1",
        vehicle_id="V-T1",
        producer_id="ops",
        idempotency_key="ops:1",
        source_sequence=1,
        occurred_at=BASE,
        delay_seconds=300,  # +5m => departs at 15m <= 30m limit
    )
    out = generate_recovery_plan(
        plan_id="PLAN-NO-AFFECTED",
        trips={"T1": t1},
        bookings={"B1": b1},
        allocations=[a1],
        events=[ev],
        now=BASE,
    )
    assert out.plan.affected_passenger_count == 0
    assert out.preserved_allocation_ids == ("AL1",)
    assert out.applied_event_ids == ("D1",)
    # Caller's original trip object was NOT mutated (commit separate from planning)
    assert t1.status == TripStatus.SCHEDULED
    assert t1.delay_seconds == 0


def test_complete_cancellation_excludes_cancelled_and_preserves_unaffected() -> None:
    t1 = _trip("T1", dep_min=10, seats=5, reserved_seats=2)
    t2 = _trip("T2", dep_min=20, seats=5, reserved_seats=1)
    b1 = _booking("B1", cur_trip="T1")
    b2 = _booking("B2", cur_trip="T1")
    b_keep = _booking("B-KEEP", cur_trip="T2")
    allocs = [_alloc("A1", "B1", "T1"), _alloc("A2", "B2", "T1"), _alloc("A-KEEP", "B-KEEP", "T2")]

    cancel = DisruptionEvent(
        disruption_id="D-CANCEL",
        event_type=DisruptionType.VEHICLE_CANCELLED,
        trip_id="T1",
        vehicle_id="V-T1",
        producer_id="ops",
        idempotency_key="ops:cancel-1",
        source_sequence=1,
        occurred_at=BASE,
    )
    out = generate_recovery_plan(
        plan_id="PLAN-CANCEL",
        trips={"T1": t1, "T2": t2},
        bookings={"B1": b1, "B2": b2, "B-KEEP": b_keep},
        allocations=allocs,
        events=[cancel],
        now=BASE,
        network_snapshot_version=7,
    )
    assert out.plan.network_snapshot_version == 7
    assert out.plan.affected_passenger_count == 2
    assert out.preserved_allocation_ids == ("A-KEEP",)
    assert out.plan.fulfilled_count == 2
    assert out.plan.is_feasible is True
    assert all(p.to_trip_id == "T2" for p in out.plan.proposals)
    assert out.projected_trips["T1"].status == TripStatus.CANCELLED
    assert out.projected_trips["T2"].reserved_seats == 3  # 1 kept + 2 reassigned


def test_multiple_simultaneous_disruptions_and_capacity_reduction_priority() -> None:
    t1 = _trip("T1", dep_min=10, seats=4, reserved_seats=3, wc=1, reserved_wc=1)
    t2 = _trip("T2", dep_min=15, seats=4, reserved_seats=1)
    t3 = _trip("T3", dep_min=20, seats=2, reserved_seats=0)
    b_wc = _booking("B-WC", wc_count=1, prio=PriorityTier.MEDICAL, cur_trip="T1")
    b_std1 = _booking("B-STD1", prio=PriorityTier.STANDARD, cur_trip="T1")
    b_std2 = _booking("B-STD2", prio=PriorityTier.STANDARD, cur_trip="T1")
    b_t2 = _booking("B-T2", max_wait=20, cur_trip="T2")  # breached by +30m delay (15+30=45>20)

    allocs = [
        _alloc("A-WC", "B-WC", "T1", wc_count=1),
        _alloc("A-S1", "B-STD1", "T1"),
        _alloc("A-S2", "B-STD2", "T1"),
        _alloc("A-T2", "B-T2", "T2"),
    ]
    events = [
        DisruptionEvent(
            disruption_id="D-CAP",
            event_type=DisruptionType.CAPACITY_REDUCED,
            trip_id="T1",
            vehicle_id="V-T1",
            producer_id="ops",
            idempotency_key="ops:cap",
            source_sequence=1,
            occurred_at=BASE,
            new_seat_capacity=1,
            new_wheelchair_capacity=1,
        ),
        DisruptionEvent(
            disruption_id="D-DELAY",
            event_type=DisruptionType.VEHICLE_DELAYED,
            trip_id="T2",
            vehicle_id="V-T2",
            producer_id="ops",
            idempotency_key="ops:delay",
            source_sequence=1,
            occurred_at=BASE,
            delay_seconds=1800,
        ),
    ]
    out = generate_recovery_plan(
        plan_id="PLAN-MULTI",
        trips={"T1": t1, "T2": t2, "T3": t3},
        bookings={"B-WC": b_wc, "B-STD1": b_std1, "B-STD2": b_std2, "B-T2": b_t2},
        allocations=allocs,
        events=events,
        now=BASE,
    )
    # Wheelchair medical passenger retained on T1; overflow + delay-breached moved to T3 (cap 2)
    assert out.preserved_allocation_ids == ("A-WC",)
    assert out.plan.affected_passenger_count == 3
    assert out.plan.fulfilled_count == 2
    assert out.plan.unassigned_count == 1
    assert out.plan.unassigned[0].reason_code == ReasonCode.CAPACITY_EXHAUSTED
    assert out.plan.is_feasible is True
    assert out.projected_trips["T3"].reserved_seats == 2


def test_vehicle_restoration_recovers_unassigned_passenger() -> None:
    t_cancelled = _trip("T-REST", dep_min=15, seats=0, status=TripStatus.CANCELLED, seq=1)
    # Override max_seat_capacity realistically
    t_cancelled = Trip(
        trip_id="T-REST",
        route_id="R1",
        vehicle_id="V-REST",
        stop_times=t_cancelled.stop_times,
        max_seat_capacity=10,
        effective_seat_capacity=0,
        status=TripStatus.CANCELLED,
        last_event_sequence=1,
        updated_at=BASE,
    )
    b_wait = _booking("B-WAIT", alloc_status=AllocationStatus.UNASSIGNED)
    restore = DisruptionEvent(
        disruption_id="D-RESTORE",
        event_type=DisruptionType.VEHICLE_RESTORED,
        trip_id="T-REST",
        vehicle_id="V-REST",
        producer_id="ops",
        idempotency_key="ops:restore",
        source_sequence=2,
        occurred_at=BASE,
    )
    out = generate_recovery_plan(
        plan_id="PLAN-RESTORE",
        trips={"T-REST": t_cancelled},
        bookings={"B-WAIT": b_wait},
        allocations=[],
        events=[restore],
        now=BASE,
    )
    assert out.projected_trips["T-REST"].status == TripStatus.RESTORED
    assert out.projected_trips["T-REST"].effective_seat_capacity == 10
    assert out.plan.fulfilled_count == 1
    assert out.plan.proposals[0].to_trip_id == "T-REST"


def test_unsplittable_group_never_split() -> None:
    t1 = _trip("T1", dep_min=10, seats=2)
    t2 = _trip("T2", dep_min=15, seats=2)
    group = _booking("B-GRP", party_size=3)  # Total free seats = 4, but NO single trip fits 3!

    out = optimize_assignments([group], [t1, t2], now=BASE)
    assert len(out.proposals) == 0
    assert len(out.unassigned) == 1
    assert out.unassigned[0].reason_code == ReasonCode.GROUP_CAPACITY_INSUFFICIENT
    assert out.optimization_method == OptimizationMethod.HEURISTIC_GROUP_DUAL_RESOURCE
    assert out.is_globally_optimal is False


def test_duplicate_and_stale_recovery_events_ignored() -> None:
    t1 = _trip("T1", dep_min=10, seats=5, reserved_seats=1, seq=5)
    b1 = _booking("B1", cur_trip="T1")
    a1 = _alloc("A1", "B1", "T1")

    ev_orig = DisruptionEvent(
        disruption_id="D-1",
        event_type=DisruptionType.VEHICLE_CANCELLED,
        trip_id="T1",
        vehicle_id="V-T1",
        producer_id="ops",
        idempotency_key="same-key",
        source_sequence=6,
        occurred_at=BASE,
    )
    ev_dup = DisruptionEvent(
        disruption_id="D-1-DUP",
        event_type=DisruptionType.VEHICLE_CANCELLED,
        trip_id="T1",
        vehicle_id="V-T1",
        producer_id="ops",
        idempotency_key="same-key",
        source_sequence=6,
        occurred_at=BASE,
    )
    ev_stale = DisruptionEvent(
        disruption_id="D-STALE",
        event_type=DisruptionType.VEHICLE_DELAYED,
        trip_id="T1",
        vehicle_id="V-T1",
        producer_id="ops",
        idempotency_key="stale-key",
        source_sequence=4,  # <= existing trip seq=5
        occurred_at=BASE,
        delay_seconds=600,
    )
    out = generate_recovery_plan(
        plan_id="PLAN-DUP",
        trips={"T1": t1},
        bookings={"B1": b1},
        allocations=[a1],
        events=[ev_orig, ev_dup, ev_stale],
        now=BASE,
    )
    assert out.applied_event_ids == ("D-1",)
    assert set(out.ignored_event_ids) == {"D-1-DUP", "D-STALE"}


def test_deterministic_repeated_optimization_and_no_duplicates() -> None:
    trips = [_trip("T1", 10, seats=3), _trip("T2", 15, seats=3), _trip("T3", 20, seats=2, wc=1)]
    bookings = [
        _booking(f"B{i}", earliest_min=i % 5, wc_count=(1 if i == 0 else 0))
        for i in range(6)
    ]
    out1 = optimize_assignments(bookings, trips, now=BASE)
    out2 = optimize_assignments(list(reversed(bookings)), list(reversed(trips)), now=BASE)
    assert [(p.booking_id, p.to_trip_id) for p in out1.proposals] == [
        (p.booking_id, p.to_trip_id) for p in out2.proposals
    ]
    assigned_ids = [p.booking_id for p in out1.proposals]
    assert len(assigned_ids) == len(set(assigned_ids))


def test_time_budget_exhausted_returns_feasible_fallback() -> None:
    trips = [_trip("T1", 10, seats=5)]
    bookings = [_booking(f"B{i}") for i in range(5)]
    out = optimize_assignments(bookings, trips, now=BASE, time_budget_ms=0.0)
    assert out.time_budget_exceeded is True
    assert out.optimization_method == OptimizationMethod.TIME_BUDGET_FALLBACK
    assert out.is_globally_optimal is False
    assert len(out.proposals) == 0
    assert len(out.unassigned) == 5
    assert all(u.reason_code == ReasonCode.TIME_BUDGET_EXHAUSTED for u in out.unassigned)
