"""Tests for Feasibility Engine, exact integer-cost MCMF, brute-force optimality, and greedy counterexample."""

from __future__ import annotations

import itertools
import random
from datetime import datetime, timedelta, timezone

import pytest

from wintermesh.domain import (
    AccessibilityFeature,
    OptimizationMethod,
    PassengerBooking,
    PriorityTier,
    ReasonCode,
    Trip,
    TripStatus,
    TripStop,
)
from wintermesh.optimizer import (
    MinCostMaxFlow,
    allocate_fcfs_greedy,
    check_trip_feasibility,
    optimize_assignments,
)

pytestmark = pytest.mark.unit

BASE = datetime(2026, 12, 19, 8, 0, tzinfo=timezone.utc)


def _trip(
    tid: str,
    dep_min: int,
    *,
    seats: int = 2,
    wc: int = 0,
    status: TripStatus = TripStatus.SCHEDULED,
    delay_sec: int = 0,
    route_id: str = "R1",
    features: frozenset[AccessibilityFeature] | None = None,
    stops: tuple[str, ...] = ("A", "B", "C"),
) -> Trip:
    t0 = BASE + timedelta(minutes=dep_min)
    feats = features if features is not None else (
        frozenset({AccessibilityFeature.WHEELCHAIR}) if wc > 0 else frozenset()
    )
    return Trip(
        trip_id=tid,
        route_id=route_id,
        vehicle_id=f"V-{tid}",
        stop_times=tuple(
            TripStop(
                sid,
                idx,
                t0 + timedelta(minutes=idx * 10),
                t0 + timedelta(minutes=idx * 10 + 1),
                delay_seconds=delay_sec,
            )
            for idx, sid in enumerate(stops)
        ),
        max_seat_capacity=seats,
        effective_seat_capacity=seats,
        max_wheelchair_capacity=wc,
        effective_wheelchair_capacity=wc,
        vehicle_features=feats,
        status=status,
        delay_seconds=delay_sec,
        updated_at=BASE,
    )


def _pax(
    bid: str,
    earliest_min: int = 0,
    *,
    max_wait: int = 60,
    origin: str = "A",
    dest: str = "C",
    party_size: int = 1,
    wc_count: int = 0,
    features: frozenset[AccessibilityFeature] | None = None,
    priority: PriorityTier = PriorityTier.STANDARD,
    current_trip_id: str | None = None,
) -> PassengerBooking:
    feats = features if features is not None else (
        frozenset({AccessibilityFeature.WHEELCHAIR}) if wc_count > 0 else frozenset()
    )
    return PassengerBooking(
        booking_id=bid,
        passenger_ref=f"P-{bid}",
        origin_stop_id=origin,
        destination_stop_id=dest,
        earliest_departure=BASE + timedelta(minutes=earliest_min),
        max_wait_minutes=max_wait,
        party_size=party_size,
        wheelchair_count=wc_count,
        required_features=feats,
        priority_tier=priority,
        current_trip_id=current_trip_id,
        updated_at=BASE,
    )


def test_feasibility_reports_exact_rejection_reasons() -> None:
    b_std = _pax("B1", earliest_min=10, max_wait=20)
    assert check_trip_feasibility(b_std, _trip("T1", 10, status=TripStatus.CANCELLED), now=BASE).reason_code == ReasonCode.TRIP_UNAVAILABLE
    assert check_trip_feasibility(b_std, _trip("T2", 10, stops=("C", "B", "A")), now=BASE).reason_code == ReasonCode.NO_FEASIBLE_DIRECT_TRIP
    assert check_trip_feasibility(b_std, _trip("T3", 2, stops=("A", "B", "C")), now=BASE).reason_code == ReasonCode.EXPIRED_DEPARTURE_WINDOW
    assert check_trip_feasibility(b_std, _trip("T4", 45), now=BASE).reason_code == ReasonCode.WAIT_WINDOW_EXCEEDED
    assert check_trip_feasibility(b_std, _trip("T5", 15, seats=0), now=BASE).reason_code == ReasonCode.CAPACITY_EXHAUSTED

    b_grp = _pax("BG", earliest_min=10, party_size=3)
    assert check_trip_feasibility(b_grp, _trip("T6", 15, seats=2), now=BASE).reason_code == ReasonCode.GROUP_CAPACITY_INSUFFICIENT

    b_wc = _pax("BW", earliest_min=10, wc_count=1)
    assert check_trip_feasibility(b_wc, _trip("T7", 15, seats=5, wc=0), now=BASE).reason_code == ReasonCode.FEATURE_MISMATCH
    assert (
        check_trip_feasibility(
            b_wc,
            _trip("T8", 15, seats=5, wc=1),
            now=BASE,
            available_wheelchair=0,
        ).reason_code
        == ReasonCode.WHEELCHAIR_CAPACITY_EXHAUSTED
    )


def test_mcmf_reverse_residual_edges_and_negative_costs() -> None:
    # Classic residual-edge test where greedy first path (0->1->2->3, cost 1) blocks
    # cheaper 2-unit augmenting flow unless reverse edge (2->1, cost -1) is traversed.
    g = MinCostMaxFlow(4)
    g.add_edge(0, 1, 1, 1)
    g.add_edge(0, 2, 1, 5)
    g.add_edge(1, 2, 1, 1)
    g.add_edge(1, 3, 1, 5)
    g.add_edge(2, 3, 1, 1)
    res = g.solve(0, 3)
    assert res.max_flow == 2
    assert res.min_cost == 12  # (0->1->3: 6) + (0->2->3: 6) == 12, NOT 1+1+1+?

    # Bellman-Ford potential init for negative cost edge
    g2 = MinCostMaxFlow(3)
    g2.add_edge(0, 1, 1, -3)
    g2.add_edge(1, 2, 1, 2)
    res2 = g2.solve(0, 2)
    assert res2.max_flow == 1
    assert res2.min_cost == -1


