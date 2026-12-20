"""Deterministic synthetic winter transport network and disruption generator.

ALL generated entities are strictly tagged `DataOrigin.SIMULATED`.
Uses an isolated `random.Random(seed)` instance so identical configs always
produce byte-identical networks and disruption scenarios.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from wintermesh.domain.enums import (
    AccessibilityFeature,
    AllocationStatus,
    ConnectivityState,
    DataOrigin,
    DisruptionType,
    PriorityTier,
)
from wintermesh.domain.events import DisruptionEvent
from wintermesh.domain.network import Route, RouteStop, Stop, Trip, TripStop, Vehicle
from wintermesh.domain.passenger import Allocation, PassengerBooking

DEFAULT_BASE_TIME = datetime(2026, 12, 19, 8, 0, tzinfo=timezone.utc)


@dataclass(frozen=True, slots=True)
class SimulationConfig:
    """Configurable parameters for generating a synthetic winter mobility scenario."""

    seed: int = 2026
    num_stops: int = 30
    num_vehicles: int = 50
    num_bookings: int = 1000
    num_routes: int = 8
    trips_per_vehicle: int = 2
    group_ratio: float = 0.12
    wheelchair_ratio: float = 0.08
    heated_cabin_ratio: float = 0.25
    accessible_vehicle_ratio: float = 0.45
    cancellations: int = 6
    delays: int = 8
    capacity_reductions: int = 5
    base_time: datetime = DEFAULT_BASE_TIME
    max_wait_minutes: int = 90


@dataclass(frozen=True, slots=True)
class SimulationScenario:
    """Complete immutable synthetic workload clearly labeled as SIMULATED data."""

    config: SimulationConfig
    data_origin: DataOrigin
    stops: dict[str, Stop]
    routes: dict[str, Route]
    vehicles: dict[str, Vehicle]
    trips: dict[str, Trip]
    bookings: dict[str, PassengerBooking]
    initial_allocations: tuple[Allocation, ...]
    disruptions: tuple[DisruptionEvent, ...]
    now: datetime


def generate_simulation_scenario(config: SimulationConfig | None = None) -> SimulationScenario:
    """Build a reproducible winter transit network, initial bookings, and disruptions."""
    cfg = config or SimulationConfig()
    rng = random.Random(cfg.seed)
    base = cfg.base_time

    # 1. Generate stops (shared central hubs + peripheral winter stops)
    stops: dict[str, Stop] = {}
    stop_ids: list[str] = []
    for i in range(cfg.num_stops):
        sid = f"SIM-STOP-{i:02d}"
        stop_ids.append(sid)
        is_hub = i < min(6, cfg.num_stops)
        stops[sid] = Stop(
            stop_id=sid,
            name=f"{'Hub' if is_hub else 'Station'} {i:02d} (Simulated)",
            lat=45.40 + rng.uniform(-0.12, 0.12),
            lon=-73.60 + rng.uniform(-0.15, 0.15),
            is_heated_shelter=is_hub or (rng.random() < 0.4),
            is_wheelchair_accessible=True,
            data_origin=DataOrigin.SIMULATED,
        )

    # 2. Generate overlapping routes sharing central hubs for realistic direct alternatives
    hub_ids = stop_ids[: min(6, len(stop_ids))]
    spoke_ids = stop_ids[min(6, len(stop_ids)) :] or stop_ids
    routes: dict[str, Route] = {}
    route_ids: list[str] = []

    for r in range(cfg.num_routes):
        rid = f"SIM-ROUTE-{r:02d}"
        route_ids.append(rid)
        # Every route traverses 3-4 shared hubs plus 4-6 corridor stops
        chosen_hubs = list(hub_ids[: min(3, len(hub_ids))])
        if r % 2 == 1:
            chosen_hubs.reverse()
        extra_count = min(max(2, cfg.num_stops // max(1, cfg.num_routes) + 2), len(spoke_ids))
        offset_start = (r * 3) % len(spoke_ids)
        chosen_spokes = [spoke_ids[(offset_start + j) % len(spoke_ids)] for j in range(extra_count)]

        ordered_unique: list[str] = []
        for s in chosen_hubs + chosen_spokes:
            if s not in ordered_unique:
                ordered_unique.append(s)
        if len(ordered_unique) < 2:
            ordered_unique = stop_ids[:2]

        cum_sec = 0
        route_stops: list[RouteStop] = []
        for seq, sid in enumerate(ordered_unique):
            if seq > 0:
                cum_sec += rng.randint(300, 600)
            route_stops.append(RouteStop(stop_id=sid, sequence=seq, offset_seconds=cum_sec))

        routes[rid] = Route(
            route_id=rid,
            code=f"W{r + 1}",
            name=f"Winter Corridor {r + 1} (Simulated)",
            stops=tuple(route_stops),
            data_origin=DataOrigin.SIMULATED,
        )

    # 3. Generate vehicles with mixed accessibility and winter features
    vehicles: dict[str, Vehicle] = {}
    vehicle_ids: list[str] = []
    for v in range(cfg.num_vehicles):
        vid = f"SIM-VEH-{v:03d}"
        vehicle_ids.append(vid)
        is_wc = rng.random() < cfg.accessible_vehicle_ratio
        seat_cap = rng.choice([20, 24, 30, 36])
        wc_cap = rng.choice([2, 3, 4]) if is_wc else 0
        features: set[AccessibilityFeature] = set()
        if is_wc:
            features.add(AccessibilityFeature.WHEELCHAIR)
            features.add(AccessibilityFeature.PRIORITY_BOARDING)
        if rng.random() < 0.75:
            features.add(AccessibilityFeature.HEATED_CABIN)
        if is_wc and rng.random() < 0.35:
            features.add(AccessibilityFeature.MEDICAL_SUPPORT)

        vehicles[vid] = Vehicle(
            vehicle_id=vid,
            label=f"Shuttle-{v:03d}",
            seat_capacity=seat_cap,
            wheelchair_capacity=wc_cap,
            features=frozenset(features),
            connectivity_state=ConnectivityState.ONLINE
            if rng.random() < 0.85
            else ConnectivityState.DEGRADED,
            last_seen_at=base,
            data_origin=DataOrigin.SIMULATED,
        )

    # 4. Schedule overlapping trips across routes and departure waves
    trips: dict[str, Trip] = {}
    trip_ids: list[str] = []
    trip_idx = 0
    for v_idx, vid in enumerate(vehicle_ids):
        veh = vehicles[vid]
        rid = route_ids[v_idx % len(route_ids)]
        route = routes[rid]
        for wave in range(cfg.trips_per_vehicle):
            tid = f"SIM-TRIP-{trip_idx:03d}"
            trip_idx += 1
            trip_ids.append(tid)
            dep_offset_min = 5 + (v_idx % 6) * 8 + wave * 35
            t0 = base + timedelta(minutes=dep_offset_min)
            trip_stops = tuple(
                TripStop(
                    stop_id=rs.stop_id,
                    sequence=rs.sequence,
                    scheduled_arrival=t0 + timedelta(seconds=rs.offset_seconds),
                    scheduled_departure=t0 + timedelta(seconds=rs.offset_seconds + 60),
                    delay_seconds=0,
                )
                for rs in route.stops
            )
            trips[tid] = Trip(
                trip_id=tid,
                route_id=rid,
                vehicle_id=vid,
                stop_times=trip_stops,
                max_seat_capacity=veh.seat_capacity,
                effective_seat_capacity=veh.seat_capacity,
                reserved_seats=0,
                max_wheelchair_capacity=veh.wheelchair_capacity,
                effective_wheelchair_capacity=veh.wheelchair_capacity,
                reserved_wheelchair=0,
                vehicle_features=veh.features,
                weather_risk=round(rng.uniform(0.05, 0.55), 2),
                connectivity_state=veh.connectivity_state,
                data_origin=DataOrigin.SIMULATED,
                updated_at=base,
            )

    # 5. Generate bookings and assign feasible initial allocations to build baseline state
    bookings: dict[str, PassengerBooking] = {}
    allocations: list[Allocation] = []
    trip_load_seats: dict[str, int] = {tid: 0 for tid in trip_ids}
    trip_load_wc: dict[str, int] = {tid: 0 for tid in trip_ids}

    for b_idx in range(cfg.num_bookings):
        bid = f"SIM-BK-{b_idx:04d}"
        # Pick an initial trip that still has space so realistic active reservations exist
        chosen_tid = trip_ids[rng.randrange(len(trip_ids))]
        trip = trips[chosen_tid]
        n_stops = len(trip.stop_times)
        o_seq = rng.randrange(0, n_stops - 1)
        d_seq = rng.randrange(o_seq + 1, n_stops)
        origin_st = trip.stop_times[o_seq]
        dest_st = trip.stop_times[d_seq]

        is_group = rng.random() < cfg.group_ratio
        party_size = rng.choice([2, 3]) if is_group else 1
        wants_wc = (
            rng.random() < cfg.wheelchair_ratio
            and AccessibilityFeature.WHEELCHAIR in trip.vehicle_features
            and trip_load_wc[chosen_tid] < trip.effective_wheelchair_capacity
        )
        wc_count = 1 if wants_wc else 0
        req_features: set[AccessibilityFeature] = set()
        if wc_count > 0:
            req_features.add(AccessibilityFeature.WHEELCHAIR)
        if rng.random() < cfg.heated_cabin_ratio and AccessibilityFeature.HEATED_CABIN in trip.vehicle_features:
            req_features.add(AccessibilityFeature.HEATED_CABIN)

        if wc_count > 0:
            prio = rng.choice([PriorityTier.MEDICAL, PriorityTier.ACCESSIBLE])
        elif rng.random() < 0.12:
            prio = PriorityTier.SENIOR_OR_YOUTH
        else:
            prio = PriorityTier.STANDARD

        # Earliest departure slightly before the initially booked trip so alternatives exist
        slack_min = rng.randint(0, 10)
        earliest_dep = max(base, origin_st.scheduled_departure - timedelta(minutes=slack_min))
        max_wait = cfg.max_wait_minutes

        can_seat = (
            trip_load_seats[chosen_tid] + party_size <= trip.effective_seat_capacity
            and trip_load_wc[chosen_tid] + wc_count <= trip.effective_wheelchair_capacity
        )

        if can_seat:
            alloc_id = f"SIM-AL-{b_idx:04d}"
            trip_load_seats[chosen_tid] += party_size
            trip_load_wc[chosen_tid] += wc_count
            alloc_status = AllocationStatus.CONFIRMED
            allocations.append(
                Allocation(
                    allocation_id=alloc_id,
                    booking_id=bid,
                    trip_id=chosen_tid,
                    origin_stop_id=origin_st.stop_id,
                    destination_stop_id=dest_st.stop_id,
                    origin_seq=o_seq,
                    dest_seq=d_seq,
                    party_size=party_size,
                    wheelchair_count=wc_count,
                    status=AllocationStatus.CONFIRMED,
                    data_origin=DataOrigin.SIMULATED,
                    created_at=base,
                )
            )
            cur_tid: str | None = chosen_tid
            cur_aid: str | None = alloc_id
        else:
            alloc_status = AllocationStatus.UNASSIGNED
            cur_tid = None
            cur_aid = None

        bookings[bid] = PassengerBooking(
            booking_id=bid,
            passenger_ref=f"SIM-PAX-{b_idx:04d}",
            origin_stop_id=origin_st.stop_id,
            destination_stop_id=dest_st.stop_id,
            earliest_departure=earliest_dep,
            max_wait_minutes=max_wait,
            party_size=party_size,
            wheelchair_count=wc_count,
            required_features=frozenset(req_features),
            priority_tier=prio,
            preferred_route_id=trip.route_id,
            allocation_status=alloc_status,
            current_trip_id=cur_tid,
            current_allocation_id=cur_aid,
            data_origin=DataOrigin.SIMULATED,
            updated_at=base,
        )

    # Update trip reserved counts to match initial confirmed allocations exactly (INV-09)
    trips = {
        tid: replace(
            t,
            reserved_seats=trip_load_seats[tid],
            reserved_wheelchair=trip_load_wc[tid],
        )
        for tid, t in trips.items()
    }

    # 6. Inject controlled disruption events onto populated trips
    populated = sorted(
        (tid for tid in trip_ids if trip_load_seats[tid] > 0),
        key=lambda tid: (-trip_load_seats[tid], tid),
    )
    rng.shuffle(populated)
    total_events_wanted = cfg.cancellations + cfg.delays + cfg.capacity_reductions
    selected = populated[: min(total_events_wanted, len(populated))]

    disruptions: list[DisruptionEvent] = []
    seq = 1
    for i, tid in enumerate(selected):
        t = trips[tid]
        if i < cfg.cancellations:
            disruptions.append(
                DisruptionEvent(
                    disruption_id=f"SIM-DIS-{seq:03d}",
                    event_type=DisruptionType.VEHICLE_CANCELLED,
                    trip_id=tid,
                    vehicle_id=t.vehicle_id,
                    producer_id="sim-injector",
                    idempotency_key=f"sim-injector:{seq}",
                    source_sequence=seq,
                    occurred_at=base + timedelta(minutes=1),
                    reason="Simulated winter mechanical freeze",
                    data_origin=DataOrigin.SIMULATED,
                )
            )
        elif i < cfg.cancellations + cfg.delays:
            delay_min = rng.choice([25, 45, 70, 95])
            disruptions.append(
                DisruptionEvent(
                    disruption_id=f"SIM-DIS-{seq:03d}",
                    event_type=DisruptionType.VEHICLE_DELAYED,
                    trip_id=tid,
                    vehicle_id=t.vehicle_id,
                    producer_id="sim-injector",
                    idempotency_key=f"sim-injector:{seq}",
                    source_sequence=seq,
                    occurred_at=base + timedelta(minutes=1),
                    delay_seconds=delay_min * 60,
                    reason=f"Simulated black-ice delay ({delay_min} min)",
                    data_origin=DataOrigin.SIMULATED,
                )
            )
        else:
            reduced_seats = max(2, trip_load_seats[tid] // 2)
            reduced_wc = max(0, trip_load_wc[tid] - 1) if trip_load_wc[tid] > 0 else 0
            disruptions.append(
                DisruptionEvent(
                    disruption_id=f"SIM-DIS-{seq:03d}",
                    event_type=DisruptionType.CAPACITY_REDUCED,
                    trip_id=tid,
                    vehicle_id=t.vehicle_id,
                    producer_id="sim-injector",
                    idempotency_key=f"sim-injector:{seq}",
                    source_sequence=seq,
                    occurred_at=base + timedelta(minutes=1),
                    new_seat_capacity=reduced_seats,
                    new_wheelchair_capacity=reduced_wc,
                    reason="Simulated partial cabin heating failure",
                    data_origin=DataOrigin.SIMULATED,
                )
            )
        seq += 1

    return SimulationScenario(
        config=cfg,
        data_origin=DataOrigin.SIMULATED,
        stops=stops,
        routes=routes,
        vehicles=vehicles,
        trips=trips,
        bookings=bookings,
        initial_allocations=tuple(allocations),
        disruptions=tuple(disruptions),
        now=base,
    )
