"""Feasibility Engine for WinterMesh X.

Evaluates every hard constraint between a PassengerBooking and a Trip without
mutating state, returning structured compatibility results and exact rejection
ReasonCodes for explainability and unassigned passenger escalations.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from wintermesh.domain.enums import AccessibilityFeature, ReasonCode
from wintermesh.domain.network import Trip, TripStop
from wintermesh.domain.passenger import PassengerBooking


@dataclass(frozen=True, slots=True)
class FeasibilityResult:
    """Outcome of checking whether a PassengerBooking can board a Trip."""

    is_feasible: bool
    reason_code: ReasonCode | None = None
    detail: str = ""
    origin_stop: TripStop | None = None
    dest_stop: TripStop | None = None
    wait_minutes: float = 0.0
    delay_seconds: int = 0
    is_reassignment: bool = False
    uses_protected_accessible_capacity: bool = False


def check_trip_feasibility(
    booking: PassengerBooking,
    trip: Trip,
    *,
    now: datetime,
    available_seats: int | None = None,
    available_wheelchair: int | None = None,
    current_trip_id: str | None = None,
    exclude_trip_ids: set[str] | None = None,
) -> FeasibilityResult:
    """Validate all 8 hard feasibility rules for (booking, trip).

    Checks:
      1. Operational trip status (cancelled/out-of-service/completed excluded)
      2. Stop compatibility (origin and destination exist in forward order)
      3. Scheduled/effective departure window (>= max(now, earliest_departure))
      4. Maximum waiting time (<= earliest_departure + max_wait_minutes)
      5. Required vehicle features (subset check)
      6. Group size / available seats (unsplittable whole party)
      7. Wheelchair bay capacity
      8. Accessible-capacity protection metadata (tagged for optimizer priority)
    """
    if exclude_trip_ids and trip.trip_id in exclude_trip_ids:
        return FeasibilityResult(False, ReasonCode.TRIP_UNAVAILABLE, "Trip excluded by recovery policy.")

    # 1. Operational status
    if not trip.status.is_bookable:
        return FeasibilityResult(
            False,
            ReasonCode.TRIP_UNAVAILABLE,
            f"Trip {trip.trip_id} status is {trip.status} (not bookable).",
        )

    # 2. Stop compatibility & forward order
    origin_st = trip.get_stop_time(booking.origin_stop_id)
    dest_st = trip.get_stop_time(booking.destination_stop_id)
    if origin_st is None or dest_st is None or origin_st.sequence >= dest_st.sequence:
        return FeasibilityResult(
            False,
            ReasonCode.NO_FEASIBLE_DIRECT_TRIP,
            f"Trip {trip.trip_id} does not serve {booking.origin_stop_id} -> {booking.destination_stop_id}.",
        )

    # 3. Departure time not expired / not before passenger earliest departure
    eff_dep = origin_st.effective_departure
    if eff_dep < now:
        return FeasibilityResult(
            False,
            ReasonCode.EXPIRED_DEPARTURE_WINDOW,
            f"Trip {trip.trip_id} already departed at {eff_dep.isoformat()}.",
        )
    if eff_dep < booking.earliest_departure:
        return FeasibilityResult(
            False,
            ReasonCode.EXPIRED_DEPARTURE_WINDOW,
            f"Trip {trip.trip_id} departs before booking earliest_departure.",
        )

    # 4. Maximum waiting time window
    latest_allowed = booking.earliest_departure + timedelta(minutes=booking.max_wait_minutes)
    if eff_dep > latest_allowed:
        return FeasibilityResult(
            False,
            ReasonCode.WAIT_WINDOW_EXCEEDED,
            f"Trip {trip.trip_id} exceeds max_wait_minutes={booking.max_wait_minutes}.",
        )

    # 5. Required vehicle features
    if not booking.required_features.issubset(trip.vehicle_features):
        missing = sorted(f.value for f in (booking.required_features - trip.vehicle_features))
        return FeasibilityResult(
            False,
            ReasonCode.FEATURE_MISMATCH,
            f"Trip {trip.trip_id} missing required features: {missing}.",
        )

    # 6. Seat capacity / unsplittable group size
    rem_seats = trip.available_seats if available_seats is None else available_seats
    if rem_seats < booking.party_size:
        reason = (
            ReasonCode.GROUP_CAPACITY_INSUFFICIENT
            if booking.party_size > 1
            else ReasonCode.CAPACITY_EXHAUSTED
        )
        return FeasibilityResult(
            False,
            reason,
            f"Trip {trip.trip_id} has {rem_seats} seat(s) left; need {booking.party_size}.",
        )

    # 7. Wheelchair bay capacity
    rem_wc = trip.available_wheelchair if available_wheelchair is None else available_wheelchair
    if rem_wc < booking.wheelchair_count:
        return FeasibilityResult(
            False,
            ReasonCode.WHEELCHAIR_CAPACITY_EXHAUSTED,
            f"Trip {trip.trip_id} has {rem_wc} wheelchair bay(s) left; need {booking.wheelchair_count}.",
        )

    wait_seconds = max(0, int(round((eff_dep - booking.earliest_departure).total_seconds())))
    is_reassignment = current_trip_id is not None and current_trip_id != trip.trip_id

    # 8. Flag when an unrestricted passenger would consume a trip holding wheelchair capacity
    is_unrestricted = (
        booking.wheelchair_count == 0
        and AccessibilityFeature.WHEELCHAIR not in booking.required_features
    )
    uses_protected_accessible = (
        is_unrestricted
        and AccessibilityFeature.WHEELCHAIR in trip.vehicle_features
        and rem_wc > 0
    )

    return FeasibilityResult(
        is_feasible=True,
        origin_stop=origin_st,
        dest_stop=dest_st,
        wait_minutes=wait_seconds / 60.0,
        delay_seconds=wait_seconds,
        is_reassignment=is_reassignment,
        uses_protected_accessible_capacity=uses_protected_accessible,
    )


def summarize_unassigned_reason(
    results: list[FeasibilityResult],
) -> tuple[ReasonCode, str]:
    """Choose the most informative escalation ReasonCode across rejected candidate trips."""
    if not results:
        return (
            ReasonCode.NO_FEASIBLE_DIRECT_TRIP,
            "No candidate trips serve the requested origin-destination corridor.",
        )

    codes = {r.reason_code for r in results if r.reason_code is not None}
    # Priority order reports actionable resource/constraint failures before generic absence
    priority_order = [
        (ReasonCode.WHEELCHAIR_CAPACITY_EXHAUSTED, "Compatible accessible trips have no wheelchair bays left."),
        (ReasonCode.GROUP_CAPACITY_INSUFFICIENT, "No compatible trip has enough contiguous seats for the whole group."),
        (ReasonCode.CAPACITY_EXHAUSTED, "All compatible trips are at full seat capacity."),
        (ReasonCode.FEATURE_MISMATCH, "Available trips lack required passenger accessibility features."),
        (ReasonCode.WAIT_WINDOW_EXCEEDED, "Compatible trips exceed the passenger maximum waiting time."),
        (ReasonCode.EXPIRED_DEPARTURE_WINDOW, "Candidate trips have already departed or depart too early."),
        (ReasonCode.TRIP_UNAVAILABLE, "Candidate trips are cancelled or out of service."),
    ]
    for code, detail in priority_order:
        if code in codes:
            return code, detail
    return (
        ReasonCode.NO_FEASIBLE_DIRECT_TRIP,
        "No feasible direct trip satisfies all hard constraints.",
    )
