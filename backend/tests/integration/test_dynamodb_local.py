"""LIVE integration, concurrency, and failure-injection tests against DynamoDB Local.

These tests talk to a REAL DynamoDB Local instance via boto3 (NOT InMemoryRepository).
Each test uses an isolated unique table name and deletes it after completion.
"""

from __future__ import annotations

import os
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import boto3
import pytest

from wintermesh.application import (
    ActorContext,
    ActorRole,
    VersionConflictError,
    WinterMeshService,
)
from wintermesh.domain import (
    AccessibilityFeature,
    CapacityExceededError,
    DataOrigin,
    DisruptionEvent,
    DisruptionType,
    DriverSyncEnvelope,
    EventProcessingStatus,
    IdempotencyConflictError,
    PassengerBooking,
    RecoveryPlanStatus,
    Trip,
    TripStatus,
    TripStop,
    check_all_invariants,
)
from wintermesh.infrastructure.dynamodb_repository import DynamoDBRepository

ENDPOINT_URL = os.environ.get("DYNAMODB_ENDPOINT_URL", "http://localhost:8000")
REGION = "us-east-1"
BASE = datetime(2026, 12, 19, 8, 0, tzinfo=timezone.utc)
OP = ActorContext(actor_id="op-ddb", role=ActorRole.OPERATOR, auth_mode="DEV_LOCAL", producer_id="ops-ddb")
DRV_A = ActorContext(actor_id="drv-a", role=ActorRole.DRIVER, auth_mode="DEV_LOCAL", producer_id="driver-tab-A")
DRV_B = ActorContext(actor_id="drv-b", role=ActorRole.DRIVER, auth_mode="DEV_LOCAL", producer_id="driver-tab-B")


def _make_session() -> boto3.Session:
    return boto3.Session(
        aws_access_key_id="localdummy",
        aws_secret_access_key="localdummy",
        region_name=REGION,
    )


def _is_live_dynamodb() -> bool:
    try:
        client = _make_session().client("dynamodb", endpoint_url=ENDPOINT_URL)
        client.list_tables(Limit=1)
        return True
    except Exception:
        return False


pytestmark = [
    pytest.mark.dynamodb_local,
    pytest.mark.skipif(
        not _is_live_dynamodb(),
        reason=f"DynamoDB Local not reachable at {ENDPOINT_URL}",
    ),
]


@pytest.fixture()
def ddb_repo():
    table_name = f"wintermesh-test-{uuid.uuid4().hex[:10]}"
    session = _make_session()
    repo = DynamoDBRepository(
        table_name=table_name,
        region_name=REGION,
        endpoint_url=ENDPOINT_URL,
        boto3_session=session,
    )
    repo.ensure_table_exists()
    yield repo
    client = session.client("dynamodb", endpoint_url=ENDPOINT_URL)
    client.delete_table(TableName=table_name)


def _trip(
    tid: str,
    dep_min: int = 15,
    *,
    seats: int = 10,
    wc: int = 2,
    status: TripStatus = TripStatus.SCHEDULED,
) -> Trip:
    t0 = BASE + timedelta(minutes=dep_min)
    feats = frozenset({AccessibilityFeature.WHEELCHAIR}) if wc > 0 else frozenset()
    return Trip(
        trip_id=tid,
        route_id="R-DDB",
        vehicle_id=f"V-{tid}",
        stop_times=(
            TripStop("A", 0, t0, t0),
            TripStop("B", 1, t0 + timedelta(minutes=20), t0 + timedelta(minutes=21)),
        ),
        max_seat_capacity=seats,
        effective_seat_capacity=seats,
        max_wheelchair_capacity=wc,
        effective_wheelchair_capacity=wc,
        vehicle_features=feats,
        status=status,
        updated_at=BASE,
    )


