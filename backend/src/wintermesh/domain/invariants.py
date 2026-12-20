"""Executable system invariant validators (INV-01 through INV-11).

These checks are used by unit tests, optimizer post-condition tests,
concurrency tests, and failure-injection tests to prove correctness.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable

from wintermesh.domain.enums import AllocationStatus
from wintermesh.domain.errors import InvariantViolationError
from wintermesh.domain.network import Trip, Vehicle
from wintermesh.domain.passenger import Allocation, PassengerBooking


def check_trip_capacity(
    trips: Iterable[Trip],
    vehicles: dict[str, Vehicle] | None = None,
) -> list[str]:
    """Verify INV-01 (no negative capacity), INV-02 (no overbooking), INV-03 (no negative load)."""
    violations: list[str] = []
    for trip in trips:
        if trip.effective_seat_capacity < 0 or trip.effective_wheelchair_capacity < 0:
            violations.append(f"INV-01: Trip {trip.trip_id} has negative effective capacity.")
        if trip.effective_seat_capacity > trip.max_seat_capacity:
            violations.append(
                f"INV-01: Trip {trip.trip_id} effective_seat_capacity exceeds max_seat_capacity."
            )
        if vehicles and trip.vehicle_id in vehicles:
            veh = vehicles[trip.vehicle_id]
            if trip.max_seat_capacity > veh.seat_capacity:
                violations.append(
                    f"INV-01: Trip {trip.trip_id} max_seat_capacity exceeds vehicle {veh.vehicle_id}."
                )
            if trip.max_wheelchair_capacity > veh.wheelchair_capacity:
                violations.append(
                    f"INV-01: Trip {trip.trip_id} max_wheelchair_capacity exceeds vehicle "
                    f"{veh.vehicle_id}."
                )
        if trip.reserved_seats < 0 or trip.reserved_wheelchair < 0:
            violations.append(f"INV-03: Trip {trip.trip_id} has negative reserved count.")
        if trip.reserved_seats > trip.effective_seat_capacity:
            violations.append(
                f"INV-02: Trip {trip.trip_id} overbooked seats "
                f"({trip.reserved_seats}/{trip.effective_seat_capacity})."
            )
        if trip.reserved_wheelchair > trip.effective_wheelchair_capacity:
            violations.append(
                f"INV-02: Trip {trip.trip_id} overbooked wheelchair bays "
                f"({trip.reserved_wheelchair}/{trip.effective_wheelchair_capacity})."
            )
    return violations


def check_no_double_booking(allocations: Iterable[Allocation]) -> list[str]:
    """Verify INV-04: each booking has at most one CONFIRMED allocation."""
    violations: list[str] = []
    active_by_booking: dict[str, list[str]] = defaultdict(list)
    for alloc in allocations:
        if alloc.status == AllocationStatus.CONFIRMED:
            active_by_booking[alloc.booking_id].append(alloc.allocation_id)
    for booking_id, alloc_ids in active_by_booking.items():
        if len(alloc_ids) > 1:
            violations.append(
                f"INV-04: Booking {booking_id} has multiple CONFIRMED allocations: {alloc_ids}."
            )
    return violations


def check_allocation_compatibility(
    allocations: Iterable[Allocation],
    bookings: dict[str, PassengerBooking],
    trips: dict[str, Trip],
) -> list[str]:
    """Verify INV-05 (OD compatibility), INV-06 (features), INV-07 (trip status), INV-08 (time)."""
    violations: list[str] = []
    for alloc in allocations:
        if alloc.status != AllocationStatus.CONFIRMED:
            continue
        trip = trips.get(alloc.trip_id)
        if trip is None:
            violations.append(
                f"INV-05: Confirmed allocation {alloc.allocation_id} references missing trip {alloc.trip_id}."
            )
            continue
        if not trip.status.is_bookable:
            violations.append(
                f"INV-07: Confirmed allocation {alloc.allocation_id} points to non-bookable "
                f"trip {trip.trip_id} (status={trip.status})."
            )
        origin_st = trip.get_stop_time(alloc.origin_stop_id)
        dest_st = trip.get_stop_time(alloc.destination_stop_id)
        if origin_st is None or dest_st is None or origin_st.sequence >= dest_st.sequence:
            violations.append(
                f"INV-05: Allocation {alloc.allocation_id} OD ({alloc.origin_stop_id} -> "
                f"{alloc.destination_stop_id}) incompatible with trip {trip.trip_id}."
            )
            continue
        booking = bookings.get(alloc.booking_id)
        if booking is None:
            violations.append(
                f"INV-05: Allocation {alloc.allocation_id} references missing booking {alloc.booking_id}."
            )
            continue
        if not booking.required_features.issubset(trip.vehicle_features):
            missing = sorted(booking.required_features - trip.vehicle_features)
            violations.append(
                f"INV-06: Booking {booking.booking_id} on trip {trip.trip_id} missing features: {missing}."
            )
        if origin_st.effective_departure < booking.earliest_departure:
            violations.append(
                f"INV-08: Allocation {alloc.allocation_id} departs ({origin_st.effective_departure}) "
                f"before booking earliest_departure ({booking.earliest_departure})."
            )
    return violations


def check_reservation_conservation(
    trips: Iterable[Trip],
    allocations: Iterable[Allocation],
) -> list[str]:
    """Verify INV-09: reserved_seats/wheelchair match exact sum of CONFIRMED allocations."""
    seat_sums: dict[str, int] = defaultdict(int)
    wc_sums: dict[str, int] = defaultdict(int)
    for alloc in allocations:
        if alloc.status == AllocationStatus.CONFIRMED:
            seat_sums[alloc.trip_id] += alloc.party_size
            wc_sums[alloc.trip_id] += alloc.wheelchair_count

    violations: list[str] = []
    for trip in trips:
        expected_seats = seat_sums.get(trip.trip_id, 0)
        expected_wc = wc_sums.get(trip.trip_id, 0)
        if trip.reserved_seats != expected_seats:
            violations.append(
                f"INV-09: Trip {trip.trip_id} reserved_seats={trip.reserved_seats} "
                f"does not match confirmed allocations sum={expected_seats}."
            )
        if trip.reserved_wheelchair != expected_wc:
            violations.append(
                f"INV-09: Trip {trip.trip_id} reserved_wheelchair={trip.reserved_wheelchair} "
                f"does not match confirmed allocations sum={expected_wc}."
            )
    return violations


def check_all_invariants(
    *,
    trips: dict[str, Trip],
    bookings: dict[str, PassengerBooking],
    allocations: Iterable[Allocation],
    vehicles: dict[str, Vehicle] | None = None,
    raise_on_error: bool = False,
) -> list[str]:
    """Run all core state invariants and optionally raise InvariantViolationError."""
    alloc_list = list(allocations)
    violations: list[str] = []
    violations.extend(check_trip_capacity(trips.values(), vehicles))
    violations.extend(check_no_double_booking(alloc_list))
    violations.extend(check_allocation_compatibility(alloc_list, bookings, trips))
    violations.extend(check_reservation_conservation(trips.values(), alloc_list))
    if raise_on_error and violations:
        raise InvariantViolationError(violations)
    return violations
