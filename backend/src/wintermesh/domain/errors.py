"""Typed domain exceptions and invariant violation errors."""

from typing import Any


class DomainError(Exception):
    """Base error for all pure-domain rule violations."""

    code: str = "DOMAIN_ERROR"
    retryable: bool = False

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details: dict[str, Any] = details or {}


class InvariantViolationError(DomainError):
    """Raised when a critical system invariant is breached."""

    code = "INVARIANT_VIOLATION"

    def __init__(self, violations: list[str], *, message: str | None = None) -> None:
        summary = message or f"System invariant violation(s): {'; '.join(violations)}"
        super().__init__(summary, details={"violations": violations})
        self.violations = violations


class InvalidStateTransitionError(DomainError):
    """Raised when an entity transition violates its state machine."""

    code = "INVALID_STATE_TRANSITION"


class StaleEventError(DomainError):
    """Raised when an incoming sequence number or timestamp is stale."""

    code = "STALE_EVENT"


class CapacityExceededError(DomainError):
    """Raised when an operation would overbook seats or wheelchair bays."""

    code = "CAPACITY_EXCEEDED"
    retryable = True


class IncompatibleTripError(DomainError):
    """Raised when a passenger booking cannot feasibly use a given trip."""

    code = "INCOMPATIBLE_TRIP"


class IdempotencyConflictError(DomainError):
    """Raised when an idempotency key is reused with a different payload hash."""

    code = "IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_PAYLOAD"
