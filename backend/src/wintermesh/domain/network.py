"""Transit network graph entities: stops, routes, vehicles, and trips."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from wintermesh.domain.enums import (
    AccessibilityFeature,
    ConnectivityState,
    DataOrigin,
    TripStatus,
)
from wintermesh.domain.errors import CapacityExceededError, InvalidStateTransitionError


def require_utc(dt: datetime, field_name: str) -> None:
    """Ensure all domain timestamps are timezone-aware UTC datetimes."""
    if dt.tzinfo is None or dt.utcoffset() != timedelta(0):
        raise ValueError(f"{field_name} must be a timezone-aware UTC datetime.")


def require_non_empty(value: str, field_name: str) -> None:
    if not value or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string.")


@dataclass(frozen=True, slots=True)
class Stop:
    """A vertex in the transportation graph."""

    stop_id: str
    name: str
    lat: float
    lon: float
    is_heated_shelter: bool = False
    is_wheelchair_accessible: bool = True
    data_origin: DataOrigin = DataOrigin.SIMULATED

    def __post_init__(self) -> None:
        require_non_empty(self.stop_id, "stop_id")
        require_non_empty(self.name, "name")
        if not (-90.0 <= self.lat <= 90.0):
            raise ValueError(f"lat must be in [-90, 90], got {self.lat}.")
        if not (-180.0 <= self.lon <= 180.0):
            raise ValueError(f"lon must be in [-180, 180], got {self.lon}.")


@dataclass(frozen=True, slots=True)
class RouteStop:
    """An ordered stop entry along a Route."""

    stop_id: str
    sequence: int
    offset_seconds: int = 0

    def __post_init__(self) -> None:
        require_non_empty(self.stop_id, "stop_id")
        if self.sequence < 0:
            raise ValueError(f"sequence must be >= 0, got {self.sequence}.")
        if self.offset_seconds < 0:
            raise ValueError(f"offset_seconds must be >= 0, got {self.offset_seconds}.")


@dataclass(frozen=True, slots=True)
class Route:
    """An ordered corridor of stops shared by multiple scheduled trips."""

    route_id: str
    code: str
    name: str
    stops: tuple[RouteStop, ...]
    data_origin: DataOrigin = DataOrigin.SIMULATED

    def __post_init__(self) -> None:
        require_non_empty(self.route_id, "route_id")
        require_non_empty(self.code, "code")
        require_non_empty(self.name, "name")
        if len(self.stops) < 2:
            raise ValueError("Route must contain at least 2 stops.")
        seqs = [s.sequence for s in self.stops]
        if seqs != sorted(seqs) or len(seqs) != len(set(seqs)):
            raise ValueError("Route stops must have strictly increasing unique sequence values.")
        stop_ids = [s.stop_id for s in self.stops]
        if len(stop_ids) != len(set(stop_ids)):
            raise ValueError("MVP routes must not repeat the same stop_id within a single route.")

    def sequence_of(self, stop_id: str) -> int | None:
        for rs in self.stops:
            if rs.stop_id == stop_id:
                return rs.sequence
        return None


@dataclass(frozen=True, slots=True)
class Vehicle:
    """A physical transit vehicle with capacity and accessibility capabilities."""

    vehicle_id: str
    label: str
    seat_capacity: int
    wheelchair_capacity: int = 0
    features: frozenset[AccessibilityFeature] = field(default_factory=frozenset)
    connectivity_state: ConnectivityState = ConnectivityState.ONLINE
    last_telemetry_sequence: int = 0
    last_seen_at: datetime | None = None
    data_origin: DataOrigin = DataOrigin.SIMULATED
    version: int = 1

    def __post_init__(self) -> None:
        require_non_empty(self.vehicle_id, "vehicle_id")
        require_non_empty(self.label, "label")
        if self.seat_capacity < 0:
            raise ValueError(f"seat_capacity must be >= 0, got {self.seat_capacity}.")
        if self.wheelchair_capacity < 0:
            raise ValueError(
                f"wheelchair_capacity must be >= 0, got {self.wheelchair_capacity}."
            )
        if self.wheelchair_capacity > 0 and AccessibilityFeature.WHEELCHAIR not in self.features:
            raise ValueError(
                "Vehicle with wheelchair_capacity > 0 must include AccessibilityFeature.WHEELCHAIR."
            )
        if self.last_telemetry_sequence < 0:
            raise ValueError("last_telemetry_sequence must be >= 0.")
        if self.last_seen_at is not None:
            require_utc(self.last_seen_at, "last_seen_at")
        if self.version < 1:
            raise ValueError("version must be >= 1.")


@dataclass(frozen=True, slots=True)
class TripStop:
    """Scheduled arrival/departure and active delay at a single stop of a Trip."""

    stop_id: str
    sequence: int
    scheduled_arrival: datetime
    scheduled_departure: datetime
    delay_seconds: int = 0

    def __post_init__(self) -> None:
        require_non_empty(self.stop_id, "stop_id")
        if self.sequence < 0:
            raise ValueError(f"sequence must be >= 0, got {self.sequence}.")
        require_utc(self.scheduled_arrival, "scheduled_arrival")
        require_utc(self.scheduled_departure, "scheduled_departure")
        if self.scheduled_departure < self.scheduled_arrival:
            raise ValueError("scheduled_departure cannot precede scheduled_arrival.")
        if self.delay_seconds < 0:
            raise ValueError("delay_seconds must be >= 0.")

    @property
    def effective_arrival(self) -> datetime:
        return self.scheduled_arrival + timedelta(seconds=self.delay_seconds)

    @property
    def effective_departure(self) -> datetime:
        return self.scheduled_departure + timedelta(seconds=self.delay_seconds)


@dataclass(frozen=True, slots=True)
class Trip:
    """A concrete scheduled run of a Route by a Vehicle with capacity tracking."""

    trip_id: str
    route_id: str
    vehicle_id: str
    stop_times: tuple[TripStop, ...]
    max_seat_capacity: int
    effective_seat_capacity: int
    reserved_seats: int = 0
    max_wheelchair_capacity: int = 0
    effective_wheelchair_capacity: int = 0
    reserved_wheelchair: int = 0
    vehicle_features: frozenset[AccessibilityFeature] = field(default_factory=frozenset)
    status: TripStatus = TripStatus.SCHEDULED
    delay_seconds: int = 0
    weather_risk: float = 0.0
    connectivity_state: ConnectivityState = ConnectivityState.ONLINE
    last_event_sequence: int = 0
    version: int = 1
    data_origin: DataOrigin = DataOrigin.SIMULATED
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def __post_init__(self) -> None:
        require_non_empty(self.trip_id, "trip_id")
        require_non_empty(self.route_id, "route_id")
        require_non_empty(self.vehicle_id, "vehicle_id")
        if len(self.stop_times) < 2:
            raise ValueError("Trip must have at least 2 stop_times.")
        seqs = [st.sequence for st in self.stop_times]
        if seqs != sorted(seqs) or len(seqs) != len(set(seqs)):
            raise ValueError("Trip stop_times must have strictly increasing unique sequences.")
        for prev_stop, curr_stop in zip(self.stop_times, self.stop_times[1:]):
            if curr_stop.scheduled_arrival < prev_stop.scheduled_departure:
                raise ValueError(
                    f"Trip {self.trip_id} has overlapping stop times between "
                    f"{prev_stop.stop_id} and {curr_stop.stop_id}."
                )
        if self.max_seat_capacity < 0 or self.max_wheelchair_capacity < 0:
            raise ValueError("max capacity values must be >= 0.")
        if not (0 <= self.effective_seat_capacity <= self.max_seat_capacity):
            raise ValueError(
                f"effective_seat_capacity ({self.effective_seat_capacity}) must be in "
                f"[0, {self.max_seat_capacity}]."
            )
        if not (0 <= self.effective_wheelchair_capacity <= self.max_wheelchair_capacity):
            raise ValueError(
                f"effective_wheelchair_capacity ({self.effective_wheelchair_capacity}) must be in "
                f"[0, {self.max_wheelchair_capacity}]."
            )
        if self.reserved_seats < 0 or self.reserved_wheelchair < 0:
            raise ValueError("reserved counts cannot be negative.")
        if self.delay_seconds < 0:
            raise ValueError("delay_seconds must be >= 0.")
        if not (0.0 <= self.weather_risk <= 1.0):
            raise ValueError(f"weather_risk must be in [0.0, 1.0], got {self.weather_risk}.")
        if self.last_event_sequence < 0:
            raise ValueError("last_event_sequence must be >= 0.")
        if self.version < 1:
            raise ValueError("version must be >= 1.")
        require_utc(self.updated_at, "updated_at")

    @property
    def available_seats(self) -> int:
        if not self.status.is_bookable:
            return 0
        return max(0, self.effective_seat_capacity - self.reserved_seats)

    @property
    def available_wheelchair(self) -> int:
        if not self.status.is_bookable:
            return 0
        return max(0, self.effective_wheelchair_capacity - self.reserved_wheelchair)

    @property
    def is_over_capacity(self) -> bool:
        return (
            self.reserved_seats > self.effective_seat_capacity
            or self.reserved_wheelchair > self.effective_wheelchair_capacity
        )

    @property
    def occupancy_ratio(self) -> float:
        if self.effective_seat_capacity == 0:
            return 1.0
        return min(1.0, self.reserved_seats / self.effective_seat_capacity)

    def reliability_score(self, *, stale_telemetry: bool = False) -> float:
        """Deterministic MVP reliability heuristic in [0.0, 1.0]."""
        delay_penalty = 0.35 * min((self.delay_seconds / 60.0) / 30.0, 1.0)
        stale_penalty = 0.25 if stale_telemetry else 0.0
        weather_penalty = 0.20 * self.weather_risk
        offline_penalty = (
            0.20
            if self.connectivity_state == ConnectivityState.OFFLINE
            else (0.08 if self.connectivity_state == ConnectivityState.DEGRADED else 0.0)
        )
        return max(0.0, min(1.0, 1.0 - delay_penalty - stale_penalty - weather_penalty - offline_penalty))

    def get_stop_time(self, stop_id: str) -> TripStop | None:
        for st in self.stop_times:
            if st.stop_id == stop_id:
                return st
        return None

    def serves_od(self, origin_stop_id: str, destination_stop_id: str) -> bool:
        origin = self.get_stop_time(origin_stop_id)
        dest = self.get_stop_time(destination_stop_id)
        return origin is not None and dest is not None and origin.sequence < dest.sequence

    def reserve(self, seats: int, wheelchair: int = 0) -> None:
        """Validate reservation guard without mutating (returns or raises)."""
        if not self.status.is_bookable:
            raise InvalidStateTransitionError(
                f"Cannot reserve seats on trip {self.trip_id} in status {self.status}."
            )
        if seats <= 0 or wheelchair < 0:
            raise ValueError("seats must be > 0 and wheelchair must be >= 0.")
        if self.reserved_seats + seats > self.effective_seat_capacity:
            raise CapacityExceededError(
                f"Trip {self.trip_id} lacks {seats} seat(s) (available: {self.available_seats}).",
                details={
                    "trip_id": self.trip_id,
                    "requested_seats": seats,
                    "available_seats": self.available_seats,
                },
            )
        if self.reserved_wheelchair + wheelchair > self.effective_wheelchair_capacity:
            raise CapacityExceededError(
                f"Trip {self.trip_id} lacks {wheelchair} wheelchair bay(s) "
                f"(available: {self.available_wheelchair}).",
                details={
                    "trip_id": self.trip_id,
                    "requested_wheelchair": wheelchair,
                    "available_wheelchair": self.available_wheelchair,
                },
            )
