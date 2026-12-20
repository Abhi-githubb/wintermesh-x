"""WinterMesh X pure Python optimization, baseline, and recovery engine."""

from wintermesh.optimizer.baseline import allocate_fcfs_greedy
from wintermesh.optimizer.engine import OptimizationOutput, optimize_assignments
from wintermesh.optimizer.feasibility import (
    FeasibilityResult,
    check_trip_feasibility,
    summarize_unassigned_reason,
)
from wintermesh.optimizer.mcmf import MCMFResult, MinCostMaxFlow
from wintermesh.optimizer.recovery import RecoveryOutcome, generate_recovery_plan

__all__ = [
    "FeasibilityResult",
    "MCMFResult",
    "MinCostMaxFlow",
    "OptimizationOutput",
    "RecoveryOutcome",
    "allocate_fcfs_greedy",
    "check_trip_feasibility",
    "generate_recovery_plan",
    "optimize_assignments",
    "summarize_unassigned_reason",
]
