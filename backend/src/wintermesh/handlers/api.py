"""FastAPI REST API implementing docs/API_CONTRACT.md.

Uses `WinterMeshService` with either `DynamoDBRepository` (when
`DYNAMODB_TABLE_NAME` is configured and `USE_IN_MEMORY_REPO != true`) or
`InMemoryRepository` for isolated local testing.

Cloud mode fails closed: mutations without validated JWT claims return 401.
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone
from typing import Any, Mapping

from fastapi import FastAPI, Header, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from wintermesh import __version__
from wintermesh.application.auth import (
    ActorContext,
    ForbiddenError,
    UnauthorizedError,
    resolve_actor,
)
from wintermesh.application.ports import NotFoundError, VersionConflictError
from wintermesh.application.services import WinterMeshService
from wintermesh.domain.enums import (
    AllocationStatus,
    DataOrigin,
    EventProcessingStatus,
    RecoveryPlanStatus,
    TripStatus,
)
from wintermesh.domain.errors import (
    CapacityExceededError,
    DomainError,
    IdempotencyConflictError,
    IncompatibleTripError,
    InvalidStateTransitionError,
)
from wintermesh.domain.events import DisruptionEvent, DriverSyncEnvelope
from wintermesh.domain.network import Route, RouteStop, Stop, Trip, TripStop, Vehicle
from wintermesh.domain.passenger import PassengerBooking
from wintermesh.handlers.schemas import (
    BookingRequest,
    DisruptionRequest,
    DriverSyncBatchRequest,
    DriverTripUpdateRequest,
    PlanCommitRequest,
    PlanRejectRequest,
    RouteRequest,
    SeedRequest,
    StopRequest,
    TripRequest,
    VehicleRequest,
    serialize_entity,
)
from wintermesh.infrastructure.in_memory_repository import InMemoryRepository
from wintermesh.simulation.generator import SimulationConfig


def _error_response(
    status_code: int,
    code: str,
    message: str,
    *,
    retryable: bool = False,
    details: dict[str, Any] | None = None,
    correlation_id: str | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "code": code,
                "message": message,
                "retryable": retryable,
                "details": details or {},
                "correlation_id": correlation_id or f"corr-{uuid.uuid4().hex[:8]}",
            }
        },
    )


def _require_idempotency_key(key: str | None) -> str:
    if not key or not key.strip():
        raise ValueError("Missing required 'Idempotency-Key' header.")
    return key.strip()


def _ensure_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def create_app(
    service: WinterMeshService | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> FastAPI:
    active_env = dict(os.environ if env is None else env)
    if service is None:
        if active_env.get("USE_IN_MEMORY_REPO", "true").lower() == "true":
            repo = InMemoryRepository()
        else:
            from wintermesh.infrastructure.dynamodb_repository import DynamoDBRepository

            endpoint = active_env.get("DYNAMODB_ENDPOINT_URL") or None
            repo = DynamoDBRepository(
                table_name=active_env["DYNAMODB_TABLE_NAME"],
                region_name=active_env.get("AWS_REGION", "us-east-1"),
                endpoint_url=endpoint,
            )
            if active_env.get("WINTERMESH_ENV", "prod").lower() == "local" and endpoint:
                repo.ensure_table_exists()
        service = WinterMeshService(
            repo,
            require_operator_approval=active_env.get("REQUIRE_OPERATOR_APPROVAL", "true").lower() == "true",
            allow_simulated_data=active_env.get("ALLOW_SIMULATED_DATA", "true").lower() == "true",
            max_stale_seconds=int(active_env.get("TELEMETRY_MAX_STALE_SECONDS", "900")),
        )

    app = FastAPI(title="WinterMesh X API", version=__version__)
    cors_origins = [
        o.strip()
        for o in active_env.get("CORS_ALLOWED_ORIGINS", "http://localhost:5173").split(",")
        if o.strip()
    ]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    def _auth(request: Request) -> ActorContext:
        jwt_claims = getattr(request.state, "jwt_claims", None)
        return resolve_actor(headers=dict(request.headers), jwt_claims=jwt_claims, env=active_env)

    def _corr(x_corr: str | None) -> str:
        return x_corr.strip() if x_corr else f"corr-{uuid.uuid4().hex[:10]}"

    # Unified exception handlers matching docs/API_CONTRACT.md error envelope
    @app.exception_handler(UnauthorizedError)
    async def _unauth(_: Request, exc: UnauthorizedError) -> JSONResponse:
        return _error_response(401, exc.code, exc.message)

    @app.exception_handler(ForbiddenError)
    async def _forbid(_: Request, exc: ForbiddenError) -> JSONResponse:
        return _error_response(403, exc.code, exc.message)

    @app.exception_handler(NotFoundError)
    async def _not_found(_: Request, exc: NotFoundError) -> JSONResponse:
        return _error_response(404, "NOT_FOUND", str(exc))

    @app.exception_handler(IdempotencyConflictError)
    async def _idem_conflict(_: Request, exc: IdempotencyConflictError) -> JSONResponse:
        return _error_response(409, exc.code, exc.message, details=exc.details)

    @app.exception_handler(VersionConflictError)
    async def _ver_conflict(_: Request, exc: VersionConflictError) -> JSONResponse:
        return _error_response(409, "VERSION_CONFLICT", exc.message, retryable=True, details=exc.details)

    @app.exception_handler(CapacityExceededError)
    async def _cap_exc(_: Request, exc: CapacityExceededError) -> JSONResponse:
        return _error_response(409, exc.code, exc.message, retryable=True, details=exc.details)

    @app.exception_handler(IncompatibleTripError)
    async def _incompat(_: Request, exc: IncompatibleTripError) -> JSONResponse:
        return _error_response(422, exc.code, exc.message, details=exc.details)

    @app.exception_handler(InvalidStateTransitionError)
    async def _invalid_state(_: Request, exc: InvalidStateTransitionError) -> JSONResponse:
        return _error_response(409, exc.code, exc.message, details=exc.details)

    @app.exception_handler(DomainError)
    async def _domain(_: Request, exc: DomainError) -> JSONResponse:
        return _error_response(400, exc.code, exc.message, details=exc.details)

    @app.exception_handler(ValueError)
    async def _val(_: Request, exc: ValueError) -> JSONResponse:
        return _error_response(400, "VALIDATION_ERROR", str(exc))

    # ------------------------------------------------------------------
    # Health
    # ------------------------------------------------------------------
    @app.get("/v1/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "wintermesh-x",
            "version": __version__,
            "environment": active_env.get("WINTERMESH_ENV", "prod"),
            "require_operator_approval": service.require_operator_approval,
            "allow_simulated_data": service.allow_simulated_data,
            "timestamp": service.clock().isoformat(),
        }

    # ------------------------------------------------------------------
    # Network & Fleet Management
    # ------------------------------------------------------------------
    @app.get("/v1/network/snapshot")
    def network_snapshot(
        data_origin: DataOrigin | None = Query(default=None),
        status: TripStatus | None = Query(default=None),
    ) -> dict[str, Any]:
        return serialize_entity(service.get_network_snapshot(data_origin=data_origin, status=status))

    @app.post("/v1/network/seed", status_code=201)
    def seed_network(
        body: SeedRequest,
        request: Request,
        x_correlation_id: str | None = Header(default=None),
    ) -> dict[str, Any]:
        actor = _auth(request)
        return service.seed_simulated_scenario(
            actor,
            config=SimulationConfig(
                seed=body.seed,
                num_stops=body.num_stops,
                num_vehicles=body.num_vehicles,
                num_bookings=body.num_bookings,
            ),
            correlation_id=_corr(x_correlation_id),
            force_refresh=body.force_refresh,
        )

    @app.post("/v1/stops", status_code=201)
    def create_stop(body: StopRequest, request: Request) -> dict[str, Any]:
        actor = _auth(request)
        stop = Stop(
            stop_id=body.stop_id,
            name=body.name,
            lat=body.lat,
            lon=body.lon,
            is_heated_shelter=body.is_heated_shelter,
            is_wheelchair_accessible=body.is_wheelchair_accessible,
            data_origin=body.data_origin,
        )
        return serialize_entity(service.register_stop(actor, stop))

    @app.post("/v1/routes", status_code=201)
    def create_route(body: RouteRequest, request: Request) -> dict[str, Any]:
        actor = _auth(request)
        route = Route(
            route_id=body.route_id,
            code=body.code,
            name=body.name,
            stops=tuple(RouteStop(**s.model_dump()) for s in body.stops),
            data_origin=body.data_origin,
        )
        return serialize_entity(service.register_route(actor, route))

    @app.post("/v1/vehicles", status_code=201)
    def create_vehicle(body: VehicleRequest, request: Request) -> dict[str, Any]:
        actor = _auth(request)
        veh = Vehicle(
            vehicle_id=body.vehicle_id,
            label=body.label,
            seat_capacity=body.seat_capacity,
            wheelchair_capacity=body.wheelchair_capacity,
            features=frozenset(body.features),
            data_origin=body.data_origin,
        )
        return serialize_entity(service.register_vehicle(actor, veh))

    @app.post("/v1/trips", status_code=201)
    def create_trip(body: TripRequest, request: Request) -> dict[str, Any]:
        actor = _auth(request)
        trip = Trip(
            trip_id=body.trip_id,
            route_id=body.route_id,
            vehicle_id=body.vehicle_id,
            stop_times=tuple(
                TripStop(
                    stop_id=s.stop_id,
                    sequence=s.sequence,
                    scheduled_arrival=_ensure_utc(s.scheduled_arrival),
                    scheduled_departure=_ensure_utc(s.scheduled_departure),
                    delay_seconds=s.delay_seconds,
                )
                for s in body.stop_times
            ),
            max_seat_capacity=body.max_seat_capacity,
            effective_seat_capacity=body.effective_seat_capacity,
            max_wheelchair_capacity=body.max_wheelchair_capacity,
            effective_wheelchair_capacity=body.effective_wheelchair_capacity,
            vehicle_features=frozenset(body.vehicle_features),
            weather_risk=body.weather_risk,
            data_origin=body.data_origin,
            updated_at=service.clock(),
        )
        return serialize_entity(service.register_trip(actor, trip))

    @app.get("/v1/trips/{trip_id}")
    def get_trip(trip_id: str) -> dict[str, Any]:
        trip = service.repo.get_trip(trip_id)
        if trip is None:
            raise NotFoundError(f"Trip '{trip_id}' not found.")
        return {
            "trip": serialize_entity(trip),
            "producer_sequences": service.repo.get_trip_producer_sequences(trip_id),
            "allocations": serialize_entity(service.repo.list_allocations(trip_id=trip_id)),
        }

    @app.get("/v1/trips/{trip_id}/allocations")
    def get_trip_allocations(trip_id: str) -> dict[str, Any]:
        return {"trip_id": trip_id, "allocations": serialize_entity(service.repo.list_allocations(trip_id=trip_id))}

    # ------------------------------------------------------------------
    # Bookings & Reservations
    # ------------------------------------------------------------------
    @app.post("/v1/bookings")
    def create_booking(
        body: BookingRequest,
        request: Request,
        idempotency_key: str | None = Header(default=None),
        x_correlation_id: str | None = Header(default=None),
    ) -> JSONResponse:
        actor = _auth(request)
        idem = _require_idempotency_key(idempotency_key)
        bid = body.booking_id or f"bk-{uuid.uuid4().hex[:10]}"
        booking = PassengerBooking(
            booking_id=bid,
            passenger_ref=body.passenger_ref,
            origin_stop_id=body.origin_stop_id,
            destination_stop_id=body.destination_stop_id,
            earliest_departure=_ensure_utc(body.earliest_departure),
            max_wait_minutes=body.max_wait_minutes,
            party_size=body.party_size,
            wheelchair_count=body.wheelchair_count,
            required_features=frozenset(body.required_features),
            priority_tier=body.priority_tier,
            allocation_status=AllocationStatus.UNASSIGNED,
            data_origin=body.data_origin,
            updated_at=service.clock(),
        )
        res = service.create_booking(
            actor,
            booking=booking,
            preferred_trip_id=body.preferred_trip_id,
            idempotency_key=idem,
            correlation_id=_corr(x_correlation_id),
        )
        return JSONResponse(
            status_code=200 if res.replayed else 201,
            content={
                "booking": serialize_entity(res.booking),
                "allocation": serialize_entity(res.allocation),
                "replayed": res.replayed,
            },
        )

    @app.get("/v1/bookings")
    def list_bookings(trip_id: str | None = Query(default=None)) -> dict[str, Any]:
        return {"bookings": serialize_entity(service.repo.list_bookings(trip_id=trip_id))}

    @app.post("/v1/bookings/{booking_id}/release")
    def release_booking(
        booking_id: str,
        request: Request,
        idempotency_key: str | None = Header(default=None),
        x_correlation_id: str | None = Header(default=None),
    ) -> dict[str, Any]:
        actor = _auth(request)
        idem = _require_idempotency_key(idempotency_key)
        booking, replayed = service.release_booking_allocation(
            actor, booking_id=booking_id, idempotency_key=idem, correlation_id=_corr(x_correlation_id)
        )
        return {"booking": serialize_entity(booking), "replayed": replayed}

    # ------------------------------------------------------------------
    # Disruptions & Driver Updates
    # ------------------------------------------------------------------
    @app.post("/v1/disruptions")
    def create_disruption(
        body: DisruptionRequest,
        request: Request,
        idempotency_key: str | None = Header(default=None),
        x_correlation_id: str | None = Header(default=None),
    ) -> JSONResponse:
        actor = _auth(request)
        idem = _require_idempotency_key(idempotency_key)
        corr = _corr(x_correlation_id)
        event = DisruptionEvent(
            disruption_id=f"dis-{uuid.uuid4().hex[:10]}",
            event_type=body.event_type,
            trip_id=body.trip_id,
            vehicle_id=body.vehicle_id,
            producer_id=body.producer_id or actor.producer_id or actor.actor_id,
            idempotency_key=idem,
            source_sequence=body.source_sequence,
            occurred_at=_ensure_utc(body.occurred_at),
            delay_seconds=body.delay_seconds,
            new_seat_capacity=body.new_seat_capacity,
            new_wheelchair_capacity=body.new_wheelchair_capacity,
            reason=body.reason,
            is_offline_replay=body.is_offline_replay,
            data_origin=body.data_origin,
        )
        res, plan = service.ingest_disruption(
            actor,
            event=event,
            expected_trip_version=body.expected_trip_version,
            auto_replan=body.auto_replan,
            correlation_id=corr,
        )
        status_code = 201
        if res.processing_status == EventProcessingStatus.DUPLICATE_IGNORED:
            status_code = 200
        elif res.processing_status in {
            EventProcessingStatus.REJECTED_STALE,
            EventProcessingStatus.REJECTED_STALE_TIMESTAMP,
            EventProcessingStatus.REJECTED_INVALID_TRANSITION,
        }:
            status_code = 409
        return JSONResponse(
            status_code=status_code,
            content={
                "disruption_id": res.disruption_id,
                "processing_status": res.processing_status.value,
                "reason_code": res.reason_code,
                "conflict_detected": res.conflict_detected,
                "server_revision": res.server_revision,
                "trip_status_after": res.trip.status.value if res.trip else None,
                "recovery_plan": serialize_entity(plan) if plan else None,
                "correlation_id": corr,
            },
        )

    @app.post("/v1/driver/trips/{trip_id}/updates")
    def driver_trip_update(
        trip_id: str,
        body: DriverTripUpdateRequest,
        request: Request,
        idempotency_key: str | None = Header(default=None),
        x_correlation_id: str | None = Header(default=None),
    ) -> JSONResponse:
        wrapped = DisruptionRequest(
            event_type=body.event_type,
            trip_id=trip_id,
            vehicle_id=body.vehicle_id,
            source_sequence=body.source_sequence,
            occurred_at=body.occurred_at,
            delay_seconds=body.delay_seconds,
            new_seat_capacity=body.new_seat_capacity,
            new_wheelchair_capacity=body.new_wheelchair_capacity,
            reason=body.reason,
            expected_trip_version=body.expected_trip_version,
            data_origin=body.data_origin,
            auto_replan=True,
        )
        return create_disruption(wrapped, request, idempotency_key, x_correlation_id)

    # ------------------------------------------------------------------
    # Recovery Plans (Generate, List, Get, Commit, Reject)
    # ------------------------------------------------------------------
    @app.post("/v1/trips/{trip_id}/replan", status_code=201)
    def manual_replan(
        trip_id: str,
        request: Request,
        x_correlation_id: str | None = Header(default=None),
    ) -> dict[str, Any]:
        actor = _auth(request)
        if service.repo.get_trip(trip_id) is None:
            raise NotFoundError(f"Trip '{trip_id}' not found.")
        plan = service.generate_plan_from_current_state(actor, correlation_id=_corr(x_correlation_id))
        return serialize_entity(plan)

    @app.get("/v1/plans")
    def list_plans(status: RecoveryPlanStatus | None = Query(default=None)) -> dict[str, Any]:
        return {"plans": serialize_entity(service.repo.list_recovery_plans(status=status))}

    @app.get("/v1/plans/{plan_id}")
    def get_plan(plan_id: str) -> dict[str, Any]:
        plan = service.repo.get_recovery_plan(plan_id)
        if plan is None:
            raise NotFoundError(f"RecoveryPlan '{plan_id}' not found.")
        return serialize_entity(plan)

    @app.post("/v1/plans/{plan_id}/commit")
    def commit_plan(
        plan_id: str,
        body: PlanCommitRequest,
        request: Request,
        x_correlation_id: str | None = Header(default=None),
    ) -> JSONResponse:
        actor = _auth(request)
        summary = service.commit_plan(
            actor,
            plan_id=plan_id,
            operator_note=body.operator_note,
            correlation_id=_corr(x_correlation_id),
        )
        code = 200 if summary.status == RecoveryPlanStatus.COMMITTED else 409
        return JSONResponse(status_code=code, content=serialize_entity(summary))

    @app.post("/v1/plans/{plan_id}/reject")
    def reject_plan(
        plan_id: str,
        body: PlanRejectRequest,
        request: Request,
        x_correlation_id: str | None = Header(default=None),
    ) -> dict[str, Any]:
        actor = _auth(request)
        plan = service.reject_plan(
            actor, plan_id=plan_id, reason=body.reason, correlation_id=_corr(x_correlation_id)
        )
        return serialize_entity(plan)

    # ------------------------------------------------------------------
    # Offline Driver Batch Sync
    # ------------------------------------------------------------------
    @app.post("/v1/driver-sync/batch")
    def driver_sync_batch(
        body: DriverSyncBatchRequest,
        request: Request,
        x_correlation_id: str | None = Header(default=None),
    ) -> dict[str, Any]:
        actor = _auth(request)
        envelopes = [
            DriverSyncEnvelope(
                event_id=e.event_id,
                idempotency_key=e.idempotency_key,
                producer_id=e.producer_id,
                vehicle_id=e.vehicle_id,
                trip_id=e.trip_id,
                source_sequence=e.source_sequence,
                event_type=e.event_type,
                occurred_at=_ensure_utc(e.occurred_at),
                delay_seconds=e.delay_seconds,
                new_seat_capacity=e.new_seat_capacity,
                new_wheelchair_capacity=e.new_wheelchair_capacity,
                reason=e.reason,
                is_offline_replay=e.is_offline_replay,
                data_origin=e.data_origin,
            )
            for e in body.events
        ]
        results = service.process_driver_sync_batch(
            actor, device_id=body.device_id, envelopes=envelopes, correlation_id=_corr(x_correlation_id)
        )
        return {
            "device_id": body.device_id,
            "processed_at": service.clock().isoformat(),
            "results": serialize_entity(results),
        }

    # ------------------------------------------------------------------
    # Benchmark Artifacts (real measured JSON from backend/benchmarks/)
    # ------------------------------------------------------------------
    @app.get("/v1/benchmarks/results")
    def benchmark_results() -> JSONResponse:
        import json
        from pathlib import Path

        candidate_dirs = [
            Path(__file__).resolve().parents[1] / "benchmarks_data",  # Lambda deployment package
            Path(__file__).resolve().parents[3] / "benchmarks",       # Local repo root
        ]
        target = None
        for bench_dir in candidate_dirs:
            for fname in ("benchmark_multiseed.json", "benchmark_results.json"):
                p = bench_dir / fname
                if p.exists():
                    target = p
                    break
            if target is not None:
                break
        if target is None:
            raise NotFoundError("No benchmark artifact JSON found in deployment package or repo.")
        return JSONResponse(status_code=200, content=json.loads(target.read_text(encoding="utf-8")))

    # ------------------------------------------------------------------
    # Passenger Portal (STRICTLY synthetic SIMULATED demo identities only)
    # ------------------------------------------------------------------
    @app.get("/v1/passenger/demo-bookings")
    def passenger_demo_bookings() -> dict[str, Any]:
        trips_by_id = {t.trip_id: t for t in service.repo.list_trips()}
        allocs_by_booking: dict[str, list[Any]] = {}
        for a in service.repo.list_allocations():
            allocs_by_booking.setdefault(a.booking_id, []).append(a)

        items: list[dict[str, Any]] = []
        for b in service.repo.list_bookings():
            # Security rule: never expose LIVE_REPORTED passenger records publicly!
            if b.data_origin != DataOrigin.SIMULATED:
                continue
            trip = trips_by_id.get(b.current_trip_id) if b.current_trip_id else None
            origin_st = trip.get_stop_time(b.origin_stop_id) if trip else None
            b_allocs = allocs_by_booking.get(b.booking_id, [])
            superseded = [a for a in b_allocs if a.status == AllocationStatus.SUPERSEDED]
            items.append(
                {
                    "booking": serialize_entity(b),
                    "current_trip": serialize_entity(trip) if trip else None,
                    "effective_departure": origin_st.effective_departure.isoformat() if origin_st else None,
                    "estimated_delay_minutes": round((trip.delay_seconds / 60.0), 1) if trip else 0.0,
                    "reassigned_from_trip_id": superseded[-1].trip_id if superseded else None,
                    "is_synthetic_demo": True,
                }
            )
        return {
            "data_origin": DataOrigin.SIMULATED.value,
            "notice": "Public passenger portal displays synthetic SIMULATED demo identities only.",
            "items": items,
        }

    # ------------------------------------------------------------------
    # Dashboard Metrics & Audit Trail
    # ------------------------------------------------------------------
    @app.get("/v1/dashboard/metrics")
    def dashboard_metrics() -> dict[str, Any]:
        return service.get_dashboard_metrics()

    @app.get("/v1/audit")
    def audit_history(
        date: str | None = Query(default=None),
        entity_type: str | None = Query(default=None),
        entity_id: str | None = Query(default=None),
        data_origin: DataOrigin | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        records = service.repo.list_audit_records(
            date_prefix=date,
            entity_type=entity_type,
            entity_id=entity_id,
            data_origin=data_origin,
            limit=limit,
        )
        return {"records": serialize_entity(records)}

    return app
