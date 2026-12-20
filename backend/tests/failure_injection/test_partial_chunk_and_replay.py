"""Failure injection tests: partial multi-chunk commit failure, safe resume, and duplicate replay."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from wintermesh.application import ActorContext, ActorRole, WinterMeshService
from wintermesh.domain import (
    DisruptionEvent,
    DisruptionType,
    PassengerBooking,
    RecoveryPlanStatus,
    Trip,
    TripStop,
    check_all_invariants,
)
from wintermesh.infrastructure import InMemoryRepository

pytestmark = pytest.mark.failure_injection

BASE = datetime(2026, 12, 19, 8, 0, tzinfo=timezone.utc)
OP = ActorContext(actor_id="op-fi", role=ActorRole.OPERATOR, auth_mode="DEV_LOCAL")


def _trip(tid: str, dep_min: int, seats: int = 20) -> Trip:
    t0 = BASE + timedelta(minutes=dep_min)
    return Trip(
        trip_id=tid,
        route_id="R1",
        vehicle_id=f"V-{tid}",
        stop_times=(TripStop("A", 0, t0, t0), TripStop("B", 1, t0 + timedelta(minutes=15), t0 + timedelta(minutes=16))),
        max_seat_capacity=seats,
        effective_seat_capacity=seats,
        updated_at=BASE,
    )


def test_partial_multichunk_commit_failure_and_safe_resume() -> None:
    # Inject deterministic failure on chunk 1 (second chunk!)
    repo = InMemoryRepository(fail_on_chunk_index=1)
    svc = WinterMeshService(repo, clock=lambda: BASE, max_allocations_per_chunk=3)

    svc.register_trip(OP, _trip("T-SRC", dep_min=10, seats=10))
    svc.register_trip(OP, _trip("T-ALT", dep_min=20, seats=10))

    for i in range(7):  # 7 affected -> chunks of [3, 3, 1]
        svc.create_booking(
            OP,
            booking=PassengerBooking(
                booking_id=f"BK-{i:02d}",
                passenger_ref=f"PAX-{i:02d}",
                origin_stop_id="A",
                destination_stop_id="B",
                earliest_departure=BASE,
                max_wait_minutes=60,
                updated_at=BASE,
            ),
            preferred_trip_id="T-SRC",
            idempotency_key=f"bk-{i:02d}",
        )

    # Cancel T-SRC and generate plan (7 proposals)
    _, plan = svc.ingest_disruption(
        OP,
        event=DisruptionEvent(
            disruption_id="D-SRC",
            event_type=DisruptionType.VEHICLE_CANCELLED,
            trip_id="T-SRC",
            vehicle_id="V-T-SRC",
            producer_id="ops",
            idempotency_key="cancel-src",
            source_sequence=1,
            occurred_at=BASE,
        ),
        auto_replan=True,
    )
    assert plan is not None and plan.fulfilled_count == 7

    # First commit attempt: chunk 0 (3 bookings) commits, chunk 1 fails!
    first = svc.commit_plan(OP, plan_id=plan.plan_id, operator_note="Attempt 1")
    assert first.status == RecoveryPlanStatus.PARTIALLY_COMMITTED
    assert first.is_globally_atomic is False
    assert len(first.committed_booking_ids) == 3
    assert len(first.pending_booking_ids) == 4
    assert first.failed_chunk_index == 1
    assert repo.get_recovery_plan(plan.plan_id).status == RecoveryPlanStatus.PARTIALLY_COMMITTED

    # Retry resumes ONLY the 4 pending bookings using FRESH trip/plan/booking versions!
    second = svc.commit_plan(OP, plan_id=plan.plan_id, operator_note="Resume 2")
    assert second.status == RecoveryPlanStatus.COMMITTED
    assert second.is_globally_atomic is False
    assert len(second.committed_booking_ids) == 7
    assert second.pending_booking_ids == ()
    assert repo.get_trip("T-ALT").reserved_seats == 7

    # Third retry is completely idempotent (no duplicate allocations!)
    third = svc.commit_plan(OP, plan_id=plan.plan_id, operator_note="Idempotent replay")
    assert third.status == RecoveryPlanStatus.COMMITTED
    assert third.chunks_committed == 0
    assert repo.get_trip("T-ALT").reserved_seats == 7

    assert (
        check_all_invariants(
            trips={t.trip_id: t for t in repo.list_trips()},
            bookings={b.booking_id: b for b in repo.list_bookings()},
            allocations=repo.list_allocations(),
        )
        == []
    )
