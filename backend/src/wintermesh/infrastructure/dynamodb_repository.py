"""Production Amazon DynamoDB single-table persistence adapter.

Implements `RepositoryPort` using `boto3` and `TransactWriteItems` matching
`docs/DATA_MODEL.md`. Strictly isolates AWS SDK imports inside `infrastructure/`.

Key safety properties:
  - Aggregates multiple allocation deltas targeting the same `TRIP#{trip_id}`
    into a SINGLE `Update` item inside every transaction.
  - Enforces optimistic version checks, capacity bounds, and bookable-status
    conditions directly inside DynamoDB `ConditionExpression`s.
  - Durable `IDEM#{key}` ledger with SHA-256 request payload fingerprinting.
  - Atomically persists `completed_booking_ids` and `PARTIALLY_COMMITTED` /
    `COMMITTED` state inside each chunk transaction.
  - Append-only `AUDIT#*` items written with `attribute_not_exists(PK)`.
  - Hard assertion enforcing DynamoDB's 100-item `TransactWriteItems` limit.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from wintermesh.application.ports import (
    BookingPersistResult,
    ChunkCommitRequest,
    ChunkCommitResult,
    DisruptionPersistResult,
    NotFoundError,
    VersionConflictError,
)
from wintermesh.domain.enums import (
    AccessibilityFeature,
    AllocationStatus,
    AuditAction,
    ConnectivityState,
    DataOrigin,
    DisruptionType,
    EventProcessingStatus,
    OptimizationMethod,
    PriorityTier,
    ReasonCode,
    RecoveryPlanStatus,
    TripStatus,
)
from wintermesh.domain.errors import (
    CapacityExceededError,
    IdempotencyConflictError,
    InvalidStateTransitionError,
)
from wintermesh.domain.events import DisruptionEvent
from wintermesh.domain.network import Route, RouteStop, Stop, Trip, TripStop, Vehicle
from wintermesh.domain.passenger import Allocation, PassengerBooking
from wintermesh.domain.recovery import (
    AuditRecord,
    CostBreakdown,
    OptimizerWeights,
    ReassignmentProposal,
    RecoveryPlan,
    UnassignedPassenger,
)

MAX_DDB_TXN_ITEMS = 100
DEFAULT_IDEMPOTENCY_TTL_SECONDS = 7 * 24 * 3600


def _to_ddb(value: Any) -> Any:
    """Convert Python floats cleanly to Decimal for DynamoDB."""
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, dict):
        return {k: _to_ddb(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_to_ddb(v) for v in value]
    return value


def _to_float(value: Any) -> float:
    return float(value) if isinstance(value, Decimal) else float(value)


def _parse_dt(iso: str) -> datetime:
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class DynamoDBRepository:
    """Single-table DynamoDB repository supporting AWS DynamoDB and DynamoDB Local."""

    def __init__(
        self,
        table_name: str,
        *,
        region_name: str = "us-east-1",
        endpoint_url: str | None = None,
        boto3_session: Any | None = None,
        idempotency_ttl_seconds: int = DEFAULT_IDEMPOTENCY_TTL_SECONDS,
    ) -> None:
        import boto3  # Local import keeps non-AWS layers 100% free of boto3

        session = boto3_session or boto3.Session(region_name=region_name)
        kwargs: dict[str, Any] = {}
        if endpoint_url:
            kwargs["endpoint_url"] = endpoint_url
        self._resource = session.resource("dynamodb", **kwargs)
        self._client = session.client("dynamodb", **kwargs)
        self.table_name = table_name
        self._table = self._resource.Table(table_name)
        self._idem_ttl_seconds = idempotency_ttl_seconds

    def ensure_table_exists(self) -> None:
        """Create single-table schema with GSI1 and GSI2 if missing (local dev / tests)."""
        existing = self._client.list_tables().get("TableNames", [])
        if self.table_name in existing:
            return
        self._client.create_table(
            TableName=self.table_name,
            BillingMode="PAY_PER_REQUEST",
            KeySchema=[
                {"AttributeName": "PK", "KeyType": "HASH"},
                {"AttributeName": "SK", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "PK", "AttributeType": "S"},
                {"AttributeName": "SK", "AttributeType": "S"},
                {"AttributeName": "GSI1PK", "AttributeType": "S"},
                {"AttributeName": "GSI1SK", "AttributeType": "S"},
                {"AttributeName": "GSI2PK", "AttributeType": "S"},
                {"AttributeName": "GSI2SK", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "entity-status-index",
                    "KeySchema": [
                        {"AttributeName": "GSI1PK", "KeyType": "HASH"},
                        {"AttributeName": "GSI1SK", "KeyType": "RANGE"},
                    ],
                    "Projection": {"ProjectionType": "ALL"},
                },
                {
                    "IndexName": "route-origin-index",
                    "KeySchema": [
                        {"AttributeName": "GSI2PK", "KeyType": "HASH"},
                        {"AttributeName": "GSI2SK", "KeyType": "RANGE"},
                    ],
                    "Projection": {"ProjectionType": "ALL"},
                },
            ],
        )
        waiter = self._client.get_waiter("table_exists")
        waiter.wait(TableName=self.table_name)

    def _transact(self, items: list[dict[str, Any]]) -> None:
        if len(items) > MAX_DDB_TXN_ITEMS:
            raise InvalidStateTransitionError(
                f"Transaction item count {len(items)} exceeds DynamoDB limit {MAX_DDB_TXN_ITEMS}."
            )
        from boto3.dynamodb.types import TypeSerializer

        ser = TypeSerializer()
        serialized_items: list[dict[str, Any]] = []
        for op in items:
            op_name, spec = next(iter(op.items()))
            s_spec = dict(spec)
            if "Item" in s_spec:
                s_spec["Item"] = {k: ser.serialize(v) for k, v in _to_ddb(s_spec["Item"]).items()}
            if "Key" in s_spec:
                s_spec["Key"] = {k: ser.serialize(v) for k, v in _to_ddb(s_spec["Key"]).items()}
            if "ExpressionAttributeValues" in s_spec:
                s_spec["ExpressionAttributeValues"] = {
                    k: ser.serialize(v) for k, v in _to_ddb(s_spec["ExpressionAttributeValues"]).items()
                }
            serialized_items.append({op_name: s_spec})
        self._client.transact_write_items(TransactItems=serialized_items)

    def _get_idem(self, key: str, request_hash: str) -> dict[str, Any] | None:
        res = self._table.get_item(
            Key={"PK": f"IDEM#{key}", "SK": "META"}, ConsistentRead=True
        )
        item = res.get("Item")
        if not item:
            return None
        if item["request_hash"] != request_hash:
            raise IdempotencyConflictError(
                f"Idempotency key '{key}' was already used with a different request payload."
            )
        return json.loads(item["response_body_json"])

    def _idem_put_op(
        self, key: str, request_hash: str, status_code: int, body: dict[str, Any], entity_id: str, now: datetime
    ) -> dict[str, Any]:
        return {
            "Put": {
                "TableName": self.table_name,
                "Item": {
                    "PK": f"IDEM#{key}",
                    "SK": "META",
                    "request_hash": request_hash,
                    "response_status_code": status_code,
                    "response_body_json": json.dumps(body, sort_keys=True),
                    "entity_id": entity_id,
                    "created_at": now.isoformat(),
                    "ttl_epoch": int(now.timestamp()) + self._idem_ttl_seconds,
                },
                "ConditionExpression": "attribute_not_exists(PK)",
            }
        }

    def _audit_put_op(self, record: AuditRecord) -> dict[str, Any]:
        date_str = record.recorded_at.date().isoformat()
        ts_iso = record.recorded_at.isoformat()
        return {
            "Put": {
                "TableName": self.table_name,
                "Item": {
                    "PK": f"AUDIT#{date_str}",
                    "SK": f"{ts_iso}#{record.audit_id}",
                    "GSI1PK": "TYPE#AUDIT",
                    "GSI1SK": f"{ts_iso}#{record.audit_id}",
                    "GSI2PK": f"ENTITY#{record.entity_type}#{record.entity_id}",
                    "GSI2SK": f"{ts_iso}#{record.audit_id}",
                    "audit_id": record.audit_id,
                    "action": record.action.value,
                    "actor_id": record.actor_id,
                    "actor_role": record.actor_role,
                    "entity_type": record.entity_type,
                    "entity_id": record.entity_id,
                    "summary": record.summary,
                    "correlation_id": record.correlation_id,
                    "idempotency_key": record.idempotency_key or "",
                    "previous_audit_id": record.previous_audit_id or "",
                    "data_origin": record.data_origin.value,
                    "details_json": json.dumps(record.details, default=str),
                    "recorded_at": ts_iso,
                },
                "ConditionExpression": "attribute_not_exists(PK)",
            }
        }

    # ------------------------------------------------------------------
    # Serializers / Deserializers
    # ------------------------------------------------------------------
    @staticmethod
    def _trip_to_item(trip: Trip, producer_seqs: dict[str, int] | None = None) -> dict[str, Any]:
        return {
            "PK": f"TRIP#{trip.trip_id}",
            "SK": "META",
            "GSI1PK": "TYPE#TRIP",
            "GSI1SK": trip.trip_id,
            "GSI2PK": f"ROUTE#{trip.route_id}",
            "GSI2SK": f"{trip.stop_times[0].effective_departure.isoformat()}#{trip.trip_id}",
            "trip_id": trip.trip_id,
            "route_id": trip.route_id,
            "vehicle_id": trip.vehicle_id,
            "stop_times_json": json.dumps(
                [
                    {
                        "stop_id": st.stop_id,
                        "sequence": st.sequence,
                        "scheduled_arrival": st.scheduled_arrival.isoformat(),
                        "scheduled_departure": st.scheduled_departure.isoformat(),
                        "delay_seconds": st.delay_seconds,
                    }
                    for st in trip.stop_times
                ]
            ),
            "max_seat_capacity": trip.max_seat_capacity,
            "effective_seat_capacity": trip.effective_seat_capacity,
            "reserved_seats": trip.reserved_seats,
            "max_wheelchair_capacity": trip.max_wheelchair_capacity,
            "effective_wheelchair_capacity": trip.effective_wheelchair_capacity,
            "reserved_wheelchair": trip.reserved_wheelchair,
            "vehicle_features": sorted(f.value for f in trip.vehicle_features),
            "status": trip.status.value,
            "delay_seconds": trip.delay_seconds,
            "weather_risk": Decimal(str(trip.weather_risk)),
            "connectivity_state": trip.connectivity_state.value,
            "last_event_sequence": trip.last_event_sequence,
            "producer_sequences_json": json.dumps(producer_seqs or {}),
            "version": trip.version,
            "data_origin": trip.data_origin.value,
            "updated_at": trip.updated_at.isoformat(),
        }

    @staticmethod
    def _item_to_trip(item: dict[str, Any]) -> Trip:
        raw_stops = json.loads(item["stop_times_json"])
        stops = tuple(
            TripStop(
                stop_id=s["stop_id"],
                sequence=int(s["sequence"]),
                scheduled_arrival=_parse_dt(s["scheduled_arrival"]),
                scheduled_departure=_parse_dt(s["scheduled_departure"]),
                delay_seconds=int(s["delay_seconds"]),
            )
            for s in raw_stops
        )
        return Trip(
            trip_id=item["trip_id"],
            route_id=item["route_id"],
            vehicle_id=item["vehicle_id"],
            stop_times=stops,
            max_seat_capacity=int(item["max_seat_capacity"]),
            effective_seat_capacity=int(item["effective_seat_capacity"]),
            reserved_seats=int(item["reserved_seats"]),
            max_wheelchair_capacity=int(item["max_wheelchair_capacity"]),
            effective_wheelchair_capacity=int(item["effective_wheelchair_capacity"]),
            reserved_wheelchair=int(item["reserved_wheelchair"]),
            vehicle_features=frozenset(AccessibilityFeature(f) for f in item.get("vehicle_features", [])),
            status=TripStatus(item["status"]),
            delay_seconds=int(item["delay_seconds"]),
            weather_risk=_to_float(item.get("weather_risk", 0)),
            connectivity_state=ConnectivityState(item.get("connectivity_state", "ONLINE")),
            last_event_sequence=int(item.get("last_event_sequence", 0)),
            version=int(item["version"]),
            data_origin=DataOrigin(item["data_origin"]),
            updated_at=_parse_dt(item["updated_at"]),
        )

    @staticmethod
    def _booking_to_item(b: PassengerBooking) -> dict[str, Any]:
        return {
            "PK": f"BOOKING#{b.booking_id}",
            "SK": "META",
            "GSI1PK": "TYPE#BOOKING",
            "GSI1SK": b.booking_id,
            "GSI2PK": f"TRIP_BOOKINGS#{b.current_trip_id or 'NONE'}",
            "GSI2SK": b.booking_id,
            "booking_id": b.booking_id,
            "passenger_ref": b.passenger_ref,
            "origin_stop_id": b.origin_stop_id,
            "destination_stop_id": b.destination_stop_id,
            "earliest_departure": b.earliest_departure.isoformat(),
            "max_wait_minutes": b.max_wait_minutes,
            "party_size": b.party_size,
            "wheelchair_count": b.wheelchair_count,
            "required_features": sorted(f.value for f in b.required_features),
            "priority_tier": b.priority_tier.value,
            "preferred_route_id": b.preferred_route_id or "",
            "allocation_status": b.allocation_status.value,
            "current_trip_id": b.current_trip_id or "",
            "current_allocation_id": b.current_allocation_id or "",
            "version": b.version,
            "data_origin": b.data_origin.value,
            "updated_at": b.updated_at.isoformat(),
        }

    @staticmethod
    def _item_to_booking(item: dict[str, Any]) -> PassengerBooking:
        return PassengerBooking(
            booking_id=item["booking_id"],
            passenger_ref=item["passenger_ref"],
            origin_stop_id=item["origin_stop_id"],
            destination_stop_id=item["destination_stop_id"],
            earliest_departure=_parse_dt(item["earliest_departure"]),
            max_wait_minutes=int(item["max_wait_minutes"]),
            party_size=int(item["party_size"]),
            wheelchair_count=int(item["wheelchair_count"]),
            required_features=frozenset(AccessibilityFeature(f) for f in item.get("required_features", [])),
            priority_tier=PriorityTier(item["priority_tier"]),
            preferred_route_id=item.get("preferred_route_id") or None,
            allocation_status=AllocationStatus(item["allocation_status"]),
            current_trip_id=item.get("current_trip_id") or None,
            current_allocation_id=item.get("current_allocation_id") or None,
            version=int(item["version"]),
            data_origin=DataOrigin(item["data_origin"]),
            updated_at=_parse_dt(item["updated_at"]),
        )

    @staticmethod
    def _alloc_to_item(a: Allocation) -> dict[str, Any]:
        return {
            "PK": f"ALLOC#{a.allocation_id}",
            "SK": "META",
            "GSI1PK": "TYPE#ALLOCATION",
            "GSI1SK": f"{a.created_at.isoformat()}#{a.allocation_id}",
            "GSI2PK": f"TRIP_ALLOCS#{a.trip_id}",
            "GSI2SK": a.allocation_id,
            "allocation_id": a.allocation_id,
            "booking_id": a.booking_id,
            "trip_id": a.trip_id,
            "origin_stop_id": a.origin_stop_id,
            "destination_stop_id": a.destination_stop_id,
            "origin_seq": a.origin_seq,
            "dest_seq": a.dest_seq,
            "party_size": a.party_size,
            "wheelchair_count": a.wheelchair_count,
            "status": a.status.value,
            "plan_id": a.plan_id or "",
            "reason_code": a.reason_code.value if a.reason_code else "",
            "data_origin": a.data_origin.value,
            "created_at": a.created_at.isoformat(),
        }

    @staticmethod
    def _item_to_alloc(item: dict[str, Any]) -> Allocation:
        rc = item.get("reason_code") or ""
        return Allocation(
            allocation_id=item["allocation_id"],
            booking_id=item["booking_id"],
            trip_id=item["trip_id"],
            origin_stop_id=item["origin_stop_id"],
            destination_stop_id=item["destination_stop_id"],
            origin_seq=int(item["origin_seq"]),
            dest_seq=int(item["dest_seq"]),
            party_size=int(item["party_size"]),
            wheelchair_count=int(item["wheelchair_count"]),
            status=AllocationStatus(item["status"]),
            plan_id=item.get("plan_id") or None,
            reason_code=ReasonCode(rc) if rc else None,
            data_origin=DataOrigin(item["data_origin"]),
            created_at=_parse_dt(item["created_at"]),
        )

    @staticmethod
    def _plan_to_item(plan: RecoveryPlan, completed_booking_ids: list[str] | None = None) -> dict[str, Any]:
        return {
            "PK": f"PLAN#{plan.plan_id}",
            "SK": "META",
            "GSI1PK": "TYPE#PLAN",
            "GSI1SK": f"{plan.created_at.isoformat()}#{plan.plan_id}",
            "GSI2PK": f"PLAN_STATUS#{plan.status.value}",
            "GSI2SK": f"{plan.created_at.isoformat()}#{plan.plan_id}",
            "plan_id": plan.plan_id,
            "disruption_id": plan.disruption_id or "",
            "payload_json": json.dumps(
                {
                    "proposals": [
                        {
                            "booking_id": p.booking_id,
                            "from_trip_id": p.from_trip_id,
                            "to_trip_id": p.to_trip_id,
                            "origin_stop_id": p.origin_stop_id,
                            "destination_stop_id": p.destination_stop_id,
                            "origin_seq": p.origin_seq,
                            "dest_seq": p.dest_seq,
                            "party_size": p.party_size,
                            "wheelchair_count": p.wheelchair_count,
                            "wait_minutes": p.wait_minutes,
                            "expected_departure": p.expected_departure.isoformat(),
                            "cost_breakdown": {
                                "wait_cost": p.cost_breakdown.wait_cost,
                                "delay_cost": p.cost_breakdown.delay_cost,
                                "route_change_cost": p.cost_breakdown.route_change_cost,
                                "reliability_cost": p.cost_breakdown.reliability_cost,
                                "load_cost": p.cost_breakdown.load_cost,
                                "reassignment_cost": p.cost_breakdown.reassignment_cost,
                                "accessibility_protection_cost": p.cost_breakdown.accessibility_protection_cost,
                            },
                            "reason_code": p.reason_code.value,
                        }
                        for p in plan.proposals
                    ],
                    "unassigned": [
                        {"booking_id": u.booking_id, "reason_code": u.reason_code.value, "detail": u.detail}
                        for u in plan.unassigned
                    ],
                    "weights": {
                        "wait_minute": plan.weights.wait_minute,
                        "arrival_delay_minute": plan.weights.arrival_delay_minute,
                        "route_change_penalty": plan.weights.route_change_penalty,
                        "unreliability_penalty": plan.weights.unreliability_penalty,
                        "load_ratio_penalty": plan.weights.load_ratio_penalty,
                        "reassignment_penalty": plan.weights.reassignment_penalty,
                        "accessibility_protection_penalty": plan.weights.accessibility_protection_penalty,
                    },
                    "trip_versions_snapshot": plan.trip_versions_snapshot,
                    "preserved_allocation_ids": list(plan.preserved_allocation_ids),
                    "validation_errors": list(plan.validation_errors),
                }
            ),
            "objective_score": Decimal(str(plan.objective_score)),
            "status": plan.status.value,
            "requires_operator_approval": plan.requires_operator_approval,
            "approved_by": plan.approved_by or "",
            "committed_allocation_ids": list(plan.committed_allocation_ids),
            "completed_booking_ids": list(completed_booking_ids or []),
            "network_snapshot_version": plan.network_snapshot_version,
            "affected_passenger_count": plan.affected_passenger_count,
            "reassigned_count": plan.reassigned_count,
            "total_delay_minutes": Decimal(str(plan.total_delay_minutes)),
            "capacity_utilization": Decimal(str(plan.capacity_utilization)),
            "execution_time_ms": Decimal(str(plan.execution_time_ms)),
            "optimization_method": plan.optimization_method.value,
            "is_globally_optimal": plan.is_globally_optimal,
            "is_feasible": plan.is_feasible,
            "time_budget_exceeded": plan.time_budget_exceeded,
            "data_origin": plan.data_origin.value,
            "version": plan.version,
            "created_at": plan.created_at.isoformat(),
            "updated_at": plan.updated_at.isoformat(),
        }

    @staticmethod
    def _item_to_plan(item: dict[str, Any]) -> RecoveryPlan:
        data = json.loads(item["payload_json"])
        proposals = tuple(
            ReassignmentProposal(
                booking_id=p["booking_id"],
                from_trip_id=p["from_trip_id"],
                to_trip_id=p["to_trip_id"],
                origin_stop_id=p["origin_stop_id"],
                destination_stop_id=p["destination_stop_id"],
                origin_seq=int(p["origin_seq"]),
                dest_seq=int(p["dest_seq"]),
                party_size=int(p["party_size"]),
                wheelchair_count=int(p["wheelchair_count"]),
                wait_minutes=float(p["wait_minutes"]),
                expected_departure=_parse_dt(p["expected_departure"]),
                cost_breakdown=CostBreakdown(**p["cost_breakdown"]),
                reason_code=ReasonCode(p["reason_code"]),
            )
            for p in data["proposals"]
        )
        unassigned = tuple(
            UnassignedPassenger(
                booking_id=u["booking_id"],
                reason_code=ReasonCode(u["reason_code"]),
                detail=u["detail"],
            )
            for u in data["unassigned"]
        )
        return RecoveryPlan(
            plan_id=item["plan_id"],
            disruption_id=item.get("disruption_id") or None,
            proposals=proposals,
            unassigned=unassigned,
            objective_score=_to_float(item["objective_score"]),
            weights=OptimizerWeights(**data["weights"]),
            trip_versions_snapshot={k: int(v) for k, v in data["trip_versions_snapshot"].items()},
            status=RecoveryPlanStatus(item["status"]),
            requires_operator_approval=bool(item["requires_operator_approval"]),
            approved_by=item.get("approved_by") or None,
            committed_allocation_ids=tuple(item.get("committed_allocation_ids", [])),
            preserved_allocation_ids=tuple(data.get("preserved_allocation_ids", [])),
            network_snapshot_version=int(item["network_snapshot_version"]),
            affected_passenger_count=int(item["affected_passenger_count"]),
            reassigned_count=int(item["reassigned_count"]),
            total_delay_minutes=_to_float(item["total_delay_minutes"]),
            capacity_utilization=_to_float(item["capacity_utilization"]),
            execution_time_ms=_to_float(item["execution_time_ms"]),
            optimization_method=OptimizationMethod(item["optimization_method"]),
            is_globally_optimal=bool(item["is_globally_optimal"]),
            is_feasible=bool(item["is_feasible"]),
            validation_errors=tuple(data.get("validation_errors", [])),
            time_budget_exceeded=bool(item.get("time_budget_exceeded", False)),
            data_origin=DataOrigin(item["data_origin"]),
            version=int(item["version"]),
            created_at=_parse_dt(item["created_at"]),
            updated_at=_parse_dt(item["updated_at"]),
        )

    def _query_gsi1(self, pk_value: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        kwargs: dict[str, Any] = {
            "IndexName": "entity-status-index",
            "KeyConditionExpression": "GSI1PK = :pk",
            "ExpressionAttributeValues": {":pk": pk_value},
        }
        while True:
            resp = self._table.query(**kwargs)
            items.extend(resp.get("Items", []))
            last_key = resp.get("LastEvaluatedKey")
            if not last_key:
                break
            kwargs["ExclusiveStartKey"] = last_key
        return items

    # ------------------------------------------------------------------
    # Network Entities
    # ------------------------------------------------------------------
    def upsert_stop(self, stop: Stop) -> None:
        self._table.put_item(
            Item=_to_ddb(
                {
                    "PK": f"STOP#{stop.stop_id}",
                    "SK": "META",
                    "GSI1PK": "TYPE#STOP",
                    "GSI1SK": stop.stop_id,
                    "stop_id": stop.stop_id,
                    "name": stop.name,
                    "lat": stop.lat,
                    "lon": stop.lon,
                    "is_heated_shelter": stop.is_heated_shelter,
                    "is_wheelchair_accessible": stop.is_wheelchair_accessible,
                    "data_origin": stop.data_origin.value,
                }
            )
        )

    def list_stops(self) -> list[Stop]:
        return [
            Stop(
                stop_id=i["stop_id"],
                name=i["name"],
                lat=_to_float(i["lat"]),
                lon=_to_float(i["lon"]),
                is_heated_shelter=bool(i["is_heated_shelter"]),
                is_wheelchair_accessible=bool(i["is_wheelchair_accessible"]),
                data_origin=DataOrigin(i["data_origin"]),
            )
            for i in self._query_gsi1("TYPE#STOP")
        ]

    def upsert_route(self, route: Route) -> None:
        self._table.put_item(
            Item={
                "PK": f"ROUTE#{route.route_id}",
                "SK": "META",
                "GSI1PK": "TYPE#ROUTE",
                "GSI1SK": route.route_id,
                "route_id": route.route_id,
                "code": route.code,
                "name": route.name,
                "stops_json": json.dumps(
                    [{"stop_id": s.stop_id, "sequence": s.sequence, "offset_seconds": s.offset_seconds} for s in route.stops]
                ),
                "data_origin": route.data_origin.value,
            }
        )

    def list_routes(self) -> list[Route]:
        return [
            Route(
                route_id=i["route_id"],
                code=i["code"],
                name=i["name"],
                stops=tuple(RouteStop(**s) for s in json.loads(i["stops_json"])),
                data_origin=DataOrigin(i["data_origin"]),
            )
            for i in self._query_gsi1("TYPE#ROUTE")
        ]

    def upsert_vehicle(self, vehicle: Vehicle) -> None:
        self._table.put_item(
            Item={
                "PK": f"VEHICLE#{vehicle.vehicle_id}",
                "SK": "META",
                "GSI1PK": "TYPE#VEHICLE",
                "GSI1SK": vehicle.vehicle_id,
                "vehicle_id": vehicle.vehicle_id,
                "label": vehicle.label,
                "seat_capacity": vehicle.seat_capacity,
                "wheelchair_capacity": vehicle.wheelchair_capacity,
                "features": sorted(f.value for f in vehicle.features),
                "connectivity_state": vehicle.connectivity_state.value,
                "last_telemetry_sequence": vehicle.last_telemetry_sequence,
                "last_seen_at": vehicle.last_seen_at.isoformat() if vehicle.last_seen_at else "",
                "data_origin": vehicle.data_origin.value,
                "version": vehicle.version,
            }
        )

    def get_vehicle(self, vehicle_id: str) -> Vehicle | None:
        i = self._table.get_item(Key={"PK": f"VEHICLE#{vehicle_id}", "SK": "META"}, ConsistentRead=True).get("Item")
        if not i:
            return None
        return Vehicle(
            vehicle_id=i["vehicle_id"],
            label=i["label"],
            seat_capacity=int(i["seat_capacity"]),
            wheelchair_capacity=int(i["wheelchair_capacity"]),
            features=frozenset(AccessibilityFeature(f) for f in i.get("features", [])),
            connectivity_state=ConnectivityState(i["connectivity_state"]),
            last_telemetry_sequence=int(i["last_telemetry_sequence"]),
            last_seen_at=_parse_dt(i["last_seen_at"]) if i.get("last_seen_at") else None,
            data_origin=DataOrigin(i["data_origin"]),
            version=int(i["version"]),
        )

    def list_vehicles(self) -> list[Vehicle]:
        return [
            Vehicle(
                vehicle_id=i["vehicle_id"],
                label=i["label"],
                seat_capacity=int(i["seat_capacity"]),
                wheelchair_capacity=int(i["wheelchair_capacity"]),
                features=frozenset(AccessibilityFeature(f) for f in i.get("features", [])),
                connectivity_state=ConnectivityState(i["connectivity_state"]),
                last_telemetry_sequence=int(i["last_telemetry_sequence"]),
                last_seen_at=_parse_dt(i["last_seen_at"]) if i.get("last_seen_at") else None,
                data_origin=DataOrigin(i["data_origin"]),
                version=int(i["version"]),
            )
            for i in self._query_gsi1("TYPE#VEHICLE")
        ]

    def register_trip(self, trip: Trip) -> None:
        self._table.put_item(Item=self._trip_to_item(trip))

    def get_trip(self, trip_id: str) -> Trip | None:
        i = self._table.get_item(Key={"PK": f"TRIP#{trip_id}", "SK": "META"}, ConsistentRead=True).get("Item")
        return self._item_to_trip(i) if i else None

    def list_trips(self) -> list[Trip]:
        return [self._item_to_trip(i) for i in self._query_gsi1("TYPE#TRIP")]

    def get_trip_producer_sequences(self, trip_id: str) -> dict[str, int]:
        i = self._table.get_item(Key={"PK": f"TRIP#{trip_id}", "SK": "META"}, ConsistentRead=True).get("Item")
        if not i:
            return {}
        return {k: int(v) for k, v in json.loads(i.get("producer_sequences_json", "{}")).items()}

    # ------------------------------------------------------------------
    # Bookings & Atomic Reservations
    # ------------------------------------------------------------------
    def get_booking(self, booking_id: str) -> PassengerBooking | None:
        i = self._table.get_item(Key={"PK": f"BOOKING#{booking_id}", "SK": "META"}, ConsistentRead=True).get("Item")
        return self._item_to_booking(i) if i else None

    def list_bookings(self, *, trip_id: str | None = None) -> list[PassengerBooking]:
        items = self._query_gsi1("TYPE#BOOKING")
        bookings = [self._item_to_booking(i) for i in items]
        if trip_id is not None:
            bookings = [b for b in bookings if b.current_trip_id == trip_id]
        return sorted(bookings, key=lambda b: b.booking_id)

    def list_allocations(self, *, trip_id: str | None = None) -> list[Allocation]:
        items = self._query_gsi1("TYPE#ALLOCATION")
        allocs = [self._item_to_alloc(i) for i in items]
        if trip_id is not None:
            allocs = [a for a in allocs if a.trip_id == trip_id]
        return sorted(allocs, key=lambda a: (a.created_at, a.allocation_id))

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
    ) -> BookingPersistResult:
        replay = self._get_idem(idempotency_key, request_hash)
        if replay is not None:
            prev_b = self.get_booking(booking.booking_id)
            prev_a = (
                self._get_alloc(prev_b.current_allocation_id)
                if (prev_b and prev_b.current_allocation_id)
                else None
            )
            assert prev_b is not None
            return BookingPersistResult(booking=prev_b, allocation=prev_a, replayed=True, stored_response=replay)

        summary = {
            "booking_id": booking.booking_id,
            "allocation_id": allocation.allocation_id if allocation else None,
            "trip_id": trip_id,
            "allocation_status": booking.allocation_status.value,
        }
        ops: list[dict[str, Any]] = [
            self._idem_put_op(idempotency_key, request_hash, 201, summary, booking.booking_id, now),
            {
                "Put": {
                    "TableName": self.table_name,
                    "Item": self._booking_to_item(booking),
                    "ConditionExpression": "attribute_not_exists(PK)",
                }
            },
            self._audit_put_op(audit),
        ]
        if trip_id is not None and allocation is not None:
            ops.append(
                {
                    "Put": {
                        "TableName": self.table_name,
                        "Item": self._alloc_to_item(allocation),
                        "ConditionExpression": "attribute_not_exists(PK)",
                    }
                }
            )
            trip = self.get_trip(trip_id)
            if trip is None:
                raise NotFoundError(f"Trip '{trip_id}' not found.")
            ver = expected_trip_version if expected_trip_version is not None else trip.version
            max_allowed_seats = trip.effective_seat_capacity - allocation.party_size
            max_allowed_wc = trip.effective_wheelchair_capacity - allocation.wheelchair_count
            ops.append(
                {
                    "Update": {
                        "TableName": self.table_name,
                        "Key": {"PK": f"TRIP#{trip_id}", "SK": "META"},
                        "UpdateExpression": (
                            "SET reserved_seats = reserved_seats + :s, "
                            "reserved_wheelchair = reserved_wheelchair + :w, "
                            "version = version + :one, updated_at = :now"
                        ),
                        "ConditionExpression": (
                            "version = :ev AND #st IN (:s1, :s2, :s3) "
                            "AND reserved_seats <= :max_s "
                            "AND reserved_wheelchair <= :max_w"
                        ),
                        "ExpressionAttributeNames": {"#st": "status"},
                        "ExpressionAttributeValues": {
                            ":s": allocation.party_size,
                            ":w": allocation.wheelchair_count,
                            ":one": 1,
                            ":ev": ver,
                            ":s1": TripStatus.SCHEDULED.value,
                            ":s2": TripStatus.DELAYED.value,
                            ":s3": TripStatus.RESTORED.value,
                            ":max_s": max_allowed_seats,
                            ":max_w": max_allowed_wc,
                            ":now": now.isoformat(),
                        },
                    }
                }
            )

        try:
            self._transact(ops)
        except Exception as exc:
            if "TransactionCanceledException" in type(exc).__name__ or "TransactionCanceled" in str(exc):
                # Re-check idempotency in case of simultaneous duplicate race
                replay = self._get_idem(idempotency_key, request_hash)
                if replay is not None:
                    prev_b = self.get_booking(booking.booking_id)
                    assert prev_b is not None
                    return BookingPersistResult(booking=prev_b, allocation=None, replayed=True, stored_response=replay)
                if self.get_booking(booking.booking_id) is not None:
                    raise VersionConflictError(
                        f"Booking '{booking.booking_id}' already exists."
                    ) from exc
                if trip_id is not None and allocation is not None:
                    fresh_trip = self.get_trip(trip_id)
                    if fresh_trip is not None and (
                        fresh_trip.available_seats < allocation.party_size
                        or fresh_trip.available_wheelchair < allocation.wheelchair_count
                    ):
                        raise CapacityExceededError(
                            f"Trip '{trip_id}' lacks required capacity "
                            f"(available seats={fresh_trip.available_seats}, wc={fresh_trip.available_wheelchair})."
                        ) from exc
                    raise VersionConflictError(
                        f"Concurrent modification detected on trip '{trip_id}' while reserving seat."
                    ) from exc
                raise VersionConflictError(
                    f"Atomic booking transaction conflicted for booking '{booking.booking_id}'."
                ) from exc
            raise
        return BookingPersistResult(booking=booking, allocation=allocation, replayed=False)

    def _get_alloc(self, allocation_id: str) -> Allocation | None:
        i = self._table.get_item(Key={"PK": f"ALLOC#{allocation_id}", "SK": "META"}, ConsistentRead=True).get("Item")
        return self._item_to_alloc(i) if i else None

    def release_allocation_atomic(
        self,
        *,
        booking_id: str,
        idempotency_key: str,
        request_hash: str,
        audit: AuditRecord,
        now: datetime,
    ) -> tuple[PassengerBooking, bool]:
        replay = self._get_idem(idempotency_key, request_hash)
        if replay is not None:
            b = self.get_booking(booking_id)
            assert b is not None
            return b, True

        booking = self.get_booking(booking_id)
        if booking is None:
            raise NotFoundError(f"Booking '{booking_id}' not found.")

        ops: list[dict[str, Any]] = [
            self._idem_put_op(
                idempotency_key,
                request_hash,
                200,
                {"booking_id": booking_id, "allocation_status": AllocationStatus.RELEASED.value},
                booking_id,
                now,
            ),
            {
                "Update": {
                    "TableName": self.table_name,
                    "Key": {"PK": f"BOOKING#{booking_id}", "SK": "META"},
                    "UpdateExpression": (
                        "SET allocation_status = :st, current_trip_id = :empty, "
                        "current_allocation_id = :empty, version = version + :one, updated_at = :now"
                    ),
                    "ConditionExpression": "version = :ev",
                    "ExpressionAttributeValues": {
                        ":st": AllocationStatus.RELEASED.value,
                        ":empty": "",
                        ":one": 1,
                        ":ev": booking.version,
                        ":now": now.isoformat(),
                    },
                }
            },
            self._audit_put_op(audit),
        ]
        if booking.current_allocation_id and booking.current_trip_id:
            alloc = self._get_alloc(booking.current_allocation_id)
            trip = self.get_trip(booking.current_trip_id)
            if alloc and alloc.status == AllocationStatus.CONFIRMED and trip:
                ops.append(
                    {
                        "Update": {
                            "TableName": self.table_name,
                            "Key": {"PK": f"ALLOC#{alloc.allocation_id}", "SK": "META"},
                            "UpdateExpression": "SET #st = :rel",
                            "ExpressionAttributeNames": {"#st": "status"},
                            "ExpressionAttributeValues": {":rel": AllocationStatus.RELEASED.value},
                        }
                    }
                )
                ops.append(
                    {
                        "Update": {
                            "TableName": self.table_name,
                            "Key": {"PK": f"TRIP#{trip.trip_id}", "SK": "META"},
                            "UpdateExpression": (
                                "SET reserved_seats = reserved_seats - :s, "
                                "reserved_wheelchair = reserved_wheelchair - :w, "
                                "version = version + :one, updated_at = :now"
                            ),
                            "ConditionExpression": "version = :tv AND reserved_seats >= :s AND reserved_wheelchair >= :w",
                            "ExpressionAttributeValues": {
                                ":s": alloc.party_size,
                                ":w": alloc.wheelchair_count,
                                ":one": 1,
                                ":tv": trip.version,
                                ":now": now.isoformat(),
                            },
                        }
                    }
                )
        self._transact(ops)
        updated = self.get_booking(booking_id)
        assert updated is not None
        return updated, False

    # ------------------------------------------------------------------
    # Disruptions (Per-Producer Sequences + Authoritative Server Version)
    # ------------------------------------------------------------------
    def apply_disruption_atomic(
        self,
        *,
        event: DisruptionEvent,
        request_hash: str,
        expected_trip_version: int | None,
        audit: AuditRecord,
        now: datetime,
        max_stale_seconds: int = 900,
    ) -> DisruptionPersistResult:
        replay = self._get_idem(event.idempotency_key, request_hash)
        if replay is not None:
            return DisruptionPersistResult(
                disruption_id=str(replay["disruption_id"]),
                processing_status=EventProcessingStatus.DUPLICATE_IGNORED,
                trip=self.get_trip(event.trip_id),
                replayed=True,
                server_revision=replay.get("server_revision"),
                stored_response=replay,
            )

        raw = self._table.get_item(
            Key={"PK": f"TRIP#{event.trip_id}", "SK": "META"}, ConsistentRead=True
        ).get("Item")
        if not raw:
            raise NotFoundError(f"Trip '{event.trip_id}' not found.")
        trip = self._item_to_trip(raw)
        producer_seqs: dict[str, int] = {
            k: int(v) for k, v in json.loads(raw.get("producer_sequences_json", "{}")).items()
        }

        if expected_trip_version is not None and trip.version != expected_trip_version:
            raise VersionConflictError(
                f"Trip '{event.trip_id}' version mismatch (expected {expected_trip_version}, actual {trip.version})."
            )

        last_seq = producer_seqs.get(event.producer_id, 0)
        if event.source_sequence <= last_seq:
            body = {
                "disruption_id": event.disruption_id,
                "processing_status": EventProcessingStatus.REJECTED_STALE.value,
                "reason_code": "STALE_PRODUCER_SEQUENCE",
                "server_revision": trip.version,
            }
            stale_audit = AuditRecord(
                audit_id=audit.audit_id,
                action=AuditAction.EVENT_REJECTED_STALE,
                actor_id=audit.actor_id,
                actor_role=audit.actor_role,
                entity_type=audit.entity_type,
                entity_id=audit.entity_id,
                summary=(
                    f"Rejected stale update on {event.trip_id} from {event.producer_id}: "
                    f"seq {event.source_sequence} <= {last_seq}"
                ),
                correlation_id=audit.correlation_id,
                idempotency_key=audit.idempotency_key,
                data_origin=audit.data_origin,
                details=audit.details,
                recorded_at=audit.recorded_at,
            )
            self._transact(
                [
                    self._idem_put_op(event.idempotency_key, request_hash, 200, body, event.disruption_id, now),
                    self._audit_put_op(stale_audit),
                ]
            )
            return DisruptionPersistResult(
                disruption_id=event.disruption_id,
                processing_status=EventProcessingStatus.REJECTED_STALE,
                trip=trip,
                reason_code="STALE_PRODUCER_SEQUENCE",
                server_revision=trip.version,
            )

        if (
            event.data_origin == DataOrigin.LIVE_REPORTED
            and not event.is_offline_replay
            and (now - event.occurred_at).total_seconds() > max_stale_seconds
        ):
            body = {
                "disruption_id": event.disruption_id,
                "processing_status": EventProcessingStatus.REJECTED_STALE_TIMESTAMP.value,
                "reason_code": "STALE_TIMESTAMP",
                "server_revision": trip.version,
            }
            self._transact([self._idem_put_op(event.idempotency_key, request_hash, 200, body, event.disruption_id, now)])
            return DisruptionPersistResult(
                disruption_id=event.disruption_id,
                processing_status=EventProcessingStatus.REJECTED_STALE_TIMESTAMP,
                trip=trip,
                reason_code="STALE_TIMESTAMP",
                server_revision=trip.version,
            )

        if trip.status == TripStatus.COMPLETED or (
            event.event_type in {DisruptionType.VEHICLE_DELAYED, DisruptionType.CAPACITY_REDUCED}
            and trip.status in {TripStatus.CANCELLED, TripStatus.OUT_OF_SERVICE}
        ):
            body = {
                "disruption_id": event.disruption_id,
                "processing_status": EventProcessingStatus.REJECTED_INVALID_TRANSITION.value,
                "reason_code": "INVALID_TRIP_STATE_TRANSITION",
                "server_revision": trip.version,
            }
            self._transact([self._idem_put_op(event.idempotency_key, request_hash, 200, body, event.disruption_id, now)])
            return DisruptionPersistResult(
                disruption_id=event.disruption_id,
                processing_status=EventProcessingStatus.REJECTED_INVALID_TRANSITION,
                trip=trip,
                reason_code="INVALID_TRIP_STATE_TRANSITION",
                server_revision=trip.version,
            )

        conflict_detected = any(pid != event.producer_id for pid in producer_seqs)
        producer_seqs[event.producer_id] = event.source_sequence

        new_status = trip.status
        new_eff_seats = trip.effective_seat_capacity
        new_eff_wc = trip.effective_wheelchair_capacity
        new_delay = trip.delay_seconds
        new_stops = trip.stop_times

        if event.event_type == DisruptionType.VEHICLE_CANCELLED:
            new_status, new_eff_seats, new_eff_wc = TripStatus.CANCELLED, 0, 0
        elif event.event_type == DisruptionType.VEHICLE_DELAYED:
            new_status, new_delay = TripStatus.DELAYED, event.delay_seconds
            new_stops = tuple(
                TripStop(s.stop_id, s.sequence, s.scheduled_arrival, s.scheduled_departure, new_delay)
                for s in trip.stop_times
            )
        elif event.event_type == DisruptionType.CAPACITY_REDUCED:
            if event.new_seat_capacity is not None:
                new_eff_seats = min(trip.max_seat_capacity, event.new_seat_capacity)
            if event.new_wheelchair_capacity is not None:
                new_eff_wc = min(trip.max_wheelchair_capacity, event.new_wheelchair_capacity)
        else:
            new_status = TripStatus.RESTORED
            new_delay = event.delay_seconds
            new_eff_seats = (
                min(trip.max_seat_capacity, event.new_seat_capacity)
                if event.new_seat_capacity is not None
                else trip.max_seat_capacity
            )
            new_eff_wc = (
                min(trip.max_wheelchair_capacity, event.new_wheelchair_capacity)
                if event.new_wheelchair_capacity is not None
                else trip.max_wheelchair_capacity
            )
            new_stops = tuple(
                TripStop(s.stop_id, s.sequence, s.scheduled_arrival, s.scheduled_departure, new_delay)
                for s in trip.stop_times
            )

        new_ver = trip.version + 1
        new_trip = Trip(
            trip_id=trip.trip_id,
            route_id=trip.route_id,
            vehicle_id=trip.vehicle_id,
            stop_times=new_stops,
            max_seat_capacity=trip.max_seat_capacity,
            effective_seat_capacity=new_eff_seats,
            reserved_seats=trip.reserved_seats,
            max_wheelchair_capacity=trip.max_wheelchair_capacity,
            effective_wheelchair_capacity=new_eff_wc,
            reserved_wheelchair=trip.reserved_wheelchair,
            vehicle_features=trip.vehicle_features,
            status=new_status,
            delay_seconds=new_delay,
            weather_risk=trip.weather_risk,
            connectivity_state=trip.connectivity_state,
            last_event_sequence=max(trip.last_event_sequence, event.source_sequence),
            version=new_ver,
            data_origin=trip.data_origin,
            updated_at=now,
        )
        body = {
            "disruption_id": event.disruption_id,
            "processing_status": EventProcessingStatus.APPLIED.value,
            "server_revision": new_ver,
            "conflict_detected": conflict_detected,
        }
        ops: list[dict[str, Any]] = [
            self._idem_put_op(event.idempotency_key, request_hash, 201, body, event.disruption_id, now),
            {
                "Put": {
                    "TableName": self.table_name,
                    "Item": self._trip_to_item(new_trip, producer_seqs),
                    "ConditionExpression": "version = :ev",
                    "ExpressionAttributeValues": {":ev": trip.version},
                }
            },
            {
                "Put": {
                    "TableName": self.table_name,
                    "Item": {
                        "PK": f"DISRUPTION#{event.disruption_id}",
                        "SK": "META",
                        "GSI1PK": "TYPE#DISRUPTION",
                        "GSI1SK": f"{event.occurred_at.isoformat()}#{event.disruption_id}",
                        "disruption_id": event.disruption_id,
                        "event_type": event.event_type.value,
                        "trip_id": event.trip_id,
                        "vehicle_id": event.vehicle_id,
                        "producer_id": event.producer_id,
                        "idempotency_key": event.idempotency_key,
                        "source_sequence": event.source_sequence,
                        "occurred_at": event.occurred_at.isoformat(),
                        "received_at": now.isoformat(),
                        "delay_seconds": event.delay_seconds,
                        "new_seat_capacity": event.new_seat_capacity if event.new_seat_capacity is not None else -1,
                        "new_wheelchair_capacity": event.new_wheelchair_capacity if event.new_wheelchair_capacity is not None else -1,
                        "reason": event.reason,
                        "is_offline_replay": event.is_offline_replay,
                        "data_origin": event.data_origin.value,
                        "processing_status": EventProcessingStatus.APPLIED.value,
                    },
                }
            },
            self._audit_put_op(audit),
        ]
        try:
            self._transact(ops)
        except Exception as exc:
            if "TransactionCanceled" in type(exc).__name__ or "TransactionCanceled" in str(exc):
                raise VersionConflictError(
                    f"Concurrent modification detected on trip '{event.trip_id}'."
                ) from exc
            raise
        return DisruptionPersistResult(
            disruption_id=event.disruption_id,
            processing_status=EventProcessingStatus.APPLIED,
            trip=new_trip,
            conflict_detected=conflict_detected,
            server_revision=new_ver,
            stored_response=body,
        )

    def list_disruptions(self) -> list[DisruptionEvent]:
        out: list[DisruptionEvent] = []
        for i in self._query_gsi1("TYPE#DISRUPTION"):
            sc = int(i["new_seat_capacity"])
            wc = int(i["new_wheelchair_capacity"])
            out.append(
                DisruptionEvent(
                    disruption_id=i["disruption_id"],
                    event_type=DisruptionType(i["event_type"]),
                    trip_id=i["trip_id"],
                    vehicle_id=i["vehicle_id"],
                    producer_id=i["producer_id"],
                    idempotency_key=i["idempotency_key"],
                    source_sequence=int(i["source_sequence"]),
                    occurred_at=_parse_dt(i["occurred_at"]),
                    received_at=_parse_dt(i["received_at"]),
                    delay_seconds=int(i["delay_seconds"]),
                    new_seat_capacity=None if sc < 0 else sc,
                    new_wheelchair_capacity=None if wc < 0 else wc,
                    reason=i.get("reason", ""),
                    is_offline_replay=bool(i.get("is_offline_replay", False)),
                    data_origin=DataOrigin(i["data_origin"]),
                    processing_status=EventProcessingStatus(i["processing_status"]),
                )
            )
        return out

    # ------------------------------------------------------------------
    # Recovery Plans & Safe Chunked Atomic Commit
    # ------------------------------------------------------------------
    def save_recovery_plan(self, plan: RecoveryPlan, *, audit: AuditRecord | None = None) -> None:
        ops: list[dict[str, Any]] = [
            {"Put": {"TableName": self.table_name, "Item": self._plan_to_item(plan)}}
        ]
        if audit is not None:
            ops.append(self._audit_put_op(audit))
        self._transact(ops)

    def get_recovery_plan(self, plan_id: str) -> RecoveryPlan | None:
        i = self._table.get_item(Key={"PK": f"PLAN#{plan_id}", "SK": "META"}, ConsistentRead=True).get("Item")
        return self._item_to_plan(i) if i else None

    def list_recovery_plans(self, *, status: RecoveryPlanStatus | None = None) -> list[RecoveryPlan]:
        plans = [self._item_to_plan(i) for i in self._query_gsi1("TYPE#PLAN")]
        if status is not None:
            plans = [p for p in plans if p.status == status]
        return sorted(plans, key=lambda p: (p.created_at, p.plan_id), reverse=True)

    def get_plan_completed_booking_ids(self, plan_id: str) -> set[str]:
        i = self._table.get_item(Key={"PK": f"PLAN#{plan_id}", "SK": "META"}, ConsistentRead=True).get("Item")
        return set(i.get("completed_booking_ids", [])) if i else set()

    def commit_plan_chunk_atomic(self, request: ChunkCommitRequest) -> ChunkCommitResult:
        replay = self._get_idem(request.chunk_idempotency_key, request.request_hash)
        raw_plan = self._table.get_item(
            Key={"PK": f"PLAN#{request.plan_id}", "SK": "META"}, ConsistentRead=True
        ).get("Item")
        if not raw_plan:
            raise NotFoundError(f"RecoveryPlan '{request.plan_id}' not found.")
        plan = self._item_to_plan(raw_plan)
        if replay is not None:
            return ChunkCommitResult(
                chunk_index=request.chunk_index,
                replayed=True,
                plan=plan,
                committed_booking_ids=tuple(replay["committed_booking_ids"]),
                committed_allocation_ids=tuple(replay["committed_allocation_ids"]),
                updated_trip_versions={},
                audit_id=str(replay["audit_id"]),
            )

        # Aggregate deltas per trip_id so each DynamoDB item is written AT MOST ONCE
        seat_deltas: dict[str, int] = {}
        wc_deltas: dict[str, int] = {}
        old_alloc_ids: list[str] = []
        booking_snapshots: dict[str, PassengerBooking] = {}

        for prop in request.proposals:
            b = self.get_booking(prop.booking_id)
            if b is None:
                raise NotFoundError(f"Booking '{prop.booking_id}' not found.")
            booking_snapshots[prop.booking_id] = b
            if prop.from_trip_id and prop.from_trip_id != prop.to_trip_id and b.current_allocation_id:
                old_a = self._get_alloc(b.current_allocation_id)
                if old_a and old_a.status == AllocationStatus.CONFIRMED:
                    old_alloc_ids.append(old_a.allocation_id)
                    seat_deltas[prop.from_trip_id] = seat_deltas.get(prop.from_trip_id, 0) - old_a.party_size
                    wc_deltas[prop.from_trip_id] = wc_deltas.get(prop.from_trip_id, 0) - old_a.wheelchair_count
            seat_deltas[prop.to_trip_id] = seat_deltas.get(prop.to_trip_id, 0) + prop.party_size
            wc_deltas[prop.to_trip_id] = wc_deltas.get(prop.to_trip_id, 0) + prop.wheelchair_count

        target_trip_ids = {p.to_trip_id for p in request.proposals}
        trip_ops: list[dict[str, Any]] = []
        updated_trip_versions: dict[str, int] = {}

        for tid, expected_ver in sorted(request.expected_trip_versions.items()):
            trip = self.get_trip(tid)
            if trip is None:
                raise NotFoundError(f"Trip '{tid}' not found.")
            ds = seat_deltas.get(tid, 0)
            dw = wc_deltas.get(tid, 0)
            if trip.version != expected_ver:
                raise VersionConflictError(f"Trip '{tid}' version changed before commit.")
            cond = "version = :ev"
            vals: dict[str, Any] = {
                ":ds": ds,
                ":dw": dw,
                ":one": 1,
                ":ev": expected_ver,
                ":now": request.now.isoformat(),
            }
            names: dict[str, str] = {}
            if tid in target_trip_ids:
                cond += " AND #st IN (:s1, :s2, :s3) AND reserved_seats <= :max_s AND reserved_wheelchair <= :max_w"
                names["#st"] = "status"
                vals.update(
                    {
                        ":s1": TripStatus.SCHEDULED.value,
                        ":s2": TripStatus.DELAYED.value,
                        ":s3": TripStatus.RESTORED.value,
                        ":max_s": trip.effective_seat_capacity - ds,
                        ":max_w": trip.effective_wheelchair_capacity - dw,
                    }
                )
            elif ds < 0 or dw < 0:
                cond += " AND reserved_seats >= :min_s AND reserved_wheelchair >= :min_w"
                vals.update({":min_s": abs(ds), ":min_w": abs(dw)})

            upd: dict[str, Any] = {
                "TableName": self.table_name,
                "Key": {"PK": f"TRIP#{tid}", "SK": "META"},
                "UpdateExpression": (
                    "SET reserved_seats = reserved_seats + :ds, "
                    "reserved_wheelchair = reserved_wheelchair + :dw, "
                    "version = version + :one, updated_at = :now"
                ),
                "ConditionExpression": cond,
                "ExpressionAttributeValues": vals,
            }
            if names:
                upd["ExpressionAttributeNames"] = names
            trip_ops.append({"Update": upd})
            updated_trip_versions[tid] = expected_ver + 1

        new_alloc_ids: list[str] = []
        new_booking_ids: list[str] = []
        alloc_booking_ops: list[dict[str, Any]] = []

        for old_aid in old_alloc_ids:
            alloc_booking_ops.append(
                {
                    "Update": {
                        "TableName": self.table_name,
                        "Key": {"PK": f"ALLOC#{old_aid}", "SK": "META"},
                        "UpdateExpression": "SET #st = :sup",
                        "ExpressionAttributeNames": {"#st": "status"},
                        "ExpressionAttributeValues": {":sup": AllocationStatus.SUPERSEDED.value},
                    }
                }
            )

        for prop in request.proposals:
            b = booking_snapshots[prop.booking_id]
            aid = f"al-{uuid.uuid4().hex[:12]}"
            new_alloc = Allocation(
                allocation_id=aid,
                booking_id=prop.booking_id,
                trip_id=prop.to_trip_id,
                origin_stop_id=prop.origin_stop_id,
                destination_stop_id=prop.destination_stop_id,
                origin_seq=prop.origin_seq,
                dest_seq=prop.dest_seq,
                party_size=prop.party_size,
                wheelchair_count=prop.wheelchair_count,
                status=AllocationStatus.CONFIRMED,
                plan_id=request.plan_id,
                reason_code=prop.reason_code,
                data_origin=request.data_origin,
                created_at=request.now,
            )
            alloc_booking_ops.append(
                {
                    "Put": {
                        "TableName": self.table_name,
                        "Item": self._alloc_to_item(new_alloc),
                        "ConditionExpression": "attribute_not_exists(PK)",
                    }
                }
            )
            alloc_booking_ops.append(
                {
                    "Update": {
                        "TableName": self.table_name,
                        "Key": {"PK": f"BOOKING#{prop.booking_id}", "SK": "META"},
                        "UpdateExpression": (
                            "SET allocation_status = :st, current_trip_id = :tid, "
                            "current_allocation_id = :aid, version = version + :one, updated_at = :now"
                        ),
                        "ConditionExpression": "version = :ev",
                        "ExpressionAttributeValues": {
                            ":st": AllocationStatus.CONFIRMED.value,
                            ":tid": prop.to_trip_id,
                            ":aid": aid,
                            ":one": 1,
                            ":ev": request.expected_booking_versions[prop.booking_id],
                            ":now": request.now.isoformat(),
                        },
                    }
                }
            )
            new_alloc_ids.append(aid)
            new_booking_ids.append(prop.booking_id)

        completed_all = sorted(set(raw_plan.get("completed_booking_ids", [])) | set(new_booking_ids))
        all_alloc_ids = tuple(plan.committed_allocation_ids) + tuple(new_alloc_ids)
        new_status = (
            RecoveryPlanStatus.COMMITTED
            if len(completed_all) >= len(plan.proposals)
            else RecoveryPlanStatus.PARTIALLY_COMMITTED
        )
        updated_plan = RecoveryPlan(
            plan_id=plan.plan_id,
            disruption_id=plan.disruption_id,
            proposals=plan.proposals,
            unassigned=plan.unassigned,
            objective_score=plan.objective_score,
            weights=plan.weights,
            trip_versions_snapshot=plan.trip_versions_snapshot,
            status=new_status,
            requires_operator_approval=plan.requires_operator_approval,
            approved_by=request.actor_id,
            committed_allocation_ids=all_alloc_ids,
            preserved_allocation_ids=plan.preserved_allocation_ids,
            network_snapshot_version=plan.network_snapshot_version,
            affected_passenger_count=plan.affected_passenger_count,
            reassigned_count=plan.reassigned_count,
            total_delay_minutes=plan.total_delay_minutes,
            capacity_utilization=plan.capacity_utilization,
            execution_time_ms=plan.execution_time_ms,
            optimization_method=plan.optimization_method,
            is_globally_optimal=plan.is_globally_optimal,
            is_feasible=plan.is_feasible,
            validation_errors=plan.validation_errors,
            time_budget_exceeded=plan.time_budget_exceeded,
            data_origin=plan.data_origin,
            version=plan.version + 1,
            created_at=plan.created_at,
            updated_at=request.now,
        )

        audit_id = f"aud-{uuid.uuid4().hex[:12]}"
        audit = AuditRecord(
            audit_id=audit_id,
            action=AuditAction.ALLOCATION_COMMITTED,
            actor_id=request.actor_id,
            actor_role=request.actor_role,
            entity_type="PLAN",
            entity_id=request.plan_id,
            summary=f"Committed chunk {request.chunk_index} ({len(new_booking_ids)} allocations); status={new_status.value}.",
            correlation_id=request.correlation_id,
            idempotency_key=request.chunk_idempotency_key,
            data_origin=request.data_origin,
            details={"chunk_index": request.chunk_index, "committed_booking_ids": new_booking_ids},
            recorded_at=request.now,
        )
        ops: list[dict[str, Any]] = [
            self._idem_put_op(
                request.chunk_idempotency_key,
                request.request_hash,
                200,
                {
                    "committed_booking_ids": new_booking_ids,
                    "committed_allocation_ids": new_alloc_ids,
                    "audit_id": audit_id,
                },
                request.plan_id,
                request.now,
            ),
            {
                "Put": {
                    "TableName": self.table_name,
                    "Item": self._plan_to_item(updated_plan, completed_all),
                    "ConditionExpression": "version = :pv",
                    "ExpressionAttributeValues": {":pv": request.expected_plan_version},
                }
            },
            self._audit_put_op(audit),
            *trip_ops,
            *alloc_booking_ops,
        ]
        try:
            self._transact(ops)
        except Exception as exc:
            if "TransactionCanceled" in type(exc).__name__ or "TransactionCanceled" in str(exc):
                raise VersionConflictError(
                    f"Atomic chunk commit failed on chunk {request.chunk_index} (capacity or version conflict)."
                ) from exc
            raise
        return ChunkCommitResult(
            chunk_index=request.chunk_index,
            replayed=False,
            plan=updated_plan,
            committed_booking_ids=tuple(new_booking_ids),
            committed_allocation_ids=tuple(new_alloc_ids),
            updated_trip_versions=updated_trip_versions,
            audit_id=audit_id,
        )

    def reject_recovery_plan(
        self,
        *,
        plan_id: str,
        actor_id: str,
        reason: str,
        audit: AuditRecord,
        now: datetime,
    ) -> RecoveryPlan:
        plan = self.get_recovery_plan(plan_id)
        if plan is None:
            raise NotFoundError(f"RecoveryPlan '{plan_id}' not found.")
        if plan.status in {RecoveryPlanStatus.COMMITTED, RecoveryPlanStatus.PARTIALLY_COMMITTED}:
            raise InvalidStateTransitionError(f"Cannot reject plan '{plan_id}' in status {plan.status.value}.")
        updated = RecoveryPlan(
            plan_id=plan.plan_id,
            disruption_id=plan.disruption_id,
            proposals=plan.proposals,
            unassigned=plan.unassigned,
            objective_score=plan.objective_score,
            weights=plan.weights,
            trip_versions_snapshot=plan.trip_versions_snapshot,
            status=RecoveryPlanStatus.REJECTED,
            requires_operator_approval=plan.requires_operator_approval,
            approved_by=actor_id,
            committed_allocation_ids=plan.committed_allocation_ids,
            preserved_allocation_ids=plan.preserved_allocation_ids,
            network_snapshot_version=plan.network_snapshot_version,
            affected_passenger_count=plan.affected_passenger_count,
            reassigned_count=plan.reassigned_count,
            total_delay_minutes=plan.total_delay_minutes,
            capacity_utilization=plan.capacity_utilization,
            execution_time_ms=plan.execution_time_ms,
            optimization_method=plan.optimization_method,
            is_globally_optimal=plan.is_globally_optimal,
            is_feasible=plan.is_feasible,
            validation_errors=plan.validation_errors,
            time_budget_exceeded=plan.time_budget_exceeded,
            data_origin=plan.data_origin,
            version=plan.version + 1,
            created_at=plan.created_at,
            updated_at=now,
        )
        self._transact(
            [
                {
                    "Put": {
                        "TableName": self.table_name,
                        "Item": self._plan_to_item(updated, list(self.get_plan_completed_booking_ids(plan_id))),
                        "ConditionExpression": "version = :ev",
                        "ExpressionAttributeValues": {":ev": plan.version},
                    }
                },
                self._audit_put_op(audit),
            ]
        )
        return updated

    # ------------------------------------------------------------------
    # Audit Log (Append-Only)
    # ------------------------------------------------------------------
    def append_audit_record(self, record: AuditRecord) -> None:
        self._table.put_item(
            Item=self._audit_put_op(record)["Put"]["Item"],
            ConditionExpression="attribute_not_exists(PK)",
        )

    def list_audit_records(
        self,
        *,
        date_prefix: str | None = None,
        entity_type: str | None = None,
        entity_id: str | None = None,
        data_origin: DataOrigin | None = None,
        limit: int = 100,
    ) -> list[AuditRecord]:
        if entity_type and entity_id:
            resp = self._table.query(
                IndexName="route-origin-index",
                KeyConditionExpression="GSI2PK = :pk",
                ExpressionAttributeValues={":pk": f"ENTITY#{entity_type}#{entity_id}"},
                ScanIndexForward=False,
                Limit=limit,
            )
            items = resp.get("Items", [])
        elif date_prefix:
            resp = self._table.query(
                KeyConditionExpression="PK = :pk",
                ExpressionAttributeValues={":pk": f"AUDIT#{date_prefix}"},
                ScanIndexForward=False,
                Limit=limit,
            )
            items = resp.get("Items", [])
        else:
            items = sorted(self._query_gsi1("TYPE#AUDIT"), key=lambda x: x["SK"], reverse=True)

        records: list[AuditRecord] = []
        for i in items:
            origin = DataOrigin(i["data_origin"])
            if data_origin and origin != data_origin:
                continue
            records.append(
                AuditRecord(
                    audit_id=i["audit_id"],
                    action=AuditAction(i["action"]),
                    actor_id=i["actor_id"],
                    actor_role=i["actor_role"],
                    entity_type=i["entity_type"],
                    entity_id=i["entity_id"],
                    summary=i["summary"],
                    correlation_id=i["correlation_id"],
                    idempotency_key=i.get("idempotency_key") or None,
                    previous_audit_id=i.get("previous_audit_id") or None,
                    data_origin=origin,
                    details=json.loads(i.get("details_json", "{}")),
                    recorded_at=_parse_dt(i["recorded_at"]),
                )
            )
            if len(records) >= limit:
                break
        return records
