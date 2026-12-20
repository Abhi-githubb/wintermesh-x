"""Passenger booking and seat allocation domain models."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from wintermesh.domain.enums import (
    AccessibilityFeature,
    AllocationStatus,
    DataOrigin,
    PriorityTier,
    ReasonCode,
)
from wintermesh.domain.network import require_non_empty, require_utc


@dataclass(frozen=True, slots=True)
class PassengerBooking:
    """A passenger's journey request and current allocation status."""

    booking_id: str
    passenger_ref: str
    origin_stop_id: str
    destination_stop_id: str
    earliest_departure: datetime
    max_wait_minutes: int = 60
    party_size: int = 1
    wheelchair_count: int = 0
    required_features: frozenset[AccessibilityFeature] = field(default_factory=frozenset)
    priority_tier: PriorityTier = PriorityTier.STANDARD
    preferred_route_id: str | None = None
    allocation_status: AllocationStatus = AllocationStatus.UNASSIGNED
    current_trip_id: str | None = None
    current_allocation_id: str | None = None
    version: int = 1
    data_origin: DataOrigin = DataOrigin.SIMULATED
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def __post_init__(self) -> None:
        require_non_empty(self.booking_id, "booking_id")
        require_non_empty(self.passenger_ref, "passenger_ref")
        require_non_empty(self.origin_stop_id, "origin_stop_id")
        require_non_empty(self.destination_stop_id, "destination_stop_id")
        if self.origin_stop_id == self.destination_stop_id:
            raise ValueError("origin_stop_id and destination_stop_id must differ.")
        require_utc(self.earliest_departure, "earliest_departure")
        if self.max_wait_minutes < 0:
            raise ValueError("max_wait_minutes must be >= 0.")
        if self.party_size < 1:
            raise ValueError("party_size must be >= 1.")
        if not (0 <= self.wheelchair_count <= self.party_size):
            raise ValueError(
                f"wheelchair_count ({self.wheelchair_count}) must be in [0, party_size={self.party_size}]."
            )
        if self.wheelchair_count > 0 and AccessibilityFeature.WHEELCHAIR not in self.required_features:
            raise ValueError(
                "Booking with wheelchair_count > 0 must include AccessibilityFeature.WHEELCHAIR."
            )
        if self.version < 1:
            raise ValueError("version must be >= 1.")
        require_utc(self.updated_at, "updated_at")


@dataclass(frozen=True, slots=True)
class Allocation:
    """Binds a PassengerBooking to a concrete Trip stop span."""

    allocation_id: str
    booking_id: str
    trip_id: str
    origin_stop_id: str
    destination_stop_id: str
    origin_seq: int
    dest_seq: int
    party_size: int = 1
    wheelchair_count: int = 0
    status: AllocationStatus = AllocationStatus.CONFIRMED
    plan_id: str | None = None
    reason_code: ReasonCode | None = None
    data_origin: DataOrigin = DataOrigin.SIMULATED
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def __post_init__(self) -> None:
        require_non_empty(self.allocation_id, "allocation_id")
        require_non_empty(self.booking_id, "booking_id")
        require_non_empty(self.trip_id, "trip_id")
        require_non_empty(self.origin_stop_id, "origin_stop_id")
        require_non_empty(self.destination_stop_id, "destination_stop_id")
        if self.origin_seq < 0 or self.dest_seq <= self.origin_seq:
            raise ValueError(
                f"Invalid stop sequence span: origin_seq={self.origin_seq}, dest_seq={self.dest_seq}."
            )
        if self.party_size < 1:
            raise ValueError("party_size must be >= 1.")
        if not (0 <= self.wheelchair_count <= self.party_size):
            raise ValueError("wheelchair_count must be in [0, party_size].")
        require_utc(self.created_at, "created_at")