def _booking(bid: str, *, party_size: int = 1, wc: int = 0) -> PassengerBooking:
    feats = frozenset({AccessibilityFeature.WHEELCHAIR}) if wc > 0 else frozenset()
    return PassengerBooking(
        booking_id=bid,
        passenger_ref=f"PAX-{bid}",
        origin_stop_id="A",
        destination_stop_id="B",
        earliest_departure=BASE,
        max_wait_minutes=60,
        party_size=party_size,
        wheelchair_count=wc,
        required_features=feats,
        updated_at=BASE,
    )


def test_ddb_100_concurrent_requests_for_40_seats(ddb_repo: DynamoDBRepository) -> None:
    svc = WinterMeshService(ddb_repo, clock=lambda: BASE)
    svc.register_trip(OP, _trip("TRIP-40", seats=40, wc=0))

    def _attempt(i: int) -> bool:
        b = _booking(f"BK-D-{i:03d}")
        for _ in range(150):
            try:
                svc.create_booking(
                    OP,
                    booking=b,
                    preferred_trip_id="TRIP-40",
                    idempotency_key=f"ddb-conc-{i:03d}",
                )
                return True
            except VersionConflictError:
                continue
            except CapacityExceededError:
                return False
        return False

    successes = 0
    rejections = 0
    with ThreadPoolExecutor(max_workers=20) as pool:
        futs = [pool.submit(_attempt, i) for i in range(100)]
        for f in as_completed(futs):
            if f.result():
                successes += 1
            else:
                rejections += 1

    final_trip = ddb_repo.get_trip("TRIP-40")
    assert final_trip is not None
    assert successes == 40
    assert rejections == 60
    assert final_trip.reserved_seats == 40
    assert final_trip.available_seats == 0
    assert (
        check_all_invariants(
            trips={"TRIP-40": final_trip},
            bookings={b.booking_id: b for b in ddb_repo.list_bookings()},
            allocations=ddb_repo.list_allocations(),
        )
        == []
    )


def test_ddb_duplicate_reservation_and_idempotency(ddb_repo: DynamoDBRepository) -> None:
    svc = WinterMeshService(ddb_repo, clock=lambda: BASE)
    svc.register_trip(OP, _trip("T1", seats=5, wc=1))

    b = _booking("BK-IDEM")
    r1 = svc.create_booking(OP, booking=b, preferred_trip_id="T1", idempotency_key="idem-ddb-1")
    r2 = svc.create_booking(OP, booking=b, preferred_trip_id="T1", idempotency_key="idem-ddb-1")
    assert r1.replayed is False
    assert r2.replayed is True
    assert ddb_repo.get_trip("T1").reserved_seats == 1
    assert len(ddb_repo.list_allocations(trip_id="T1")) == 1

    # Different payload reusing same idempotency key -> IdempotencyConflictError
    with pytest.raises(IdempotencyConflictError):
        svc.create_booking(OP, booking=_booking("BK-IDEM", party_size=2), preferred_trip_id="T1", idempotency_key="idem-ddb-1")

    # Duplicate booking_id with DIFFERENT idempotency key -> VersionConflictError, zero extra seat taken!
    with pytest.raises(VersionConflictError):
        svc.create_booking(OP, booking=b, preferred_trip_id="T1", idempotency_key="idem-ddb-2")
    assert ddb_repo.get_trip("T1").reserved_seats == 1


