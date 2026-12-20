"""Tests for deterministic synthetic simulation generator and benchmark runner."""

from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from wintermesh.domain import DataOrigin, check_all_invariants
from wintermesh.simulation import (
    SimulationConfig,
    export_benchmark_results,
    generate_simulation_scenario,
    run_benchmark,
)

pytestmark = pytest.mark.unit


def test_simulation_generator_is_deterministic_and_labeled_simulated() -> None:
    cfg = SimulationConfig(seed=123, num_stops=15, num_vehicles=20, num_bookings=200)
    s1 = generate_simulation_scenario(cfg)
    s2 = generate_simulation_scenario(cfg)

    assert s1.data_origin == DataOrigin.SIMULATED
    assert list(s1.trips.keys()) == list(s2.trips.keys())
    assert list(s1.bookings.keys()) == list(s2.bookings.keys())
    assert [d.disruption_id for d in s1.disruptions] == [d.disruption_id for d in s2.disruptions]
    assert all(t.data_origin == DataOrigin.SIMULATED for t in s1.trips.values())
    assert all(b.data_origin == DataOrigin.SIMULATED for b in s1.bookings.values())

    # Initial generated state must pass every core invariant
    violations = check_all_invariants(
        trips=s1.trips,
        bookings=s1.bookings,
        allocations=s1.initial_allocations,
        vehicles=s1.vehicles,
    )
    assert violations == []


def test_default_benchmark_30_stops_50_vehicles_1000_bookings_and_exports(tmp_path: Path) -> None:
    report = run_benchmark(SimulationConfig())
    results = report["results"]
    assert isinstance(results, list) and len(results) == 2

    opt, base = results[0], results[1]
    assert opt["num_stops"] == 30
    assert opt["num_vehicles"] == 50
    assert opt["num_bookings"] == 1000
    assert opt["overbooking_violations"] == 0
    assert opt["accessibility_violations"] == 0
    assert base["overbooking_violations"] == 0
    assert base["accessibility_violations"] == 0
    assert opt["data_origin"] == "SIMULATED"
    assert opt["fulfilled_passengers"] >= base["fulfilled_passengers"]
    assert opt["wheelchair_fulfilled"] >= base["wheelchair_fulfilled"]
    assert opt["is_globally_optimal"] is False  # Hybrid exact unit + heuristic group/tier workload
    assert opt["optimality_scope"] == "UNIT_SUBPROBLEMS_EXACT_GROUPS_HEURISTIC_NOT_GLOBAL"
    assert "booking_weighted_avg_wait_minutes" in opt
    assert "passenger_weighted_avg_wait_minutes" in opt
    assert "total_passenger_minutes_lost" in opt
    assert "accessible_capacity_remaining" in opt
    assert "MEDICAL" in opt["fulfillment_by_priority_tier"]

    json_path, csv_path = export_benchmark_results(report, tmp_path)
    assert json_path.exists()
    assert csv_path.exists()
    loaded = json.loads(json_path.read_text(encoding="utf-8"))
    assert len(loaded["results"]) == 2
    with csv_path.open("r", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 2
    assert "total_passenger_minutes_lost" in rows[0]
