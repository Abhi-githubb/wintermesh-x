"""Disruption events, vehicle telemetry, and offline driver sync envelopes."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from wintermesh.domain.enums import (
    ConnectivityState,
    DataOrigin,
    DisruptionType,
    EventProcessingStatus,
    SyncStatus,
)
from wintermesh.domain.network import require_non_empty, require_utc


@dataclass(frozen=True, slots=True)
class DisruptionEvent:
    """An idempotent, sequence-tracked winter transport disruption event."""

    disruption_id: str
    event_type: DisruptionType
    trip_id: str
    vehicle_id: str
    producer_id: str
    idempotency_key: str
    source_sequence: int
    occurred_at: datetime
    received_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    delay_seconds: int = 0
    new_seat_capacity: int | None = None
    new_wheelchair_capacity: int | None = None
    reason: str = ""
    is_offline_replay: bool = False
    data_origin: DataOrigin = DataOrigin.SIMULATED
    processing_status: EventProcessingStatus = EventProcessingStatus.APPLIED

    def __post_init__(self) -> None:
        require_non_empty(self.disruption_id, "disruption_id")
        require_non_empty(self.trip_id, "trip_id")
        require_non_empty(self.vehicle_id, "vehicle_id")
        require_non_empty(self.producer_id, "producer_id")
        require_non_empty(self.idempotency_key, "idempotency_key")
        if self.source_sequence < 1:
            raise ValueError("source_sequence must be >= 1.")
        require_utc(self.occurred_at, "occurred_at")
        require_utc(self.received_at, "received_at")
        if self.delay_seconds < 0:
            raise ValueError("delay_seconds must be >= 0.")
        if self.event_type == DisruptionType.VEHICLE_DELAYED and self.delay_seconds <= 0:
            raise ValueError("VEHICLE_DELAYED requires delay_seconds > 0.")
        if self.event_type == DisruptionType.CAPACITY_REDUCED:
            if self.new_seat_capacity is None and self.new_wheelchair_capacity is None:
                raise ValueError(
                    "CAPACITY_REDUCED requires new_seat_capacity and/or new_wheelchair_capacity."
                )
        if self.new_seat_capacity is not None and self.new_seat_capacity < 0:
            raise ValueError("new_seat_capacity must be >= 0.")
        if self.new_wheelchair_capacity is not None and self.new_wheelchair_capacity < 0:
            raise ValueError("new_wheelchair_capacity must be >= 0.")


@dataclass(frozen=True, slots=True)
class VehicleTelemetry:
    """Periodic vehicle status/connectivity update guarded by monotonic sequence numbers."""

    vehicle_id: str
    producer_id: str
    idempotency_key: str
    source_sequence: int
    recorded_at: datetime
    connectivity_state: ConnectivityState
    delay_seconds: int = 0
    lat: float | None = None
    lon: float | None = None
    data_origin: DataOrigin = DataOrigin.LIVE_REPORTED

    def __post_init__(self) -> None:
        require_non_empty(self.vehicle_id, "vehicle_id")
        require_non_empty(self.producer_id, "producer_id")
        require_non_empty(self.idempotency_key, "idempotency_key")
        if self.source_sequence < 1:
            raise ValueError("source_sequence must be >= 1.")
        require_utc(self.recorded_at, "recorded_at")
        if self.delay_seconds < 0:
            raise ValueError("delay_seconds must be >= 0.")
        if self.lat is not None and not (-90.0 <= self.lat <= 90.0):
            raise ValueError(f"lat must be in [-90, 90], got {self.lat}.")
        if self.lon is not None and not (-180.0 <= self.lon <= 180.0):
            raise ValueError(f"lon must be in [-180, 180], got {self.lon}.")


@dataclass(frozen=True, slots=True)
class DriverSyncEnvelope:
    """Represents a single event queued offline on a driver device."""

    event_id: str
    idempotency_key: str
    producer_id: str
    vehicle_id: str
    trip_id: str
    source_sequence: int
    event_type: DisruptionType
    occurred_at: datetime
    delay_seconds: int = 0
    new_seat_capacity: int | None = None
    new_wheelchair_capacity: int | None = None
    reason: str = ""
    is_offline_replay: bool = True
    sync_status: SyncStatus = SyncStatus.PENDING
    attempt_count: int = 0
    data_origin: DataOrigin = DataOrigin.LIVE_REPORTED

    def __post_init__(self) -> None:
        require_non_empty(self.event_id, "event_id")
        require_non_empty(self.idempotency_key, "idempotency_key")
        require_non_empty(self.producer_id, "producer_id")
        require_non_empty(self.vehicle_id, "vehicle_id")
        require_non_empty(self.trip_id, "trip_id")
        if self.source_sequence < 1:
            raise ValueError("source_sequence must be >= 1.")
        require_utc(self.occurred_at, "occurred_at")
        if self.attempt_count < 0:
            raise ValueError("attempt_count must be >= 0.")


@dataclass(frozen=True, slots=True)
class DriverSyncItemResult:
    """Per-event server acknowledgment returned by POST /v1/driver-sync/batch."""

    event_id: str
    idempotency_key: str
    status: EventProcessingStatus
    should_dequeue: bool
    reason_code: str | None = None
    server_trip_sequence: int | None = None
    disruption_id: str | None = None
