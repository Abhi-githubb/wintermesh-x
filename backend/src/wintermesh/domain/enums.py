"""Core domain enumerations for WinterMesh X."""

from enum import StrEnum


class DataOrigin(StrEnum):
    """Distinguishes simulated demo records from live user/device-reported updates."""

    SIMULATED = "SIMULATED"
    LIVE_REPORTED = "LIVE_REPORTED"


class AccessibilityFeature(StrEnum):
    """Vehicle capability and passenger requirement tags."""

    WHEELCHAIR = "WHEELCHAIR"
    HEATED_CABIN = "HEATED_CABIN"
    PRIORITY_BOARDING = "PRIORITY_BOARDING"
    MEDICAL_SUPPORT = "MEDICAL_SUPPORT"


class PriorityTier(StrEnum):
    """Passenger priority levels used in unserved-penalty and tie-breaking weights."""

    MEDICAL = "MEDICAL"
    ACCESSIBLE = "ACCESSIBLE"
    SENIOR_OR_YOUTH = "SENIOR_OR_YOUTH"
    STANDARD = "STANDARD"

    @property
    def penalty_weight(self) -> float:
        return {
            PriorityTier.MEDICAL: 4.0,
            PriorityTier.ACCESSIBLE: 2.5,
            PriorityTier.SENIOR_OR_YOUTH: 1.5,
            PriorityTier.STANDARD: 1.0,
        }[self]


class TripStatus(StrEnum):
    """Operational lifecycle of a scheduled transit trip."""

    SCHEDULED = "SCHEDULED"
    DELAYED = "DELAYED"
    RESTORED = "RESTORED"
    CANCELLED = "CANCELLED"
    OUT_OF_SERVICE = "OUT_OF_SERVICE"
    COMPLETED = "COMPLETED"

    @property
    def is_bookable(self) -> bool:
        return self in {TripStatus.SCHEDULED, TripStatus.DELAYED, TripStatus.RESTORED}


class ConnectivityState(StrEnum):
    """Observed connectivity state of a vehicle or driver device."""

    ONLINE = "ONLINE"
    DEGRADED = "DEGRADED"
    OFFLINE = "OFFLINE"


class AllocationStatus(StrEnum):
    """Lifecycle status of a passenger-to-trip seat allocation."""

    CONFIRMED = "CONFIRMED"
    NEEDS_REASSIGNMENT = "NEEDS_REASSIGNMENT"
    UNASSIGNED = "UNASSIGNED"
    SUPERSEDED = "SUPERSEDED"
    RELEASED = "RELEASED"


class DisruptionType(StrEnum):
    """Supported winter disruption events."""

    VEHICLE_CANCELLED = "VEHICLE_CANCELLED"
    VEHICLE_DELAYED = "VEHICLE_DELAYED"
    CAPACITY_REDUCED = "CAPACITY_REDUCED"
    VEHICLE_RESTORED = "VEHICLE_RESTORED"


class EventProcessingStatus(StrEnum):
    """Server outcome after evaluating an incoming mutation or sync item."""

    APPLIED = "APPLIED"
    DUPLICATE_IGNORED = "DUPLICATE_IGNORED"
    REJECTED_STALE = "REJECTED_STALE"
    REJECTED_STALE_TIMESTAMP = "REJECTED_STALE_TIMESTAMP"
    REJECTED_INVALID_TRANSITION = "REJECTED_INVALID_TRANSITION"
    REJECTED_VALIDATION = "REJECTED_VALIDATION"


class RecoveryPlanStatus(StrEnum):
    """Lifecycle status of a passenger reassignment recommendation plan."""

    PROPOSED = "PROPOSED"
    APPROVED = "APPROVED"
    COMMITTING = "COMMITTING"
    PARTIALLY_COMMITTED = "PARTIALLY_COMMITTED"
    COMMITTED = "COMMITTED"
    CONFLICT_REQUIRES_OPERATOR = "CONFLICT_REQUIRES_OPERATOR"
    REJECTED = "REJECTED"


