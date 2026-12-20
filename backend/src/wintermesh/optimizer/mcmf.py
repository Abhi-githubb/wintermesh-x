"""Exact integer-cost Minimum-Cost Maximum-Flow (MCMF) solver.

Uses Successive Shortest Augmenting Paths (SSAP) with Dijkstra and Johnson
node potentials. Integer costs eliminate floating-point drift in reduced costs,
guaranteeing exact non-negative reduced costs on every residual edge (forward
and reverse) after each augmentation.

Structural guarantee:
  1. Maximizes flow FIRST (every shortest augmenting path increases flow by >= 1
     until no s -> t path exists in the residual graph).
  2. Minimizes total exact integer edge cost across all maximum flows.
"""

from __future__ import annotations

import heapq
import time
from dataclasses import dataclass

_INF = 10**30


@dataclass(slots=True)
class _Edge:
    to: int
    rev: int
    cap: int
    cost: int


@dataclass(frozen=True, slots=True)
class MCMFResult:
    """Result from running MinCostMaxFlow.solve()."""

    max_flow: int
    min_cost: int
    timed_out: bool


class MinCostMaxFlow:
    """Deterministic integer-cost MCMF with residual reverse edges and Johnson potentials."""

    def __init__(self, node_count: int) -> None:
        if node_count < 2:
            raise ValueError("MCMF graph must contain at least source and sink nodes.")
        self.n = node_count
        self.graph: list[list[_Edge]] = [[] for _ in range(node_count)]

    def add_edge(self, u: int, v: int, capacity: int, cost: int) -> tuple[int, int]:
        """Add directed edge u -> v with capacity >= 0 and integer cost (may be >= 0).

        Returns (u, edge_index) so callers can inspect final flow via `flow_on(u, idx)`.
        """
        if capacity < 0:
            raise ValueError(f"Edge capacity must be >= 0, got {capacity}.")
        fwd_idx = len(self.graph[u])
        rev_idx = len(self.graph[v])
        self.graph[u].append(_Edge(to=v, rev=rev_idx, cap=capacity, cost=cost))
        self.graph[v].append(_Edge(to=u, rev=fwd_idx, cap=0, cost=-cost))
        return u, fwd_idx

    def flow_on(self, u: int, edge_idx: int) -> int:
        """Return flow pushed along forward edge (u, edge_idx)."""
        edge = self.graph[u][edge_idx]
        return self.graph[edge.to][edge.rev].cap

    def solve(
        self,
        source: int,
        sink: int,
        *,
        max_flow_limit: int | None = None,
        deadline_monotonic: float | None = None,
    ) -> MCMFResult:
        """Run Successive Shortest Augmenting Paths with Dijkstra + Johnson potentials.

        Supports negative initial edge costs safely via a Bellman-Ford initialization
        only if any negative edge exists (typically skipped for non-negative bipartite costs).
        Respects an optional monotonic time budget (`deadline_monotonic`), always leaving
        the residual graph in a valid feasible state upon returning.
        """
        n = self.n
        potentials = [0] * n
        if self._has_negative_active_cost():
            self._init_potentials_bellman_ford(source, potentials)

        total_flow = 0
        total_cost = 0
        timed_out = False

        while max_flow_limit is None or total_flow < max_flow_limit:
            if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                timed_out = True
                break

            dist = [_INF] * n
            parent_node = [-1] * n
            parent_edge = [-1] * n
            dist[source] = 0
            # Deterministic heap tie-breaking on (distance, node_index)
            pq: list[tuple[int, int]] = [(0, source)]

            while pq:
                d, u = heapq.heappop(pq)
                if d != dist[u]:
                    continue
                pu = potentials[u]
                for idx, e in enumerate(self.graph[u]):
                    if e.cap <= 0:
                        continue
                    reduced_cost = e.cost + pu - potentials[e.to]
                    nd = d + reduced_cost
                    if nd < dist[e.to]:
                        dist[e.to] = nd
                        parent_node[e.to] = u
                        parent_edge[e.to] = idx
                        heapq.heappush(pq, (nd, e.to))

            if dist[sink] == _INF:
                break

            # Update Johnson potentials for all reachable nodes so reverse edges remain >= 0
            for v in range(n):
                if dist[v] < _INF:
                    potentials[v] += dist[v]

            # Find bottleneck capacity along augmenting path
            add_flow = max_flow_limit - total_flow if max_flow_limit is not None else _INF
            v = sink
            while v != source:
                u = parent_node[v]
                e = self.graph[u][parent_edge[v]]
                if e.cap < add_flow:
                    add_flow = e.cap
                v = u

            # Augment flow along forward and reverse residual edges
            v = sink
            while v != source:
                u = parent_node[v]
                idx = parent_edge[v]
                e = self.graph[u][idx]
                e.cap -= add_flow
                self.graph[v][e.rev].cap += add_flow
                v = u

            total_flow += add_flow
            total_cost += add_flow * potentials[sink]

        return MCMFResult(max_flow=total_flow, min_cost=total_cost, timed_out=timed_out)

    def _has_negative_active_cost(self) -> bool:
        for edges in self.graph:
            for e in edges:
                if e.cap > 0 and e.cost < 0:
                    return True
        return False

    def _init_potentials_bellman_ford(self, source: int, potentials: list[int]) -> None:
        n = self.n
        for i in range(n):
            potentials[i] = _INF
        potentials[source] = 0
        for _ in range(n - 1):
            updated = False
            for u in range(n):
                if potentials[u] == _INF:
                    continue
                pu = potentials[u]
                for e in self.graph[u]:
                    if e.cap > 0 and pu + e.cost < potentials[e.to]:
                        potentials[e.to] = pu + e.cost
                        updated = True
            if not updated:
                break
        for i in range(n):
            if potentials[i] == _INF:
                potentials[i] = 0
