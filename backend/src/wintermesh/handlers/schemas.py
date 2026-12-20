"""Pydantic v2 API request/response schemas aligned with docs/API_CONTRACT.md."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from wintermesh.domain.enums import (
    AccessibilityFeature,
    DataOrigin,
    DisruptionType,
    PriorityTier,
)


class StopRequest(BaseModel):
    stop_id: str
    name: str
    lat: float = Field(ge=-90.0, le=90.0)
    lon: float = Field(ge=-180.0, le=180.0)
    is_heated_shelter: bool = False
    is_wheelchair_accessible: bool = True
    data_origin: DataOrigin = DataOrigin.LIVE_REPORTED


class RouteStopInput(BaseModel):
    stop_id: str
    sequence: int = Field(ge=0)
    offset_seconds: int = Field(ge=0, default=0)


class RouteRequest(BaseModel):
    route_id: str
    code: str
    name: str
    stops: list[RouteStopInput] = Field(min_length=2)
    data_origin: DataOrigin = DataOrigin.LIVE_REPORTED


class VehicleRequest(BaseModel):
    vehicle_id: str
    label: str
    seat_capacity: int = Field(ge=0)
    wheelchair_capacity: int = Field(ge=0, default=0)
    features: list[AccessibilityFeature] = Field(default_factory=list)
    data_origin: DataOrigin = DataOrigin.LIVE_REPORTED


class TripStopInput(BaseModel):
    stop_id: str
    sequence: int = Field(ge=0)
    scheduled_arrival: datetime
    scheduled_departure: datetime
    delay_seconds: int = Field(ge=0, default=0)


class TripRequest(BaseModel):
    trip_id: str
    route_id: str
    vehicle_id: str
    stop_times: list[TripStopInput] = Field(min_length=2)
    max_seat_capacity: int = Field(ge=0)
    effective_seat_capacity: int = Field(ge=0)
    max_wheelchair_capacity: int = Field(ge=0, default=0)
    effective_wheelchair_capacity: int = Field(ge=0, default=0)
    vehicle_features: list[AccessibilityFeature] = Field(default_factory=list)
    weather_risk: float = Field(ge=0.0, le=1.0, default=0.0)
    data_origin: DataOrigin = DataOrigin.LIVE_REPORTED


class BookingRequest(BaseModel):
    booking_id: str | None = None
    passenger_ref: str
    origin_stop_id: str
    destination_stop_id: str
    preferred_trip_id: str | None = None
    party_size: int = Field(ge=1, default=1)
    wheelchair_count: int = Field(ge=0, default=0)
    required_features: list[AccessibilityFeature] = Field(default_factory=list)
    priority_tier: PriorityTier = PriorityTier.STANDARD
    earliest_departure: datetime
    max_wait_minutes: int = Field(ge=0, default=60)
    data_origin: DataOrigin = DataOrigin.LIVE_REPORTED


class DisruptionRequest(BaseModel):
    event_type: DisruptionType
    trip_id: str
    vehicle_id: str
    producer_id: str | None = None
    source_sequence: int = Field(ge=1)
    occurred_at: datetime
    delay_seconds: int = Field(ge=0, default=0)
    new_seat_capacity: int | None = Field(ge=0, default=None)
    new_wheelchair_capacity: int | None = Field(ge=0, default=None)
    reason: str = ""
    is_offline_replay: bool = False
    expected_trip_version: int | None = Field(ge=1, default=None)
    data_origin: DataOrigin = DataOrigin.LIVE_REPORTED
    auto_replan: bool = True


class DriverTripUpdateRequest(BaseModel):
    event_type: DisruptionType
    vehicle_id: str
    source_sequence: int = Field(ge=1)
    occurred_at: datetime
    delay_seconds: int = Field(ge=0, default=0)
    new_seat_capacity: int | None = Field(ge=0, default=None)
    new_wheelchair_capacity: int | None = Field(ge=0, default=None)
    reason: str = ""
    expected_trip_version: int | None = Field(ge=1, default=None)
    data_origin: DataOrigin = DataOrigin.LIVE_REPORTED


class PlanCommitRequest(BaseModel):
    operator_note: str = ""


class PlanRejectRequest(BaseModel):
    reason: str


class DriverSyncEventInput(BaseModel):
    event_id: str
    idempotency_key: str
    producer_id: str
    vehicle_id: str
    trip_id: str
    source_sequence: int = Field(ge=1)
    event_type: DisruptionType
    occurred_at: datetime
    delay_seconds: int = Field(ge=0, default=0)
    new_seat_capacity: int | None = Field(ge=0, default=None)
    new_wheelchair_capacity: int | None = Field(ge=0, default=None)
    reason: str = ""
    is_offline_replay: bool = True
    data_origin: DataOrigin = DataOrigin.LIVE_REPORTED


class DriverSyncBatchRequest(BaseModel):
    device_id: str
    submitted_at: datetime | None = None
    events: list[DriverSyncEventInput] = Field(max_length=25)


class SeedRequest(BaseModel):
    seed: int = 2026
    num_stops: int = Field(ge=4, le=50, default=12)
    num_vehicles: int = Field(ge=4, le=100, default=16)
    num_bookings: int = Field(ge=10, le=1000, default=80)
    force_refresh: bool = False


def serialize_entity(obj: Any) -> Any:
    """Clean JSON-safe serializer for pure domain dataclasses."""
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, (set, frozenset)):
        return sorted(serialize_entity(x) for x in obj)
    if isinstance(obj, tuple):
        return [serialize_entity(x) for x in obj]
    if isinstance(obj, list):
        return [serialize_entity(x) for x in obj]
    if isinstance(obj, dict):
        return {str(k): serialize_entity(v) for k, v in obj.items()}
    if hasattr(obj, "value") and isinstance(obj.value, str):
        return obj.value
    if hasattr(obj, "__slots__"):
        return {slot: serialize_entity(getattr(obj, slot)) for slot in obj.__slots__}
    return obj
