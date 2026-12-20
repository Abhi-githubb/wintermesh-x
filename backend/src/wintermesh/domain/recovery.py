"""Recovery plan recommendations, explainability costs, and immutable audit records."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from wintermesh.domain.enums import (
    AuditAction,
    DataOrigin,
    OptimizationMethod,
    ReasonCode,
    RecoveryPlanStatus,
)
from wintermesh.domain.network import require_non_empty, require_utc


@dataclass(frozen=True, slots=True)
class OptimizerWeights:
    """Configurable tie-break/diagnostic weights logged inside every RecoveryPlan.

    Note: The optimization engine enforces objectives **lexicographically**:
      A. Maximize fulfilled passengers under constraints (structural max-flow)
      B. Respect accessibility requirements & explicit priority policies
      C. Minimize total passenger delay
      D. Minimize unnecessary reassignment
    These weights remain available for explainable cost reporting and diagnostics.
    """

    wait_minute: float = 2.0
    arrival_delay_minute: float = 1.5
    route_change_penalty: float = 10.0
    unreliability_penalty: float = 25.0
    load_ratio_penalty: float = 5.0
    reassignment_penalty: float = 15.0
    accessibility_protection_penalty: float = 50.0

    def __post_init__(self) -> None:
        if any(
            v < 0
            for v in (
                self.wait_minute,
                self.arrival_delay_minute,
                self.route_change_penalty,
                self.unreliability_penalty,
                self.load_ratio_penalty,
                self.reassignment_penalty,
                self.accessibility_protection_penalty,
            )
        ):
            raise ValueError("Optimizer cost weights must be >= 0.")


@dataclass(frozen=True, slots=True)
class CostBreakdown:
    """Explainable decomposition of an assignment's objective cost."""

    wait_cost: float
    delay_cost: float
    route_change_cost: float
    reliability_cost: float
    load_cost: float
    reassignment_cost: float = 0.0
    accessibility_protection_cost: float = 0.0

    @property
    def total_cost(self) -> float:
        return (
            self.wait_cost
            + self.delay_cost
            + self.route_change_cost
            + self.reliability_cost
            + self.load_cost
            + self.reassignment_cost
            + self.accessibility_protection_cost
        )


@dataclass(frozen=True, slots=True)
class ReassignmentProposal:
    """A recommended (not yet committed) move of a PassengerBooking to a target Trip."""

    booking_id: str
    from_trip_id: str | None
    to_trip_id: str
    origin_stop_id: str
    destination_stop_id: str
    origin_seq: int
    dest_seq: int
    party_size: int
    wheelchair_count: int
    wait_minutes: float
    expected_departure: datetime
    cost_breakdown: CostBreakdown
    reason_code: ReasonCode

    def __post_init__(self) -> None:
        require_non_empty(self.booking_id, "booking_id")
        require_non_empty(self.to_trip_id, "to_trip_id")
        if self.origin_seq < 0 or self.dest_seq <= self.origin_seq:
            raise ValueError("Invalid stop sequence span on proposal.")
        if self.party_size < 1 or not (0 <= self.wheelchair_count <= self.party_size):
            raise ValueError("Invalid party/wheelchair counts on proposal.")
        if self.wait_minutes < 0:
            raise ValueError("wait_minutes must be >= 0.")
        require_utc(self.expected_departure, "expected_departure")


@dataclass(frozen=True, slots=True)
class UnassignedPassenger:
    """Explicit escalation record when no feasible direct alternative trip exists."""

    booking_id: str
    reason_code: ReasonCode
    detail: str


@dataclass(frozen=True, slots=True)
class RecoveryPlan:
    """Operator-reviewable passenger reassignment recommendation generated after a disruption.

    Pure planning output — generating a RecoveryPlan never mutates committed database state.
    """

    plan_id: str
    disruption_id: str | None
    proposals: tuple[ReassignmentProposal, ...]
    unassigned: tuple[UnassignedPassenger, ...]
    objective_score: float
    weights: OptimizerWeights
    trip_versions_snapshot: dict[str, int]
    status: RecoveryPlanStatus = RecoveryPlanStatus.PROPOSED
    requires_operator_approval: bool = True
    approved_by: str | None = None
    committed_allocation_ids: tuple[str, ...] = ()
    preserved_allocation_ids: tuple[str, ...] = ()
    network_snapshot_version: int = 1
    affected_passenger_count: int = 0
    reassigned_count: int = 0
    total_delay_minutes: float = 0.0
    capacity_utilization: float = 0.0
    execution_time_ms: float = 0.0
    optimization_method: OptimizationMethod = OptimizationMethod.EXACT_MCMF_UNIT_SEAT
    is_globally_optimal: bool = False
    is_feasible: bool = True
    validation_errors: tuple[str, ...] = ()
    time_budget_exceeded: bool = False
    data_origin: DataOrigin = DataOrigin.SIMULATED
    version: int = 1
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def __post_init__(self) -> None:
        require_non_empty(self.plan_id, "plan_id")
        if self.version < 1:
            raise ValueError("version must be >= 1.")
        if self.network_snapshot_version < 1:
            raise ValueError("network_snapshot_version must be >= 1.")
        if self.affected_passenger_count < 0:
            raise ValueError("affected_passenger_count must be >= 0.")
        if self.execution_time_ms < 0:
            raise ValueError("execution_time_ms must be >= 0.")
        if not (0.0 <= self.capacity_utilization <= 1.0):
            raise ValueError(
                f"capacity_utilization must be in [0.0, 1.0], got {self.capacity_utilization}."
            )
        require_utc(self.created_at, "created_at")
        require_utc(self.updated_at, "updated_at")
        proposal_ids = [p.booking_id for p in self.proposals]
        unassigned_ids = [u.booking_id for u in self.unassigned]
        if len(proposal_ids) != len(set(proposal_ids)):
            raise ValueError("RecoveryPlan contains duplicate booking_id in proposals.")
        if set(proposal_ids) & set(unassigned_ids):
            raise ValueError("Booking cannot appear in both proposals and unassigned lists.")

    @property
    def fulfilled_count(self) -> int:
        return len(self.proposals)

    @property
    def unassigned_count(self) -> int:
        return len(self.unassigned)


@dataclass(frozen=True, slots=True)
class AuditRecord:
    """Immutable append-only record of decisions, disruptions, and allocations."""

    audit_id: str
    action: AuditAction
    actor_id: str
    actor_role: str
    entity_type: str
    entity_id: str
    summary: str
    correlation_id: str
    data_origin: DataOrigin
    idempotency_key: str | None = None
    previous_audit_id: str | None = None
    details: dict[str, Any] = field(default_factory=dict)
    recorded_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def __post_init__(self) -> None:
        require_non_empty(self.audit_id, "audit_id")
        require_non_empty(self.actor_id, "actor_id")
        require_non_empty(self.actor_role, "actor_role")
        require_non_empty(self.entity_type, "entity_type")
        require_non_empty(self.entity_id, "entity_id")
        require_non_empty(self.summary, "summary")
        require_non_empty(self.correlation_id, "correlation_id")
        require_utc(self.recorded_at, "recorded_at")