def test_ddb_concurrent_capacity_reduction(ddb_repo: DynamoDBRepository) -> None:
    svc = WinterMeshService(ddb_repo, clock=lambda: BASE)
    svc.register_trip(OP, _trip("T-RED", seats=20, wc=0))

    def _book(i: int) -> bool:
        b = _booking(f"BK-CR-{i:02d}")
        for _ in range(40):
            try:
                svc.create_booking(OP, booking=b, preferred_trip_id="T-RED", idempotency_key=f"cr-{i:02d}")
                return True
            except VersionConflictError:
                continue
            except CapacityExceededError:
                return False
        return False

    def _reduce() -> None:
        for _ in range(20):
            try:
                svc.ingest_disruption(
                    OP,
                    event=DisruptionEvent(
                        disruption_id="D-RED5",
                        event_type=DisruptionType.CAPACITY_REDUCED,
                        trip_id="T-RED",
                        vehicle_id="V-T-RED",
                        producer_id="ops-ddb",
                        idempotency_key="ddb-reduce-5",
                        source_sequence=1,
                        occurred_at=BASE,
                        new_seat_capacity=5,
                    ),
                    auto_replan=False,
                )
                return
            except VersionConflictError:
                continue

    with ThreadPoolExecutor(max_workers=12) as pool:
        f_red = pool.submit(_reduce)
        f_books = [pool.submit(_book, i) for i in range(15)]
        f_red.result()
        outcomes = [f.result() for f in f_books]

    t = ddb_repo.get_trip("T-RED")
    assert t is not None
    assert t.effective_seat_capacity == 5
    # Bookings committed before the reduction are tracked accurately; none after reduction exceed 5!
    assert sum(outcomes) == t.reserved_seats
    assert len(ddb_repo.list_allocations(trip_id="T-RED")) == t.reserved_seats


def test_ddb_partial_transaction_recovery_and_resume(ddb_repo: DynamoDBRepository) -> None:
    svc = WinterMeshService(ddb_repo, clock=lambda: BASE, max_allocations_per_chunk=3)
    svc.register_trip(OP, _trip("T-SRC", dep_min=10, seats=10, wc=0))
    svc.register_trip(OP, _trip("T-ALT", dep_min=20, seats=10, wc=0))

    for i in range(7):
        svc.create_booking(
            OP,
            booking=_booking(f"BK-P-{i:02d}"),
            preferred_trip_id="T-SRC",
            idempotency_key=f"ddb-p-{i:02d}",
        )

    _, plan = svc.ingest_disruption(
        OP,
        event=DisruptionEvent(
            disruption_id="D-CANCEL-SRC",
            event_type=DisruptionType.VEHICLE_CANCELLED,
            trip_id="T-SRC",
            vehicle_id="V-T-SRC",
            producer_id="ops-ddb",
            idempotency_key="ddb-cancel-src",
            source_sequence=1,
            occurred_at=BASE,
        ),
        auto_replan=True,
    )
    assert plan is not None and plan.fulfilled_count == 7

    # Inject transient failure ONLY on chunk 1 (second call to commit_plan_chunk_atomic)
    real_commit = ddb_repo.commit_plan_chunk_atomic
    calls = {"n": 0}

    def _flaky_commit(req):
        calls["n"] += 1
        if calls["n"] == 2:
            raise VersionConflictError("Injected DynamoDB chunk-1 failure")
        return real_commit(req)

    with patch.object(ddb_repo, "commit_plan_chunk_atomic", side_effect=_flaky_commit):
        first = svc.commit_plan(OP, plan_id=plan.plan_id, operator_note="Run 1")

    assert first.status == RecoveryPlanStatus.PARTIALLY_COMMITTED
    assert first.is_globally_atomic is False
    assert len(first.committed_booking_ids) == 3
    assert len(first.pending_booking_ids) == 4
    assert ddb_repo.get_recovery_plan(plan.plan_id).status == RecoveryPlanStatus.PARTIALLY_COMMITTED

    # Resume safely from DynamoDB persisted progress -> commits remaining 4 only!
    second = svc.commit_plan(OP, plan_id=plan.plan_id, operator_note="Resume 2")
    assert second.status == RecoveryPlanStatus.COMMITTED
    assert len(second.committed_booking_ids) == 7
    assert second.pending_booking_ids == ()
    assert ddb_repo.get_trip("T-ALT").reserved_seats == 7

    # 3rd replay is completely idempotent
    third = svc.commit_plan(OP, plan_id=plan.plan_id, operator_note="Replay 3")
    assert third.status == RecoveryPlanStatus.COMMITTED
    assert third.chunks_committed == 0
    assert ddb_repo.get_trip("T-ALT").reserved_seats == 7

    assert (
        check_all_invariants(
            trips={t.trip_id: t for t in ddb_repo.list_trips()},
            bookings={b.booking_id: b for b in ddb_repo.list_bookings()},
            allocations=ddb_repo.list_allocations(),
        )
        == []
    )


