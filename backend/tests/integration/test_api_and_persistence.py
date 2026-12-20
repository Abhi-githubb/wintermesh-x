"""Application, persistence, multi-device ordering, auth, and REST API tests.

Note: Executed against the thread-safe transactional `InMemoryRepository`
(not a live AWS/DynamoDB Local container; Docker daemon is unavailable in this environment).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from wintermesh.application import (
    ActorContext,
    ActorRole,
    WinterMeshService,
    canonical_request_hash,
)
from wintermesh.domain import (
    AccessibilityFeature,
    AllocationStatus,
    DataOrigin,
    DisruptionEvent,
    DisruptionType,
    EventProcessingStatus,
    PassengerBooking,
    PriorityTier,
    Trip,
    TripStatus,
    TripStop,
    check_all_invariants,
)
from wintermesh.handlers import create_app
from wintermesh.infrastructure import InMemoryRepository

pytestmark = pytest.mark.integration

BASE = datetime(2026, 12, 19, 8, 0, tzinfo=timezone.utc)
OP = ActorContext(actor_id="op-1", role=ActorRole.OPERATOR, auth_mode="DEV_LOCAL", producer_id="ops-console")
DRV_A = ActorContext(actor_id="drv-a", role=ActorRole.DRIVER, auth_mode="DEV_LOCAL", producer_id="driver-tab-A")
DRV_B = ActorContext(actor_id="drv-b", role=ActorRole.DRIVER, auth_mode="DEV_LOCAL", producer_id="driver-tab-B")


def _trip(
    tid: str,
    dep_min: int = 10,
    *,
    seats: int = 10,
    wc: int = 2,
    status: TripStatus = TripStatus.SCHEDULED,
) -> Trip:
    t0 = BASE + timedelta(minutes=dep_min)
    feats = frozenset({AccessibilityFeature.WHEELCHAIR, AccessibilityFeature.HEATED_CABIN}) if wc > 0 else frozenset()
    return Trip(
        trip_id=tid,
        route_id="R1",
        vehicle_id=f"V-{tid}",
        stop_times=(
            TripStop("A", 0, t0, t0),
            TripStop("B", 1, t0 + timedelta(minutes=15), t0 + timedelta(minutes=16)),
            TripStop("C", 2, t0 + timedelta(minutes=30), t0 + timedelta(minutes=31)),
        ),
        max_seat_capacity=seats,
        effective_seat_capacity=seats,
        max_wheelchair_capacity=wc,
        effective_wheelchair_capacity=wc,
        vehicle_features=feats,
        status=status,
        updated_at=BASE,
    )


def _booking(
    bid: str,
    *,
    origin: str = "A",
    dest: str = "C",
    earliest_min: int = 0,
    max_wait: int = 60,
    party_size: int = 1,
    wc: int = 0,
    prio: PriorityTier = PriorityTier.STANDARD,
) -> PassengerBooking:
    feats = frozenset({AccessibilityFeature.WHEELCHAIR}) if wc > 0 else frozenset()
    return PassengerBooking(
        booking_id=bid,
        passenger_ref=f"PAX-{bid}",
        origin_stop_id=origin,
        destination_stop_id=dest,
        earliest_departure=BASE + timedelta(minutes=earliest_min),
        max_wait_minutes=max_wait,
        party_size=party_size,
        wheelchair_count=wc,
        required_features=feats,
        priority_tier=prio,
        updated_at=BASE,
    )


def test_duplicate_booking_and_idempotency_payload_mismatch() -> None:
    repo = InMemoryRepository()
    svc = WinterMeshService(repo, clock=lambda: BASE)
    svc.register_trip(OP, _trip("T1", seats=5))

    b = _booking("B1")
    r1 = svc.create_booking(OP, booking=b, preferred_trip_id="T1", idempotency_key="idem-bk-1")
    r2 = svc.create_booking(OP, booking=b, preferred_trip_id="T1", idempotency_key="idem-bk-1")
    assert r1.replayed is False
    assert r2.replayed is True
    assert repo.get_trip("T1").reserved_seats == 1  # No double reservation!

    # Same idempotency key with different payload -> conflict
    b_diff = _booking("B1", party_size=2)
    with pytest.raises(Exception, match="different request payload"):
        svc.create_booking(OP, booking=b_diff, preferred_trip_id="T1", idempotency_key="idem-bk-1")


def test_cancelled_trip_rejects_new_reservation() -> None:
    repo = InMemoryRepository()
    svc = WinterMeshService(repo, clock=lambda: BASE)
    svc.register_trip(OP, _trip("T-CANCEL", status=TripStatus.CANCELLED))

    with pytest.raises(Exception, match="cannot accept reservations"):
        svc.create_booking(OP, booking=_booking("B1"), preferred_trip_id="T-CANCEL", idempotency_key="k1")


def test_multi_device_producer_sequences_independent_and_stale_rejected() -> None:
    repo = InMemoryRepository()
    svc = WinterMeshService(repo, clock=lambda: BASE)
    svc.register_trip(OP, _trip("T1", seats=10))

    # Device A sends seq=10 (+15 min delay)
    ev_a10 = DisruptionEvent(
        disruption_id="DA10",
        event_type=DisruptionType.VEHICLE_DELAYED,
        trip_id="T1",
        vehicle_id="V-T1",
        producer_id=DRV_A.producer_id or "drv-a",
        idempotency_key="drv-a:10",
        source_sequence=10,
        occurred_at=BASE,
        delay_seconds=900,
        data_origin=DataOrigin.LIVE_REPORTED,
    )
    res_a10, _ = svc.ingest_disruption(DRV_A, event=ev_a10, auto_replan=False)
    assert res_a10.processing_status == EventProcessingStatus.APPLIED

    # Device B sends seq=2 (+25 min delay) — MUST NOT be rejected because seq is per-producer!
    ev_b2 = DisruptionEvent(
        disruption_id="DB2",
        event_type=DisruptionType.VEHICLE_DELAYED,
        trip_id="T1",
        vehicle_id="V-T1",
        producer_id=DRV_B.producer_id or "drv-b",
        idempotency_key="drv-b:2",
        source_sequence=2,
        occurred_at=BASE,
        delay_seconds=1500,
        data_origin=DataOrigin.LIVE_REPORTED,
    )
    res_b2, _ = svc.ingest_disruption(DRV_B, event=ev_b2, auto_replan=False)
    assert res_b2.processing_status == EventProcessingStatus.APPLIED
    assert res_b2.conflict_detected is True  # multi-device conflict flagged!
    assert res_b2.server_revision == 3

    # Device A sends stale seq=9 -> REJECTED_STALE!
    ev_a9 = DisruptionEvent(
        disruption_id="DA9",
        event_type=DisruptionType.VEHICLE_DELAYED,
        trip_id="T1",
        vehicle_id="V-T1",
        producer_id=DRV_A.producer_id or "drv-a",
        idempotency_key="drv-a:9",
        source_sequence=9,
        occurred_at=BASE,
        delay_seconds=300,
        data_origin=DataOrigin.LIVE_REPORTED,
    )
    res_a9, _ = svc.ingest_disruption(DRV_A, event=ev_a9, auto_replan=False)
    assert res_a9.processing_status == EventProcessingStatus.REJECTED_STALE
    assert repo.get_trip("T1").delay_seconds == 1500


def test_stale_expected_version_conflict_and_preserve_unaffected() -> None:
    repo = InMemoryRepository()
    svc = WinterMeshService(repo, clock=lambda: BASE)
    svc.register_trip(OP, _trip("T1", seats=5))
    svc.register_trip(OP, _trip("T2", dep_min=20, seats=5))

    svc.create_booking(OP, booking=_booking("B1"), preferred_trip_id="T1", idempotency_key="b1")
    svc.create_booking(OP, booking=_booking("B-SAFE"), preferred_trip_id="T2", idempotency_key="b2")

    # Wrong expected_trip_version -> explicit version conflict
    ev_stale_ver = DisruptionEvent(
        disruption_id="D-VER",
        event_type=DisruptionType.VEHICLE_CANCELLED,
        trip_id="T1",
        vehicle_id="V-T1",
        producer_id="ops-console",
        idempotency_key="ops:ver-1",
        source_sequence=1,
        occurred_at=BASE,
    )
    with pytest.raises(Exception, match="version mismatch"):
        svc.ingest_disruption(OP, event=ev_stale_ver, expected_trip_version=999, auto_replan=False)

    # Correct cancel + replan + commit preserves B-SAFE untouched on T2
    res, plan = svc.ingest_disruption(OP, event=ev_stale_ver, auto_replan=True)
    assert res.processing_status == EventProcessingStatus.APPLIED
    assert plan is not None and plan.fulfilled_count == 1
    summary = svc.commit_plan(OP, plan_id=plan.plan_id)
    assert summary.status.value == "COMMITTED"
    assert repo.get_booking("B-SAFE").current_trip_id == "T2"
    assert repo.get_booking("B1").current_trip_id == "T2"
    assert repo.get_trip("T2").reserved_seats == 2
    assert (
        check_all_invariants(
            trips={t.trip_id: t for t in repo.list_trips()},
            bookings={b.booking_id: b for b in repo.list_bookings()},
            allocations=repo.list_allocations(),
        )
        == []
    )


def test_api_fail_closed_cloud_auth_and_local_rbac_workflow() -> None:
    # 1. Cloud mode fails closed WITHOUT JWT authorizer claims
    cloud_app = create_app(env={"WINTERMESH_ENV": "prod", "USE_IN_MEMORY_REPO": "true", "ALLOW_DEV_AUTH": "false"})
    cloud_client = TestClient(cloud_app)
    assert cloud_client.get("/v1/health").status_code == 200
    r_unauth = cloud_client.post(
        "/v1/stops",
        json={"stop_id": "S1", "name": "Hub", "lat": 45.5, "lon": -73.6},
    )
    assert r_unauth.status_code == 401

    # 2. Local dev mode enforces RBAC: DRIVER cannot register stops or commit plans
    local_app = create_app(env={"WINTERMESH_ENV": "local", "USE_IN_MEMORY_REPO": "true", "ALLOW_DEV_AUTH": "true"})
    client = TestClient(local_app)
    drv_headers = {"X-Actor-Id": "drv-1", "X-Actor-Role": "DRIVER"}
    op_headers = {"X-Actor-Id": "op-1", "X-Actor-Role": "OPERATOR"}

    r_forbid = client.post(
        "/v1/stops",
        headers=drv_headers,
        json={"stop_id": "S1", "name": "Hub", "lat": 45.5, "lon": -73.6},
    )
    assert r_forbid.status_code == 403

    # Seed simulated scenario -> check snapshot, dashboard metrics, and audit trail
    r_seed = client.post("/v1/network/seed", headers=op_headers, json={"seed": 7, "num_stops": 8, "num_vehicles": 8, "num_bookings": 24})
    assert r_seed.status_code == 201
    assert r_seed.json()["data_origin"] == "SIMULATED"

    metrics = client.get("/v1/dashboard/metrics").json()
    assert metrics["trips_total"] == 16
    assert metrics["origin_counts"]["SIMULATED_TRIPS"] == 16

    audit = client.get("/v1/audit?limit=10").json()
    assert len(audit["records"]) >= 1

    # Duplicate offline batch sync replay
    trip_id = client.get("/v1/network/snapshot").json()["trips"][0]["trip_id"]
    batch_payload = {
        "device_id": "driver-tab-1",
        "events": [
            {
                "event_id": "e1",
                "idempotency_key": "driver-tab-1:seq1",
                "producer_id": "driver-tab-1",
                "vehicle_id": "SIM-VEH-000",
                "trip_id": trip_id,
                "source_sequence": 1,
                "event_type": "VEHICLE_DELAYED",
                "occurred_at": BASE.isoformat(),
                "delay_seconds": 600,
                "reason": "Snow deceleration",
                "is_offline_replay": True,
                "data_origin": "LIVE_REPORTED",
            }
        ],
    }
    sync1 = client.post("/v1/driver-sync/batch", headers=drv_headers, json=batch_payload)
    sync2 = client.post("/v1/driver-sync/batch", headers=drv_headers, json=batch_payload)
    assert sync1.status_code == 200 and sync1.json()["results"][0]["status"] == "APPLIED"
    assert sync2.status_code == 200 and sync2.json()["results"][0]["status"] == "DUPLICATE_IGNORED"
    assert sync2.json()["results"][0]["should_dequeue"] is True


def test_seeded_scenario_anchors_to_live_utc_and_recovers_cancelled_trips() -> None:
    """Regression for live AWS cloud bug (2026-12-20):

    Previously, `seed_simulated_scenario` kept hardcoded DEFAULT_BASE_TIME (2026-12-19),
    causing cancelling SIM-TRIP-021 (6 bookings) and SIM-TRIP-000 (11 cumulative bookings)
    to produce 0 recoveries with EXPIRED_DEPARTURE_WINDOW for every affected booking.
    """
    from wintermesh.domain.enums import ReasonCode
    from wintermesh.domain.invariants import check_all_invariants
    from wintermesh.simulation.generator import DEFAULT_BASE_TIME, SimulationConfig

    live_now = datetime(2026, 12, 20, 11, 41, 0, tzinfo=timezone.utc)
    repo = InMemoryRepository()
    svc = WinterMeshService(repo, clock=lambda: live_now)
    op = ActorContext(actor_id="op-cloud", role=ActorRole.OPERATOR, auth_mode="TEST")
    cfg = SimulationConfig(seed=2026, num_stops=12, num_vehicles=14, num_bookings=64)

    seed_res = svc.seed_simulated_scenario(op, config=cfg)
    assert seed_res["already_seeded"] is False
    assert seed_res["refreshed"] is False
    assert seed_res["base_time"] == live_now.isoformat()

    # Cancel SIM-TRIP-021 -> 6 affected bookings, all recoverable without EXPIRED_DEPARTURE_WINDOW
    t21 = repo.get_trip("SIM-TRIP-021")
    assert t21 is not None
    assert t21.stop_times[0].effective_departure > live_now
    ev1 = DisruptionEvent(
        disruption_id="reg-dis-021",
        event_type=DisruptionType.VEHICLE_CANCELLED,
        trip_id="SIM-TRIP-021",
        vehicle_id=t21.vehicle_id,
        producer_id="op-cloud",
        idempotency_key="op-cloud:reg:1",
        source_sequence=1,
        occurred_at=live_now,
        reason="Regression test cancel SIM-TRIP-021",
        data_origin=DataOrigin.SIMULATED,
    )
    _, plan1 = svc.ingest_disruption(op, event=ev1, auto_replan=True)
    assert plan1 is not None
    assert plan1.affected_passenger_count == 6
    assert len(plan1.proposals) == 6
    assert len(plan1.unassigned) == 0
    assert not any(u.reason_code == ReasonCode.EXPIRED_DEPARTURE_WINDOW for u in plan1.unassigned)

    # Cancel SIM-TRIP-000 -> 11 cumulative affected bookings, all recoverable
    t0 = repo.get_trip("SIM-TRIP-000")
    assert t0 is not None
    ev2 = DisruptionEvent(
        disruption_id="reg-dis-000",
        event_type=DisruptionType.VEHICLE_CANCELLED,
        trip_id="SIM-TRIP-000",
        vehicle_id=t0.vehicle_id,
        producer_id="op-cloud",
        idempotency_key="op-cloud:reg:2",
        source_sequence=2,
        occurred_at=live_now,
        reason="Regression test cancel SIM-TRIP-000",
        data_origin=DataOrigin.SIMULATED,
    )
    _, plan2 = svc.ingest_disruption(op, event=ev2, auto_replan=True)
    assert plan2 is not None
    assert plan2.affected_passenger_count == 11
    assert len(plan2.proposals) == 11
    assert len(plan2.unassigned) == 0

    summary = svc.commit_plan(op, plan_id=plan2.plan_id, operator_note="Verify regression recovery")
    assert summary.status.value == "COMMITTED"
    assert (
        check_all_invariants(
            trips={t.trip_id: t for t in repo.list_trips()},
            bookings={b.booking_id: b for b in repo.list_bookings()},
            allocations=repo.list_allocations(),
            vehicles={v.vehicle_id: v for v in repo.list_vehicles()},
        )
        == []
    )

    # Verify feasibility constraints were NOT weakened: explicitly expired trips still return EXPIRED_DEPARTURE_WINDOW
    exp_repo = InMemoryRepository()
    exp_svc = WinterMeshService(exp_repo, clock=lambda: live_now)
    exp_svc.seed_simulated_scenario(
        op,
        config=SimulationConfig(seed=2026, num_stops=12, num_vehicles=14, num_bookings=64, base_time=DEFAULT_BASE_TIME),
        anchor_to_clock=False,
    )
    exp_t21 = exp_repo.get_trip("SIM-TRIP-021")
    assert exp_t21 is not None
    _, exp_plan = exp_svc.ingest_disruption(op, event=ev1, auto_replan=True)
    assert exp_plan is not None
    assert exp_plan.affected_passenger_count == 6
    assert len(exp_plan.proposals) == 0
    assert all(u.reason_code == ReasonCode.EXPIRED_DEPARTURE_WINDOW for u in exp_plan.unassigned)


def test_repeated_seeding_preserves_inv09_and_refreshes_expired_waves() -> None:
    """Repeat seeding must not zero out reserved_seats on active trips (INV-09)
    and must mint a fresh non-colliding wave when existing simulated trips have expired."""
    from wintermesh.domain.invariants import check_all_invariants
    from wintermesh.simulation.generator import SimulationConfig

    current_time = [datetime(2026, 12, 20, 11, 41, 0, tzinfo=timezone.utc)]
    repo = InMemoryRepository()
    svc = WinterMeshService(repo, clock=lambda: current_time[0])
    op = ActorContext(actor_id="op-seed", role=ActorRole.OPERATOR, auth_mode="TEST")
    cfg = SimulationConfig(seed=2026, num_stops=12, num_vehicles=14, num_bookings=64)

    first = svc.seed_simulated_scenario(op, config=cfg)
    assert first["already_seeded"] is False
    seats_after_first = sum(t.reserved_seats for t in repo.list_trips())
    assert seats_after_first == 77

    # Repeat while wave is still future-dated -> idempotent no-op, INV-09 preserved
    second = svc.seed_simulated_scenario(op, config=cfg)
    assert second["already_seeded"] is True
    assert second["refreshed"] is False
    assert sum(t.reserved_seats for t in repo.list_trips()) == seats_after_first
    assert (
        check_all_invariants(
            trips={t.trip_id: t for t in repo.list_trips()},
            bookings={b.booking_id: b for b in repo.list_bookings()},
            allocations=repo.list_allocations(),
            vehicles={v.vehicle_id: v for v in repo.list_vehicles()},
        )
        == []
    )

    # Advance clock past all wave-1 departures -> re-seed mints a fresh wave with future trips
    current_time[0] = datetime(2026, 12, 21, 15, 0, 0, tzinfo=timezone.utc)
    refreshed = svc.seed_simulated_scenario(op, config=cfg)
    assert refreshed["already_seeded"] is False
    assert refreshed["refreshed"] is True
    assert refreshed["wave_id"] is not None
    assert (
        check_all_invariants(
            trips={t.trip_id: t for t in repo.list_trips()},
            bookings={b.booking_id: b for b in repo.list_bookings()},
            allocations=repo.list_allocations(),
            vehicles={v.vehicle_id: v for v in repo.list_vehicles()},
        )
        == []
    )

    fresh_prefix = f"SIM-{refreshed['wave_id']}-TRIP-"
    fresh_trips = [t for t in repo.list_trips() if t.trip_id.startswith(fresh_prefix)]
    assert len(fresh_trips) == 28
    assert all(t.stop_times[0].effective_departure >= current_time[0] for t in fresh_trips)
    # Re-seed while refreshed wave is active -> idempotent no-op
    fourth = svc.seed_simulated_scenario(op, config=cfg)
    assert fourth["already_seeded"] is True
    assert fourth["wave_id"] == refreshed["wave_id"]
    assert (
        check_all_invariants(
            trips={t.trip_id: t for t in repo.list_trips()},
            bookings={b.booking_id: b for b in repo.list_bookings()},
            allocations=repo.list_allocations(),
            vehicles={v.vehicle_id: v for v in repo.list_vehicles()},
        )
        == []
    )