class ReasonCode(StrEnum):
    """Explainable decision reason codes attached to proposals and escalations."""

    SAME_ROUTE_NEXT_TRIP = "SAME_ROUTE_NEXT_TRIP"
    ALT_ROUTE_DIRECT_TRIP = "ALT_ROUTE_DIRECT_TRIP"
    ALT_ROUTE_LOWER_WAIT = "ALT_ROUTE_LOWER_WAIT"
    CAPACITY_OVERFLOW_RESCUED = "CAPACITY_OVERFLOW_RESCUED"
    HIGHER_RELIABILITY_OPTION = "HIGHER_RELIABILITY_OPTION"
    PRESERVED_UNAFFECTED = "PRESERVED_UNAFFECTED"
    NO_FEASIBLE_DIRECT_TRIP = "NO_FEASIBLE_DIRECT_TRIP"
    CAPACITY_EXHAUSTED = "CAPACITY_EXHAUSTED"
    GROUP_CAPACITY_INSUFFICIENT = "GROUP_CAPACITY_INSUFFICIENT"
    FEATURE_MISMATCH = "FEATURE_MISMATCH"
    WHEELCHAIR_CAPACITY_EXHAUSTED = "WHEELCHAIR_CAPACITY_EXHAUSTED"
    ACCESSIBLE_CAPACITY_PROTECTED = "ACCESSIBLE_CAPACITY_PROTECTED"
    WAIT_WINDOW_EXCEEDED = "WAIT_WINDOW_EXCEEDED"
    EXPIRED_DEPARTURE_WINDOW = "EXPIRED_DEPARTURE_WINDOW"
    TRIP_UNAVAILABLE = "TRIP_UNAVAILABLE"
    TIME_BUDGET_EXHAUSTED = "TIME_BUDGET_EXHAUSTED"


class OptimizationMethod(StrEnum):
    """Identifies the solver path used so exact and heuristic plans are clearly distinguished."""

    EXACT_MCMF_UNIT_SEAT = "EXACT_MCMF_UNIT_SEAT"
    EXACT_MCMF_LEXICOGRAPHIC_TIERS = "EXACT_MCMF_LEXICOGRAPHIC_TIERS"
    HYBRID_EXACT_UNIT_AND_HEURISTIC_GROUP = "HYBRID_EXACT_UNIT_AND_HEURISTIC_GROUP"
    HEURISTIC_GROUP_DUAL_RESOURCE = "HEURISTIC_GROUP_DUAL_RESOURCE"
    BASELINE_FCFS_GREEDY = "BASELINE_FCFS_GREEDY"
    TIME_BUDGET_FALLBACK = "TIME_BUDGET_FALLBACK"
    NO_OP_NO_AFFECTED = "NO_OP_NO_AFFECTED"


class SyncStatus(StrEnum):
    """Client-side outbox state for offline driver synchronization."""

    PENDING = "PENDING"
    IN_FLIGHT = "IN_FLIGHT"
    ACKED = "ACKED"
    REJECTED_TERMINAL = "REJECTED_TERMINAL"


class AuditAction(StrEnum):
    """Immutable audit log action taxonomy."""

    NETWORK_SEEDED = "NETWORK_SEEDED"
    BOOKING_CREATED = "BOOKING_CREATED"
    DISRUPTION_APPLIED = "DISRUPTION_APPLIED"
    EVENT_DUPLICATE_IGNORED = "EVENT_DUPLICATE_IGNORED"
    EVENT_REJECTED_STALE = "EVENT_REJECTED_STALE"
    PLAN_GENERATED = "PLAN_GENERATED"
    PLAN_APPROVED = "PLAN_APPROVED"
    PLAN_REJECTED = "PLAN_REJECTED"
    PLAN_CONFLICT_REPLANNED = "PLAN_CONFLICT_REPLANNED"
    ALLOCATION_COMMITTED = "ALLOCATION_COMMITTED"
    ALLOCATION_SUPERSEDED = "ALLOCATION_SUPERSEDED"
    ALLOCATION_RELEASED = "ALLOCATION_RELEASED"
    DRIVER_SYNC_PROCESSED = "DRIVER_SYNC_PROCESSED"
