"""First-Come-First-Served (FCFS) greedy baseline algorithm.

Used exclusively for fair apples-to-apples benchmarking against the WinterMesh X
lexicographic optimizer on identical workloads and constraints.
"""

from __future__ import annotations

import time
from datetime import datetime

from wintermesh.domain.enums import OptimizationMethod, ReasonCode
from wintermesh.domain.network import Trip
from wintermesh.domain.passenger import PassengerBooking
from wintermesh.domain.recovery import (
    OptimizerWeights,
    UnassignedPassenger,
)
from wintermesh.optimizer.engine import (
    OptimizationOutput,
    _make_proposal,
)
from wintermesh.optimizer.feasibility import (
    check_trip_feasibility,
    summarize_unassigned_reason,
)


def allocate_fcfs_greedy(
    bookings: list[PassengerBooking],
    trips: list[Trip],
    *,
    now: datetime,
    current_trip_map: dict[str, str | None] | None = None,
    weights: OptimizerWeights | None = None,
    exclude_trip_ids: set[str] | None = None,
) -> OptimizationOutput:
    """Assign passengers one-by-one in deterministic arrival order to the earliest feasible trip.

    Does NOT protect accessible capacity for later wheelchair users and does NOT
    augment flow globally (intentional naive baseline for benchmarking).
    """
    t_start = time.monotonic()
    active_weights = weights or OptimizerWeights()
    excluded = set(exclude_trip_ids or ())
    cur_map = current_trip_map or {b.booking_id: b.current_trip_id for b in bookings}

    if not bookings:
        return OptimizationOutput(
            proposals=(),
            unassigned=(),
            optimization_method=OptimizationMethod.NO_OP_NO_AFFECTED,
            is_globally_optimal=True,
            time_budget_exceeded=False,
            execution_time_ms=round((time.monotonic() - t_start) * 1000.0, 3),
            total_delay_minutes=0.0,
            reassigned_count=0,
            objective_score=0.0,
        )

    ordered_bookings = sorted(
        bookings, key=lambda b: (b.earliest_departure, b.booking_id)
    )
    sorted_trips = sorted(trips, key=lambda t: t.trip_id)
    rem_seats = {t.trip_id: t.available_seats for t in sorted_trips if t.status.is_bookable and t.trip_id not in excluded}
    rem_wc = {t.trip_id: t.available_wheelchair for t in sorted_trips if t.status.is_bookable and t.trip_id not in excluded}

    proposals = []
    unassigned = []

    for b in ordered_bookings:
        cur_trip = cur_map.get(b.booking_id)
        feasible_opts = []
        rejected = []

        for t in sorted_trips:
            if t.trip_id not in rem_seats:
                rejected.append(
                    check_trip_feasibility(
                        b, t, now=now, available_seats=0, available_wheelchair=0, exclude_trip_ids=excluded
                    )
                )
                continue
            res = check_trip_feasibility(
                b,
                t,
                now=now,
                available_seats=rem_seats[t.trip_id],
                available_wheelchair=rem_wc[t.trip_id],
                current_trip_id=cur_trip,
                exclude_trip_ids=excluded,
            )
            if res.is_feasible:
                feasible_opts.append((res.delay_seconds, t.trip_id, t, res))
            else:
                rejected.append(res)

        if not feasible_opts:
            code, detail = summarize_unassigned_reason(rejected)
            unassigned.append(UnassignedPassenger(booking_id=b.booking_id, reason_code=code, detail=detail))
            continue

        # Naive FCFS picks earliest feasible departure (breaking ties by trip_id)
        feasible_opts.sort(key=lambda x: (x[0], x[1]))
        _, _, chosen_t, chosen_res = feasible_opts[0]
        rem_before = rem_seats[chosen_t.trip_id]
        rem_seats[chosen_t.trip_id] -= b.party_size
        rem_wc[chosen_t.trip_id] -= b.wheelchair_count
        proposals.append(
            _make_proposal(b, chosen_t, chosen_res, cur_trip, active_weights, rem_before)
        )

    proposals.sort(key=lambda p: p.booking_id)
    unassigned.sort(key=lambda u: u.booking_id)
    total_delay_minutes = round(sum(p.wait_minutes for p in proposals), 4)
    reassigned_count = sum(
        1 for p in proposals if p.from_trip_id is not None and p.to_trip_id != p.from_trip_id
    )
    objective_score = round(sum(p.cost_breakdown.total_cost for p in proposals), 4)

    return OptimizationOutput(
        proposals=tuple(proposals),
        unassigned=tuple(unassigned),
        optimization_method=OptimizationMethod.BASELINE_FCFS_GREEDY,
        is_globally_optimal=False,
        time_budget_exceeded=False,
        execution_time_ms=round((time.monotonic() - t_start) * 1000.0, 3),
        total_delay_minutes=total_delay_minutes,
        reassigned_count=reassigned_count,
        objective_score=objective_score,
    )
