"""Concurrency tests proving zero overbooking under high contention.

Scenario (required specification):
  - Vehicle capacity: 40 seats
  - Concurrent passenger reservation attempts: 100
  - Expected successful allocations: 40
  - Expected rejected requests: 60
  - Maximum seat usage: 40
  - Overbooking violations: 0

Executed against thread-safe transactional `InMemoryRepository` (Docker Desktop
daemon is unavailable in this environment; same conditional-write semantics as
`DynamoDBRepository`).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

import pytest

from wintermesh.application import ActorContext, ActorRole, WinterMeshService
from wintermesh.domain import (
    CapacityExceededError,
    PassengerBooking,
    Trip,
    TripStop,
    check_all_invariants,
)
from wintermesh.infrastructure import InMemoryRepository

pytestmark = pytest.mark.concurrency

BASE = datetime(2026, 12, 19, 8, 0, tzinfo=timezone.utc)
OP = ActorContext(actor_id="op-conc", role=ActorRole.OPERATOR, auth_mode="DEV_LOCAL")


def test_100_concurrent_reservations_for_40_seat_vehicle() -> None:
    repo = InMemoryRepository()
    svc = WinterMeshService(repo, clock=lambda: BASE)
    t0 = BASE + timedelta(minutes=15)
    trip = Trip(
        trip_id="TRIP-40",
        route_id="R-CONC",
        vehicle_id="VEH-40",
        stop_times=(
            TripStop("A", 0, t0, t0),
            TripStop("B", 1, t0 + timedelta(minutes=20), t0 + timedelta(minutes=21)),
        ),
        max_seat_capacity=40,
        effective_seat_capacity=40,
        updated_at=BASE,
    )
    svc.register_trip(OP, trip)

    def _attempt(i: int) -> bool:
        booking = PassengerBooking(
            booking_id=f"BK-C-{i:03d}",
            passenger_ref=f"PAX-{i:03d}",
            origin_stop_id="A",
            destination_stop_id="B",
            earliest_departure=BASE,
            max_wait_minutes=60,
            party_size=1,
            updated_at=BASE,
        )
        # Retry strictly on optimistic version conflict (simulating normal CAS client retry loop)
        for _ in range(120):
            try:
                svc.create_booking(
                    OP,
                    booking=booking,
                    preferred_trip_id="TRIP-40",
                    idempotency_key=f"conc-key-{i:03d}",
                )
                return True
            except CapacityExceededError:
                return False
            except Exception as exc:
                if "version mismatch" in str(exc).lower():
                    continue
                raise
        return False

    successes = 0
    rejections = 0
    with ThreadPoolExecutor(max_workers=25) as pool:
        futures = [pool.submit(_attempt, i) for i in range(100)]
        for fut in as_completed(futures):
            if fut.result():
                successes += 1
            else:
                rejections += 1

    final_trip = repo.get_trip("TRIP-40")
    assert final_trip is not None
    assert successes == 40
    assert rejections == 60
    assert final_trip.reserved_seats == 40
    assert final_trip.available_seats == 0

    violations = check_all_invariants(
        trips={"TRIP-40": final_trip},
        bookings={b.booking_id: b for b in repo.list_bookings()},
        allocations=repo.list_allocations(),
    )
    assert violations == []


def test_concurrent_capacity_reduction_never_allows_new_overbooking() -> None:
    repo = InMemoryRepository()
    svc = WinterMeshService(repo, clock=lambda: BASE)
    t0 = BASE + timedelta(minutes=15)
    svc.register_trip(
        OP,
        Trip(
            trip_id="TRIP-RED",
            route_id="R1",
            vehicle_id="V1",
            stop_times=(TripStop("A", 0, t0, t0), TripStop("B", 1, t0 + timedelta(minutes=10), t0 + timedelta(minutes=11))),
            max_seat_capacity=20,
            effective_seat_capacity=20,
            updated_at=BASE,
        ),
    )
    # Reduce capacity to 5 seats via disruption
    from wintermesh.domain import DisruptionEvent, DisruptionType

    svc.ingest_disruption(
        OP,
        event=DisruptionEvent(
            disruption_id="D-CAP5",
            event_type=DisruptionType.CAPACITY_REDUCED,
            trip_id="TRIP-RED",
            vehicle_id="V1",
            producer_id="ops",
            idempotency_key="cap5",
            source_sequence=1,
            occurred_at=BASE,
            new_seat_capacity=5,
        ),
        auto_replan=False,
    )

    def _try_book(i: int) -> bool:
        b = PassengerBooking(
            booking_id=f"BK-R-{i:02d}",
            passenger_ref=f"PAX-{i:02d}",
            origin_stop_id="A",
            destination_stop_id="B",
            earliest_departure=BASE,
            max_wait_minutes=60,
            updated_at=BASE,
        )
        for _ in range(30):
            try:
                svc.create_booking(OP, booking=b, preferred_trip_id="TRIP-RED", idempotency_key=f"rk-{i:02d}")
                return True
            except CapacityExceededError:
                return False
            except Exception as exc:
                if "version mismatch" in str(exc).lower():
                    continue
                raise
        return False

    with ThreadPoolExecutor(max_workers=10) as pool:
        outcomes = list(pool.map(_try_book, range(15)))

    assert sum(outcomes) == 5
    assert repo.get_trip("TRIP-RED").reserved_seats == 5
