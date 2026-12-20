"""Application ports (repository interfaces and shared DTOs).

Strictly pure Python — zero `boto3` or AWS SDK imports allowed here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from wintermesh.domain.enums import (
    DataOrigin,
    EventProcessingStatus,
    RecoveryPlanStatus,
)
from wintermesh.domain.events import DisruptionEvent
from wintermesh.domain.network import Route, Stop, Trip, Vehicle
from wintermesh.domain.passenger import Allocation, PassengerBooking
from wintermesh.domain.recovery import AuditRecord, ReassignmentProposal, RecoveryPlan


class NotFoundError(Exception):
    """Raised when a requested domain entity does not exist."""


class VersionConflictError(Exception):
    """Raised when optimistic concurrency version validation fails."""

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}


@dataclass(frozen=True, slots=True)
class IdempotencyLookupResult:
    """Stored outcome returned when an identical idempotency key + fingerprint is replayed."""

    status_code: int
    body: dict[str, Any]
    entity_id: str


@dataclass(frozen=True, slots=True)
class DisruptionPersistResult:
    """Outcome of atomically ingesting a disruption event."""

    disruption_id: str
    processing_status: EventProcessingStatus
    trip: Trip | None
    replayed: bool = False
    reason_code: str | None = None
    conflict_detected: bool = False
    server_revision: int | None = None
    stored_response: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class BookingPersistResult:
    """Outcome of atomically creating a passenger booking and optional reservation."""

    booking: PassengerBooking
    allocation: Allocation | None
    replayed: bool = False
    stored_response: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class ChunkCommitRequest:
    """Atomic unit of work for committing a slice of a RecoveryPlan."""

    plan_id: str
    chunk_index: int
    chunk_idempotency_key: str
    request_hash: str
    proposals: tuple[ReassignmentProposal, ...]
    expected_plan_version: int
    expected_trip_versions: dict[str, int]
    expected_booking_versions: dict[str, int]
    actor_id: str
    actor_role: str
    correlation_id: str
    now: datetime
    is_final_chunk: bool
    operator_note: str = ""
    data_origin: DataOrigin = DataOrigin.SIMULATED


@dataclass(frozen=True, slots=True)
class ChunkCommitResult:
    """Persisted outcome after attempting a single atomic chunk transaction."""

    chunk_index: int
    replayed: bool
    plan: RecoveryPlan
    committed_booking_ids: tuple[str, ...]
    committed_allocation_ids: tuple[str, ...]
    updated_trip_versions: dict[str, int]
    audit_id: str


@dataclass(frozen=True, slots=True)
class PlanCommitSummary:
    """Final status after executing all chunks of a RecoveryPlan commit.

    Note: A multi-chunk commit is NOT claimed to be globally atomic across all chunks.
    If chunk k fails after chunk k-1 succeeded, status is `PARTIALLY_COMMITTED` and
    calling commit again safely resumes only outstanding operations.
    """

    plan_id: str
    status: RecoveryPlanStatus
    is_globally_atomic: bool
    total_chunks: int
    chunks_committed: int
    committed_booking_ids: tuple[str, ...]
    pending_booking_ids: tuple[str, ...]
    failed_chunk_index: int | None = None
    error_code: str | None = None
    error_message: str | None = None
    audit_ids: tuple[str, ...] = field(default_factory=tuple)


class RepositoryPort(Protocol):
    """Persistence port implemented by InMemoryRepository and DynamoDBRepository."""

    # --- Network Entities ---
    def upsert_stop(self, stop: Stop) -> None: ...
    def list_stops(self) -> list[Stop]: ...
    def upsert_route(self, route: Route) -> None: ...
    def list_routes(self) -> list[Route]: ...
    def upsert_vehicle(self, vehicle: Vehicle) -> None: ...
    def get_vehicle(self, vehicle_id: str) -> Vehicle | None: ...
    def list_vehicles(self) -> list[Vehicle]: ...
    def register_trip(self, trip: Trip) -> None: ...
    def get_trip(self, trip_id: str) -> Trip | None: ...
    def list_trips(self) -> list[Trip]: ...
    def get_trip_producer_sequences(self, trip_id: str) -> dict[str, int]: ...

    # --- Bookings & Allocations ---
    def get_booking(self, booking_id: str) -> PassengerBooking | None: ...
    def list_bookings(self, *, trip_id: str | None = None) -> list[PassengerBooking]: ...
    def list_allocations(self, *, trip_id: str | None = None) -> list[Allocation]: ...
    def create_booking_atomic(
        self,
        *,
        booking: PassengerBooking,
        trip_id: str | None,
        allocation: Allocation | None,
        expected_trip_version: int | None,
        idempotency_key: str,
        request_hash: str,
        audit: AuditRecord,
        now: datetime,
    ) -> BookingPersistResult: ...
    def release_allocation_atomic(
        self,
        *,
        booking_id: str,
        idempotency_key: str,
        request_hash: str,
        audit: AuditRecord,
        now: datetime,
    ) -> tuple[PassengerBooking, bool]: ...

    # --- Disruptions & Authoritative Multi-Device Ordering ---
    def apply_disruption_atomic(
        self,
        *,
        event: DisruptionEvent,
        request_hash: str,
        expected_trip_version: int | None,
        audit: AuditRecord,
        now: datetime,
        max_stale_seconds: int = 900,
    ) -> DisruptionPersistResult: ...
    def list_disruptions(self) -> list[DisruptionEvent]: ...

    # --- Recovery Plans & Chunked Atomic Commit ---
    def save_recovery_plan(
        self,
        plan: RecoveryPlan,
        *,
        audit: AuditRecord | None = None,
    ) -> None: ...
    def get_recovery_plan(self, plan_id: str) -> RecoveryPlan | None: ...
    def list_recovery_plans(self, *, status: RecoveryPlanStatus | None = None) -> list[RecoveryPlan]: ...
    def get_plan_completed_booking_ids(self, plan_id: str) -> set[str]: ...
    def commit_plan_chunk_atomic(self, request: ChunkCommitRequest) -> ChunkCommitResult: ...
    def reject_recovery_plan(
        self,
        *,
        plan_id: str,
        actor_id: str,
        reason: str,
        audit: AuditRecord,
        now: datetime,
    ) -> RecoveryPlan: ...

    # --- Audit ---
    def append_audit_record(self, record: AuditRecord) -> None: ...
    def list_audit_records(
        self,
        *,
        date_prefix: str | None = None,
        entity_type: str | None = None,
        entity_id: str | None = None,
        data_origin: DataOrigin | None = None,
        limit: int = 100,
    ) -> list[AuditRecord]: ...
