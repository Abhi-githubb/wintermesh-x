"""In-memory transportation graph with direct-trip feasibility lookup (MVP)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from wintermesh.domain.network import Route, Stop, Trip, Vehicle
from wintermesh.domain.passenger import PassengerBooking


@dataclass
class TransitGraph:
    """Graph view over stops, routes, vehicles, and scheduled trips.

    MVP supports direct trips serving (origin_stop_id -> destination_stop_id).
    Multi-transfer path expansion can be layered over `stop_to_trips` in Phase 5.
    """

    stops: dict[str, Stop] = field(default_factory=dict)
    routes: dict[str, Route] = field(default_factory=dict)
    vehicles: dict[str, Vehicle] = field(default_factory=dict)
    trips: dict[str, Trip] = field(default_factory=dict)
    _stop_to_trip_ids: dict[str, list[str]] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        self._rebuild_index()

    def _rebuild_index(self) -> None:
        self._stop_to_trip_ids.clear()
        for trip in self.trips.values():
            for st in trip.stop_times:
                self._stop_to_trip_ids.setdefault(st.stop_id, []).append(trip.trip_id)

    def add_stop(self, stop: Stop) -> None:
        self.stops[stop.stop_id] = stop

    def add_route(self, route: Route) -> None:
        self.routes[route.route_id] = route

    def add_vehicle(self, vehicle: Vehicle) -> None:
        self.vehicles[vehicle.vehicle_id] = vehicle

    def add_trip(self, trip: Trip) -> None:
        self.trips[trip.trip_id] = trip
        self._rebuild_index()

    def find_direct_candidate_trips(
        self,
        booking: PassengerBooking,
        *,
        now: datetime,
        exclude_trip_ids: set[str] | None = None,
    ) -> list[Trip]:
        """Return all feasible direct trips matching OD, time window, features, and capacity."""
        excluded = exclude_trip_ids or set()
        earliest_allowed = max(now, booking.earliest_departure)
        latest_allowed = booking.earliest_departure + timedelta(minutes=booking.max_wait_minutes)

        candidates: list[Trip] = []
        for trip_id in self._stop_to_trip_ids.get(booking.origin_stop_id, []):
            if trip_id in excluded:
                continue
            trip = self.trips[trip_id]
            if not trip.status.is_bookable:
                continue
            origin_st = trip.get_stop_time(booking.origin_stop_id)
            dest_st = trip.get_stop_time(booking.destination_stop_id)
            if origin_st is None or dest_st is None or origin_st.sequence >= dest_st.sequence:
                continue
            eff_dep = origin_st.effective_departure
            if eff_dep < earliest_allowed or eff_dep > latest_allowed:
                continue
            if not booking.required_features.issubset(trip.vehicle_features):
                continue
            if trip.available_seats < booking.party_size:
                continue
            if trip.available_wheelchair < booking.wheelchair_count:
                continue
            candidates.append(trip)

        # Deterministic sort by effective departure then trip_id
        candidates.sort(
            key=lambda t: (t.get_stop_time(booking.origin_stop_id).effective_departure, t.trip_id)  # type: ignore[union-attr]
        )
        return candidates