def test_ddb_stale_event_rejection_and_offline_replay(ddb_repo: DynamoDBRepository) -> None:
    svc = WinterMeshService(ddb_repo, clock=lambda: BASE)
    svc.register_trip(OP, _trip("T-SYNC", seats=10, wc=0))

    # Multi-device independent producer sequences + stale rejection
    ev_a10 = DisruptionEvent(
        disruption_id="DA10",
        event_type=DisruptionType.VEHICLE_DELAYED,
        trip_id="T-SYNC",
        vehicle_id="V-T-SYNC",
        producer_id="driver-tab-A",
        idempotency_key="ddb-a-10",
        source_sequence=10,
        occurred_at=BASE,
        delay_seconds=600,
        data_origin=DataOrigin.LIVE_REPORTED,
    )
    res_a10, _ = svc.ingest_disruption(DRV_A, event=ev_a10, auto_replan=False)
    assert res_a10.processing_status == EventProcessingStatus.APPLIED

    # Replay same disruption -> DUPLICATE_IGNORED
    res_dup, _ = svc.ingest_disruption(DRV_A, event=ev_a10, auto_replan=False)
    assert res_dup.processing_status == EventProcessingStatus.DUPLICATE_IGNORED

    # Offline batch from driver B (seq=2) + stale driver A (seq=9) + replay of A:10
    batch = [
        DriverSyncEnvelope(
            event_id="eb2",
            idempotency_key="ddb-b-2",
            producer_id="driver-tab-B",
            vehicle_id="V-T-SYNC",
            trip_id="T-SYNC",
            source_sequence=2,
            event_type=DisruptionType.VEHICLE_DELAYED,
            occurred_at=BASE - timedelta(minutes=2),
            delay_seconds=1200,
            is_offline_replay=True,
            data_origin=DataOrigin.LIVE_REPORTED,
        ),
        DriverSyncEnvelope(
            event_id="ea9",
            idempotency_key="ddb-a-9",
            producer_id="driver-tab-A",
            vehicle_id="V-T-SYNC",
            trip_id="T-SYNC",
            source_sequence=9,
            event_type=DisruptionType.VEHICLE_DELAYED,
            occurred_at=BASE - timedelta(minutes=5),
            delay_seconds=300,
            is_offline_replay=True,
            data_origin=DataOrigin.LIVE_REPORTED,
        ),
        DriverSyncEnvelope(
            event_id="ea10-replay",
            idempotency_key="ddb-a-10",
            producer_id="driver-tab-A",
            vehicle_id="V-T-SYNC",
            trip_id="T-SYNC",
            source_sequence=10,
            event_type=DisruptionType.VEHICLE_DELAYED,
            occurred_at=BASE,
            delay_seconds=600,
            is_offline_replay=True,
            data_origin=DataOrigin.LIVE_REPORTED,
        ),
    ]
    results = svc.process_driver_sync_batch(DRV_B, device_id="sync-gw", envelopes=batch)
    by_id = {r.event_id: r for r in results}
    assert by_id["eb2"].status == EventProcessingStatus.APPLIED
    assert by_id["eb2"].should_dequeue is True
    assert by_id["ea9"].status == EventProcessingStatus.REJECTED_STALE
    assert by_id["ea9"].should_dequeue is True
    assert by_id["ea10-replay"].status == EventProcessingStatus.DUPLICATE_IGNORED
    assert by_id["ea10-replay"].should_dequeue is True
    assert ddb_repo.get_trip("T-SYNC").delay_seconds == 1200
    assert ddb_repo.get_trip_producer_sequences("T-SYNC") == {"driver-tab-A": 10, "driver-tab-B": 2}
    # Audit trail persisted durably in DynamoDB including stale rejection!
    audits = ddb_repo.list_audit_records(entity_type="TRIP", entity_id="T-SYNC")
    assert len(audits) >= 3
    assert any(a.action.value == "EVENT_REJECTED_STALE" for a in audits)
