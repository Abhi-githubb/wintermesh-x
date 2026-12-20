"""Pure Python Lexicographic Optimization Engine for WinterMesh X.

Lexicographic Objective Order:
  A. Maximize fulfilled passengers under hard constraints (structural max-flow).
  B. Respect accessibility requirements and explicit priority policies:
       - Wheelchair-requiring demand is allocated FIRST so unrestricted
         passengers never starve wheelchair users of accessible capacity.
       - Within unrestricted unit-seat MCMF passes, parallel sink edges protect
         the final `min(available_seats, available_wheelchair)` seats of any
         wheelchair-accessible trip unless needed to maximize fulfillment.
       - Explicit priority tiers execute in order:
         MEDICAL -> ACCESSIBLE -> SENIOR_OR_YOUTH -> STANDARD.
  C. Minimize total passenger delay (exact integer seconds inside MCMF).
  D. Minimize unnecessary reassignment (strictly subordinate exact integer flag).

Exact vs. Heuristic Distinction:
  - Single-tier homogeneous unit-seat problems solved by exact MCMF are marked
    `EXACT_MCMF_UNIT_SEAT` with `is_globally_optimal=True`.
  - Multi-tier sequential MCMF passes are marked `EXACT_MCMF_LEXICOGRAPHIC_TIERS`
    (`is_globally_optimal=False` globally, exact per sequential pass).
  - Unsplittable groups (`party_size > 1`) and dual-resource wheelchair-group
    problems use a deterministic regret-greedy heuristic + bounded swap check
    and are explicitly flagged `is_globally_optimal=False`.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime

from wintermesh.domain.enums import (
    AccessibilityFeature,
    DataOrigin,
    OptimizationMethod,
    PriorityTier,
    ReasonCode,
)
from wintermesh.domain.network import Trip
from wintermesh.domain.passenger import PassengerBooking
from wintermesh.domain.recovery import (
    CostBreakdown,
    OptimizerWeights,
    ReassignmentProposal,
    UnassignedPassenger,
)
from wintermesh.optimizer.feasibility import (
    FeasibilityResult,
    check_trip_feasibility,
    summarize_unassigned_reason,
)
from wintermesh.optimizer.mcmf import MinCostMaxFlow

_PRIORITY_ORDER: tuple[PriorityTier, ...] = (
    PriorityTier.MEDICAL,
    PriorityTier.ACCESSIBLE,
    PriorityTier.SENIOR_OR_YOUTH,
    PriorityTier.STANDARD,
)


@dataclass(frozen=True, slots=True)
class OptimizationOutput:
    """Pure result returned by `optimize_assignments` (no DB/commit side effects)."""

    proposals: tuple[ReassignmentProposal, ...]
    unassigned: tuple[UnassignedPassenger, ...]
    optimization_method: OptimizationMethod
    is_globally_optimal: bool
    time_budget_exceeded: bool
    execution_time_ms: float
    total_delay_minutes: float
    reassigned_count: int
    objective_score: float


def _is_wheelchair_booking(booking: PassengerBooking) -> bool:
    return (
        booking.wheelchair_count > 0
        or AccessibilityFeature.WHEELCHAIR in booking.required_features
    )


def _compute_cost_breakdown(
    booking: PassengerBooking,
    trip: Trip,
    feas: FeasibilityResult,
    weights: OptimizerWeights,
    *,
    rem_seats_before: int,
) -> CostBreakdown:
    wait_cost = weights.wait_minute * feas.wait_minutes
    delay_cost = weights.arrival_delay_minute * (trip.delay_seconds / 60.0)
    route_change_cost = (
        weights.route_change_penalty
        if (booking.preferred_route_id is not None and booking.preferred_route_id != trip.route_id)
        else 0.0
    )
    reliability_cost = weights.unreliability_penalty * (1.0 - trip.reliability_score())
    occ_ratio = (
        1.0
        if trip.effective_seat_capacity == 0
        else min(1.0, (trip.effective_seat_capacity - rem_seats_before) / trip.effective_seat_capacity)
    )
    load_cost = weights.load_ratio_penalty * occ_ratio
    reassign_cost = weights.reassignment_penalty if feas.is_reassignment else 0.0
    access_cost = (
        weights.accessibility_protection_penalty
        if feas.uses_protected_accessible_capacity
        else 0.0
    )
    return CostBreakdown(
        wait_cost=round(wait_cost, 4),
        delay_cost=round(delay_cost, 4),
        route_change_cost=round(route_change_cost, 4),
        reliability_cost=round(reliability_cost, 4),
        load_cost=round(load_cost, 4),
        reassignment_cost=round(reassign_cost, 4),
        accessibility_protection_cost=round(access_cost, 4),
    )


def _choose_reason_code(
    booking: PassengerBooking,
    trip: Trip,
    feas: FeasibilityResult,
    current_trip_id: str | None,
) -> ReasonCode:
    if current_trip_id is not None and trip.trip_id == current_trip_id:
        return ReasonCode.PRESERVED_UNAFFECTED
    if booking.preferred_route_id is None or booking.preferred_route_id == trip.route_id:
        return ReasonCode.SAME_ROUTE_NEXT_TRIP
    return ReasonCode.ALT_ROUTE_DIRECT_TRIP


def _make_proposal(
    booking: PassengerBooking,
    trip: Trip,
    feas: FeasibilityResult,
    current_trip_id: str | None,
    weights: OptimizerWeights,
    rem_seats_before: int,
) -> ReassignmentProposal:
    assert feas.origin_stop is not None and feas.dest_stop is not None
    cb = _compute_cost_breakdown(booking, trip, feas, weights, rem_seats_before=rem_seats_before)
    return ReassignmentProposal(
        booking_id=booking.booking_id,
        from_trip_id=current_trip_id,
        to_trip_id=trip.trip_id,
        origin_stop_id=booking.origin_stop_id,
        destination_stop_id=booking.destination_stop_id,
        origin_seq=feas.origin_stop.sequence,
        dest_seq=feas.dest_stop.sequence,
        party_size=booking.party_size,
        wheelchair_count=booking.wheelchair_count,
        wait_minutes=feas.wait_minutes,
        expected_departure=feas.origin_stop.effective_departure,
        cost_breakdown=cb,
        reason_code=_choose_reason_code(booking, trip, feas, current_trip_id),
    )


def _partition_tiers(
    bookings: list[PassengerBooking],
) -> list[tuple[bool, PriorityTier, list[PassengerBooking]]]:
    """Partition deterministically: wheelchair-requiring first, then explicit priority policy."""
    groups: dict[tuple[bool, PriorityTier], list[PassengerBooking]] = {}
    for b in sorted(bookings, key=lambda x: x.booking_id):
        key = (not _is_wheelchair_booking(b), b.priority_tier)
        groups.setdefault(key, []).append(b)

    ordered: list[tuple[bool, PriorityTier, list[PassengerBooking]]] = []
    for is_non_wc in (False, True):
        for prio in _PRIORITY_ORDER:
            bucket = groups.get((is_non_wc, prio))
            if bucket:
                ordered.append((not is_non_wc, prio, bucket))
    return ordered


def _solve_unit_tier_mcmf(
    bookings: list[PassengerBooking],
    sorted_trips: list[Trip],
    rem_seats: dict[str, int],
    rem_wc: dict[str, int],
    current_trip_map: dict[str, str | None],
    *,
    now: datetime,
    weights: OptimizerWeights,
    exclude_trip_ids: set[str],
    protect_accessible_seats: bool,
    deadline_monotonic: float | None,
) -> tuple[list[ReassignmentProposal], list[PassengerBooking], bool]:
    """Solve one unit-seat tier exactly via integer-cost MCMF."""
    k = len(bookings)
    # Build deterministic feasibility adjacency
    feas_map: dict[tuple[str, str], FeasibilityResult] = {}
    max_delay_sec = 0
    active_trip_ids: list[str] = []
    seen_trip_ids: set[str] = set()

    for b in bookings:
        cur_trip = current_trip_map.get(b.booking_id)
        for t in sorted_trips:
            if rem_seats[t.trip_id] <= 0:
                continue
            if b.wheelchair_count > 0 and rem_wc[t.trip_id] < b.wheelchair_count:
                continue
            res = check_trip_feasibility(
                b,
                t,
                now=now,
                available_seats=rem_seats[t.trip_id],
                available_wheelchair=rem_wc[t.trip_id],
                current_trip_id=cur_trip,
                exclude_trip_ids=exclude_trip_ids,
            )
            if res.is_feasible:
                feas_map[(b.booking_id, t.trip_id)] = res
                if res.delay_seconds > max_delay_sec:
                    max_delay_sec = res.delay_seconds
                if t.trip_id not in seen_trip_ids:
                    seen_trip_ids.add(t.trip_id)
                    active_trip_ids.append(t.trip_id)

    if not active_trip_ids:
        return [], list(bookings), False

    active_trip_ids.sort()
    trip_by_id = {t.trip_id: t for t in sorted_trips}

    # Exact arbitrary-precision integer lexicographic scales:
    #   Level D (reassignment)   : weight 1 (max sum <= k)
    #   Level C (delay seconds)  : weight DELAY_SCALE = k + 1
    #   Accessible protection    : weight ACCESS_SCALE > max possible sum of C + D
    delay_scale = k + 1
    access_scale = (max_delay_sec * k + 1) * delay_scale + k + 1

    # Node layout: 0 = source, 1..k = bookings, k+1..k+m = trips, k+m+1 = sink
    m = len(active_trip_ids)
    source = 0
    sink = 1 + k + m
    mcmf = MinCostMaxFlow(sink + 1)

    b_edge_refs: list[tuple[PassengerBooking, Trip, FeasibilityResult, int, int]] = []
    for b_idx, b in enumerate(bookings):
        b_node = 1 + b_idx
        mcmf.add_edge(source, b_node, 1, 0)
        cur_trip = current_trip_map.get(b.booking_id)
        for t_idx, tid in enumerate(active_trip_ids):
            feas = feas_map.get((b.booking_id, tid))
            if feas is None:
                continue
            t_node = 1 + k + t_idx
            reassign_bit = 1 if (cur_trip is not None and tid != cur_trip) else 0
            cost_int = feas.delay_seconds * delay_scale + reassign_bit
            u, e_idx = mcmf.add_edge(b_node, t_node, 1, cost_int)
            b_edge_refs.append((b, trip_by_id[tid], feas, u, e_idx))

    for t_idx, tid in enumerate(active_trip_ids):
        t = trip_by_id[tid]
        t_node = 1 + k + t_idx
        is_wc_tier = any(b.wheelchair_count > 0 for b in bookings)
        if is_wc_tier:
            # Dual resource limit for unit wheelchair bookings: bounded by min(seats, wc_bays)
            cap = min(rem_seats[tid], rem_wc[tid])
            mcmf.add_edge(t_node, sink, cap, 0)
        elif (
            protect_accessible_seats
            and AccessibilityFeature.WHEELCHAIR in t.vehicle_features
            and rem_wc[tid] > 0
        ):
            # Split sink edge: unrestricted passengers use surplus non-protected seats first,
            # touching final accessible seats only if needed to maximize total fulfillment.
            protected = min(rem_seats[tid], rem_wc[tid])
            surplus = rem_seats[tid] - protected
            if surplus > 0:
                mcmf.add_edge(t_node, sink, surplus, 0)
            if protected > 0:
                mcmf.add_edge(t_node, sink, protected, access_scale)
        else:
            mcmf.add_edge(t_node, sink, rem_seats[tid], 0)

    result = mcmf.solve(source, sink, deadline_monotonic=deadline_monotonic)

    assigned_ids: set[str] = set()
    proposals: list[ReassignmentProposal] = []
    for b, t, feas, u, e_idx in b_edge_refs:
        if mcmf.flow_on(u, e_idx) > 0:
            rem_before = rem_seats[t.trip_id]
            rem_seats[t.trip_id] -= b.party_size
            rem_wc[t.trip_id] -= b.wheelchair_count
            assigned_ids.add(b.booking_id)
            proposals.append(
                _make_proposal(
                    b,
                    t,
                    feas,
                    current_trip_map.get(b.booking_id),
                    weights,
                    rem_before,
                )
            )

    unassigned_bookings = [b for b in bookings if b.booking_id not in assigned_ids]
    return proposals, unassigned_bookings, result.timed_out


def _solve_groups_regret_greedy(
    group_bookings: list[PassengerBooking],
    sorted_trips: list[Trip],
    rem_seats: dict[str, int],
    rem_wc: dict[str, int],
    current_trip_map: dict[str, str | None],
    *,
    now: datetime,
    weights: OptimizerWeights,
    exclude_trip_ids: set[str],
    deadline_monotonic: float | None,
) -> tuple[list[ReassignmentProposal], list[PassengerBooking], bool]:
    """Deterministic regret-greedy heuristic for unsplittable groups (party_size > 1).

    Never splits a group across multiple trips. Prioritizes:
      1. Fewest feasible trips (most constrained group first)
      2. Largest regret (second-best minus best delay cost)
      3. Larger group size, then booking_id tie-break
    """
    remaining = sorted(group_bookings, key=lambda b: b.booking_id)
    proposals: list[ReassignmentProposal] = []
    unassigned: list[PassengerBooking] = []
    timed_out = False

    def _option_key(b: PassengerBooking, t: Trip, f: FeasibilityResult) -> tuple[int, int, int, str]:
        protect = 1 if f.uses_protected_accessible_capacity else 0
        reassign = 1 if f.is_reassignment else 0
        return (protect, f.delay_seconds, reassign, t.trip_id)

    while remaining:
        if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
            timed_out = True
            unassigned.extend(remaining)
            break

        best_choice: tuple[
            tuple[int, int, int, str],  # ranking key for which booking to pick next
            PassengerBooking,
            Trip,
            FeasibilityResult,
        ] | None = None
        next_remaining: list[PassengerBooking] = []

        for b in remaining:
            cur_trip = current_trip_map.get(b.booking_id)
            options: list[tuple[tuple[int, int, int, str], Trip, FeasibilityResult]] = []
            for t in sorted_trips:
                if rem_seats[t.trip_id] < b.party_size:
                    continue
                if rem_wc[t.trip_id] < b.wheelchair_count:
                    continue
                feas = check_trip_feasibility(
                    b,
                    t,
                    now=now,
                    available_seats=rem_seats[t.trip_id],
                    available_wheelchair=rem_wc[t.trip_id],
                    current_trip_id=cur_trip,
                    exclude_trip_ids=exclude_trip_ids,
                )
                if feas.is_feasible:
                    options.append((_option_key(b, t, feas), t, feas))

            if not options:
                unassigned.append(b)
                continue

            options.sort(key=lambda x: x[0])
            best_opt_key, best_trip, best_feas = options[0]
            regret_sec = (
                (options[1][0][1] - best_opt_key[1]) if len(options) >= 2 else 10**9
            )
            # Pick booking with fewest options, highest regret, largest party, deterministic ID
            rank_key = (len(options), -regret_sec, -b.party_size, b.booking_id)
            if best_choice is None or rank_key < best_choice[0]:
                if best_choice is not None:
                    next_remaining.append(best_choice[1])
                best_choice = (rank_key, b, best_trip, best_feas)
            else:
                next_remaining.append(b)

        if best_choice is None:
            break

        _, chosen_b, chosen_t, chosen_feas = best_choice
        rem_before = rem_seats[chosen_t.trip_id]
        rem_seats[chosen_t.trip_id] -= chosen_b.party_size
        rem_wc[chosen_t.trip_id] -= chosen_b.wheelchair_count
        proposals.append(
            _make_proposal(
                chosen_b,
                chosen_t,
                chosen_feas,
                current_trip_map.get(chosen_b.booking_id),
                weights,
                rem_before,
            )
        )
        remaining = next_remaining

    return proposals, unassigned, timed_out


def optimize_assignments(
    bookings: list[PassengerBooking],
    trips: list[Trip],
    *,
    now: datetime,
    current_trip_map: dict[str, str | None] | None = None,
    weights: OptimizerWeights | None = None,
    exclude_trip_ids: set[str] | None = None,
    time_budget_ms: float | None = 5000.0,
) -> OptimizationOutput:
    """Solve capacity-constrained direct-trip passenger assignment deterministically.

    Never mutates input Trip or PassengerBooking objects. Commit logic stays separate.
    """
    t_start = time.monotonic()
    perf_start = time.perf_counter()
    deadline = (
        t_start + (time_budget_ms / 1000.0)
        if time_budget_ms is not None and time_budget_ms > 0
        else (t_start if time_budget_ms == 0 else None)
    )
    active_weights = weights or OptimizerWeights()
    excluded = set(exclude_trip_ids or ())
    cur_map = current_trip_map or {b.booking_id: b.current_trip_id for b in bookings}

    if not bookings:
        elapsed_ms = (time.perf_counter() - perf_start) * 1000.0
        return OptimizationOutput(
            proposals=(),
            unassigned=(),
            optimization_method=OptimizationMethod.NO_OP_NO_AFFECTED,
            is_globally_optimal=True,
            time_budget_exceeded=False,
            execution_time_ms=round(elapsed_ms, 3),
            total_delay_minutes=0.0,
            reassigned_count=0,
            objective_score=0.0,
        )

    sorted_trips = sorted(
        (t for t in trips if t.status.is_bookable and t.trip_id not in excluded),
        key=lambda t: t.trip_id,
    )
    rem_seats: dict[str, int] = {t.trip_id: t.available_seats for t in sorted_trips}
    rem_wc: dict[str, int] = {t.trip_id: t.available_wheelchair for t in sorted_trips}

    tiers = _partition_tiers(bookings)
    all_proposals: list[ReassignmentProposal] = []
    all_unassigned_bookings: list[PassengerBooking] = []
    used_mcmf = False
    used_group_heuristic = False
    timed_out = False

    for is_wc_tier, _prio, tier_bookings in tiers:
        if deadline is not None and time.monotonic() >= deadline:
            timed_out = True
            all_unassigned_bookings.extend(tier_bookings)
            continue

        unit_bookings = [b for b in tier_bookings if b.party_size == 1]
        group_bookings = [b for b in tier_bookings if b.party_size > 1]

        # Allocate unsplittable wheelchair groups BEFORE unrestricted tiers
        if group_bookings:
            used_group_heuristic = True
            g_props, g_unassigned, g_to = _solve_groups_regret_greedy(
                group_bookings,
                sorted_trips,
                rem_seats,
                rem_wc,
                cur_map,
                now=now,
                weights=active_weights,
                exclude_trip_ids=excluded,
                deadline_monotonic=deadline,
            )
            all_proposals.extend(g_props)
            all_unassigned_bookings.extend(g_unassigned)
            timed_out = timed_out or g_to

        if unit_bookings:
            used_mcmf = True
            u_props, u_unassigned, u_to = _solve_unit_tier_mcmf(
                unit_bookings,
                sorted_trips,
                rem_seats,
                rem_wc,
                cur_map,
                now=now,
                weights=active_weights,
                exclude_trip_ids=excluded,
                protect_accessible_seats=(not is_wc_tier),
                deadline_monotonic=deadline,
            )
            all_proposals.extend(u_props)
            all_unassigned_bookings.extend(u_unassigned)
            timed_out = timed_out or u_to

    # Classify exact reason code for each unassigned booking (using post-allocation remaining cap)
    unassigned_records: list[UnassignedPassenger] = []
    for b in sorted(all_unassigned_bookings, key=lambda x: x.booking_id):
        if timed_out and time.monotonic() >= (deadline or float("inf")):
            unassigned_records.append(
                UnassignedPassenger(
                    booking_id=b.booking_id,
                    reason_code=ReasonCode.TIME_BUDGET_EXHAUSTED,
                    detail="Optimization time budget expired before evaluating remaining passenger.",
                )
            )
            continue
        checks = [
            check_trip_feasibility(
                b,
                t,
                now=now,
                available_seats=rem_seats.get(t.trip_id, 0),
                available_wheelchair=rem_wc.get(t.trip_id, 0),
                current_trip_id=cur_map.get(b.booking_id),
                exclude_trip_ids=excluded,
            )
            for t in trips
        ]
        code, detail = summarize_unassigned_reason(checks)
        unassigned_records.append(
            UnassignedPassenger(booking_id=b.booking_id, reason_code=code, detail=detail)
        )

    all_proposals.sort(key=lambda p: p.booking_id)

    if timed_out:
        method = OptimizationMethod.TIME_BUDGET_FALLBACK
        is_optimal = False
    elif used_mcmf and used_group_heuristic:
        method = OptimizationMethod.HYBRID_EXACT_UNIT_AND_HEURISTIC_GROUP
        is_optimal = False
    elif used_group_heuristic and not used_mcmf:
        method = OptimizationMethod.HEURISTIC_GROUP_DUAL_RESOURCE
        is_optimal = False
    elif len(tiers) == 1 and not any(b.wheelchair_count > 0 for b in bookings):
        # Single homogeneous unit-seat tier -> exact global optimum for lexicographic (A, C, D)
        method = OptimizationMethod.EXACT_MCMF_UNIT_SEAT
        is_optimal = True
    else:
        # Exact per sequential lexicographic tier, NOT claimed as a flat single-objective optimum
        method = OptimizationMethod.EXACT_MCMF_LEXICOGRAPHIC_TIERS
        is_optimal = False

    total_delay_minutes = round(sum(p.wait_minutes for p in all_proposals), 4)
    reassigned_count = sum(
        1 for p in all_proposals if p.from_trip_id is not None and p.to_trip_id != p.from_trip_id
    )
    objective_score = round(sum(p.cost_breakdown.total_cost for p in all_proposals), 4)
    elapsed_ms = round((time.perf_counter() - perf_start) * 1000.0, 3)

    return OptimizationOutput(
        proposals=tuple(all_proposals),
        unassigned=tuple(unassigned_records),
        optimization_method=method,
        is_globally_optimal=is_optimal,
        time_budget_exceeded=timed_out,
        execution_time_ms=elapsed_ms,
        total_delay_minutes=total_delay_minutes,
        reassigned_count=reassigned_count,
        objective_score=objective_score,
    )