def test_exact_unit_seat_optimizer_matches_brute_force() -> None:
    """Compare exact MCMF unit-seat optimizer against exhaustive brute-force enumeration."""
    rng = random.Random(42)
    for trial in range(15):
        n_pax = rng.randint(3, 5)
        n_trips = rng.randint(2, 4)
        trips = [
            _trip(f"T{j}", dep_min=rng.randint(5, 40), seats=rng.randint(1, 2), wc=0)
            for j in range(n_trips)
        ]
        bookings = [
            _pax(
                f"B{i}",
                earliest_min=rng.randint(0, 15),
                max_wait=rng.randint(15, 45),
                current_trip_id=trips[rng.randrange(n_trips)].trip_id if rng.random() < 0.5 else None,
            )
            for i in range(n_pax)
        ]

        out = optimize_assignments(bookings, trips, now=BASE)
        assert out.optimization_method == OptimizationMethod.EXACT_MCMF_UNIT_SEAT
        assert out.is_globally_optimal is True

        # Brute-force optimal lexicographic tuple: (-fulfilled, total_delay_sec, reassignments)
        options_per_b: list[list[tuple[int, int, int, int]]] = []  # (trip_idx|-1, delay_sec, reassign, 0)
        for b in bookings:
            opts = [(-1, 0, 0, 0)]
            for j, t in enumerate(trips):
                res = check_trip_feasibility(b, t, now=BASE, current_trip_id=b.current_trip_id)
                if res.is_feasible:
                    opts.append((j, res.delay_seconds, 1 if res.is_reassignment else 0, 0))
            options_per_b.append(opts)

        best_key: tuple[int, int, int] | None = None
        for combo in itertools.product(*options_per_b):
            loads = [0] * n_trips
            valid = True
            fulfilled = 0
            delay_sec = 0
            reassigns = 0
            for j, d, r, _ in combo:
                if j >= 0:
                    loads[j] += 1
                    if loads[j] > trips[j].effective_seat_capacity:
                        valid = False
                        break
                    fulfilled += 1
                    delay_sec += d
                    reassigns += r
            if not valid:
                continue
            key = (-fulfilled, delay_sec, reassigns)
            if best_key is None or key < best_key:
                best_key = key

        opt_delay_sec = round(sum(p.wait_minutes * 60.0 for p in out.proposals))
        opt_key = (-len(out.proposals), opt_delay_sec, out.reassigned_count)
        assert opt_key == best_key, f"Trial {trial}: opt={opt_key} != brute={best_key}"


def test_greedy_counterexample_optimizer_strictly_better() -> None:
    """Counterexample where FCFS greedy fulfills only 1 passenger while MCMF fulfills both.

    - B1 arrives first (t=0, max_wait=30): feasible on T1 (t=10) and T2 (t=25).
    - B2 arrives second (t=5, max_wait=10): feasible ONLY on T1 (t=10).
    - Both T1 and T2 have capacity 1.
    FCFS greedy gives T1 to B1 -> B2 is stranded (fulfilled = 1).
    Exact MCMF gives T1 to B2 and T2 to B1 -> fulfilled = 2!
    """
    t1 = _trip("T1", dep_min=10, seats=1)
    t2 = _trip("T2", dep_min=25, seats=1)
    b1 = _pax("B1", earliest_min=0, max_wait=30)
    b2 = _pax("B2", earliest_min=5, max_wait=10)

    greedy = allocate_fcfs_greedy([b1, b2], [t1, t2], now=BASE)
    exact = optimize_assignments([b1, b2], [t1, t2], now=BASE)

    assert len(greedy.proposals) == 1
    assert len(greedy.unassigned) == 1
    assert len(exact.proposals) == 2
    assert len(exact.unassigned) == 0
    assert exact.is_globally_optimal is True


def test_accessible_capacity_protected_from_unrestricted_passengers() -> None:
    """Unrestricted passenger must NOT consume the only wheelchair-accessible seat."""
    t_acc = _trip("T-ACC", dep_min=10, seats=1, wc=1)  # faster, ONLY accessible trip
    t_std = _trip("T-STD", dep_min=15, seats=1, wc=0)  # non-accessible trip
    b_unrestricted = _pax("B-STD", earliest_min=0, max_wait=30)
    b_wheelchair = _pax("B-WC", earliest_min=5, max_wait=30, wc_count=1, priority=PriorityTier.ACCESSIBLE)

    # FCFS gives T-ACC to B-STD (arrived earlier) -> wheelchair user stranded!
    greedy = allocate_fcfs_greedy([b_unrestricted, b_wheelchair], [t_acc, t_std], now=BASE)
    assert len(greedy.proposals) == 1
    assert greedy.proposals[0].booking_id == "B-STD"

    # WinterMesh optimizer protects accessible capacity -> BOTH fulfilled!
    opt = optimize_assignments([b_unrestricted, b_wheelchair], [t_acc, t_std], now=BASE)
    assert len(opt.proposals) == 2
    assigned = {p.booking_id: p.to_trip_id for p in opt.proposals}
    assert assigned["B-WC"] == "T-ACC"
    assert assigned["B-STD"] == "T-STD"
    assert opt.optimization_method == OptimizationMethod.EXACT_MCMF_LEXICOGRAPHIC_TIERS
    assert opt.is_globally_optimal is False
