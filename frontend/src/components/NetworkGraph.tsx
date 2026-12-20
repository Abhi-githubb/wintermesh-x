import { useEffect, useMemo } from 'react';
import {
  Background,
  Controls,
  MarkerType,
  ReactFlow,
  ReactFlowProvider,
  useReactFlow,
  type Edge,
  type Node,
} from '@xyflow/react';
import '@xyflow/react/dist/style.css';
import type { NetworkSnapshot, RecoveryPlan } from '../lib/types';

interface NetworkGraphProps {
  snapshot: NetworkSnapshot;
  activePlan?: RecoveryPlan | null;
  height?: number;
}

type SegmentSeverity = 'OPERATIONAL' | 'DELAYED' | 'DISRUPTED';

const SEVERITY_RANK: Record<SegmentSeverity, number> = {
  OPERATIONAL: 0,
  DELAYED: 1,
  DISRUPTED: 2,
};

function FitViewOnChange({ layoutKey }: { layoutKey: string }) {
  const { fitView } = useReactFlow();
  useEffect(() => {
    const t = window.setTimeout(() => {
      fitView({ padding: 0.16, duration: 260, maxZoom: 1.15 });
    }, 40);
    return () => window.clearTimeout(t);
  }, [fitView, layoutKey]);
  return null;
}

function InnerNetworkGraph({ snapshot, activePlan, height = 430 }: NetworkGraphProps) {
  const { nodes, edges, layoutKey } = useMemo(() => {
    const stops = snapshot.stops;
    const count = stops.length;

    const disruptedStops = new Set<string>();
    const cancelledTripIds = new Set<string>();
    const delayedTripIds = new Set<string>();

    for (const t of snapshot.trips) {
      if (t.status === 'CANCELLED' || t.status === 'OUT_OF_SERVICE') {
        cancelledTripIds.add(t.trip_id);
        t.stop_times.forEach((st) => disruptedStops.add(st.stop_id));
      } else if (t.status === 'DELAYED') {
        delayedTripIds.add(t.trip_id);
      }
    }

    // Count unique routes serving each stop for cleaner hub detection
    const stopRouteCount = new Map<string, number>();
    for (const r of snapshot.routes) {
      for (const rs of r.stops) {
        stopRouteCount.set(rs.stop_id, (stopRouteCount.get(rs.stop_id) ?? 0) + 1);
      }
    }

    // Non-overlapping two-tier layout: hubs centered on inner row/ellipse, spokes evenly spaced outside
    const hubThreshold = Math.min(4, Math.max(2, Math.floor(count * 0.25)));
    const sortedByConnectivity = [...stops].sort(
      (a, b) => (stopRouteCount.get(b.stop_id) ?? 0) - (stopRouteCount.get(a.stop_id) ?? 0) || a.stop_id.localeCompare(b.stop_id),
    );
    const hubIds = new Set(sortedByConnectivity.slice(0, hubThreshold).map((s) => s.stop_id));
    const hubs = stops.filter((s) => hubIds.has(s.stop_id));
    const spokes = stops.filter((s) => !hubIds.has(s.stop_id));

    const centerX = 640;
    const centerY = 360;
    // Dynamic outer radii guarantee generous horizontal & vertical clearance even for 24+ stops
    const outerRx = Math.max(420, spokes.length * 36);
    const outerRy = Math.max(255, spokes.length * 19);
    const innerSpacing = 220;

    const posMap = new Map<string, { x: number; y: number }>();
    hubs.forEach((h, idx) => {
      const x = centerX + (idx - (hubs.length - 1) / 2) * innerSpacing;
      const y = centerY + (idx % 2 === 0 ? -42 : 42);
      posMap.set(h.stop_id, { x, y });
    });
    spokes.forEach((s, idx) => {
      const angle = (2 * Math.PI * idx) / Math.max(1, spokes.length) - Math.PI / 2;
      posMap.set(s.stop_id, {
        x: centerX + Math.cos(angle) * outerRx,
        y: centerY + Math.sin(angle) * outerRy,
      });
    });

    const builtNodes: Node[] = stops.map((s) => {
      const isHub = hubIds.has(s.stop_id);
      const isDisrupted = disruptedStops.has(s.stop_id);
      const routeCount = stopRouteCount.get(s.stop_id) ?? 0;
      const pos = posMap.get(s.stop_id) ?? { x: centerX, y: centerY };
      return {
        id: s.stop_id,
        position: pos,
        data: {
          label: (
            <div className="text-left leading-tight">
              <div className="flex items-center justify-between gap-2">
                <span className="font-mono text-[10px] font-semibold text-cyan-300">
                  {s.stop_id.replace('SIM-STOP-', 'S')}
                </span>
                <span className="font-mono text-[9px] text-slate-400">{routeCount}rt</span>
              </div>
              <div className="text-[11px] font-medium text-slate-100 truncate max-w-[125px] mt-0.5">
                {s.name.replace(' (Simulated)', '')}
              </div>
              {s.is_heated_shelter && (
                <div className="text-[9px] text-emerald-300/90 mt-0.5">Heated Shelter</div>
              )}
            </div>
          ),
        },
        style: {
          background: isHub ? '#10203a' : '#0b1528',
          border: `1.5px solid ${isDisrupted ? '#ef4444' : isHub ? '#22d3ee' : '#334155'}`,
          borderRadius: 7,
          padding: '7px 10px',
          width: 146,
          boxShadow: isDisrupted
            ? '0 0 0 2px rgba(239,68,68,0.22)'
            : isHub
              ? '0 0 0 1px rgba(34,211,238,0.2)'
              : 'none',
        },
      };
    });

    // Aggregate shared directed route segments (a -> b) to eliminate redundant overlapping arrows
    const segmentMap = new Map<
      string,
      { source: string; target: string; codes: string[]; severity: SegmentSeverity }
    >();

    for (const r of snapshot.routes) {
      const routeTrips = snapshot.trips.filter((t) => t.route_id === r.route_id);
      const severity: SegmentSeverity = routeTrips.some((t) => cancelledTripIds.has(t.trip_id))
        ? 'DISRUPTED'
        : routeTrips.some((t) => delayedTripIds.has(t.trip_id))
          ? 'DELAYED'
          : 'OPERATIONAL';

      for (let i = 0; i < r.stops.length - 1; i++) {
        const source = r.stops[i].stop_id;
        const target = r.stops[i + 1].stop_id;
        const key = `${source}->${target}`;
        const existing = segmentMap.get(key);
        if (!existing) {
          segmentMap.set(key, { source, target, codes: [r.code], severity });
        } else {
          if (!existing.codes.includes(r.code)) existing.codes.push(r.code);
          if (SEVERITY_RANK[severity] > SEVERITY_RANK[existing.severity]) {
            existing.severity = severity;
          }
        }
      }
    }

    const builtEdges: Edge[] = [];
    for (const [key, seg] of segmentMap.entries()) {
      const color =
        seg.severity === 'DISRUPTED'
          ? '#ef4444'
          : seg.severity === 'DELAYED'
            ? '#f59e0b'
            : '#38bdf8';
      const label =
        seg.codes.length <= 2
          ? seg.codes.join(', ')
          : `${seg.codes.slice(0, 2).join(', ')} +${seg.codes.length - 2}`;

      builtEdges.push({
        id: `seg-${key}`,
        source: seg.source,
        target: seg.target,
        type: 'smoothstep',
        label: seg.codes.length > 1 || seg.severity !== 'OPERATIONAL' ? label : undefined,
        labelStyle: { fill: '#e2e8f0', fontSize: 10, fontFamily: 'JetBrains Mono, monospace' },
        labelBgStyle: { fill: '#091122', fillOpacity: 0.9 },
        labelBgPadding: [4, 2],
        labelBgBorderRadius: 3,
        style: {
          stroke: color,
          strokeWidth: seg.severity === 'DISRUPTED' ? 2.4 : Math.min(2.6, 1.3 + seg.codes.length * 0.35),
          opacity: seg.severity === 'OPERATIONAL' ? 0.58 : 0.9,
        },
        markerEnd: { type: MarkerType.ArrowClosed, color, width: 12, height: 12 },
      });
    }

    // Aggregate recovery corridors (distinct styling for PROPOSED vs COMMITTED / PARTIALLY_COMMITTED)
    if (
      activePlan &&
      activePlan.proposals.length > 0 &&
      ['PROPOSED', 'COMMITTED', 'PARTIALLY_COMMITTED'].includes(activePlan.status)
    ) {
      const isCommitted =
        activePlan.status === 'COMMITTED' || activePlan.status === 'PARTIALLY_COMMITTED';
      const altAgg = new Map<string, { source: string; target: string; pax: number; bookings: number }>();
      for (const p of activePlan.proposals) {
        const key = `${p.origin_stop_id}->${p.destination_stop_id}`;
        const cur = altAgg.get(key);
        if (!cur) {
          altAgg.set(key, { source: p.origin_stop_id, target: p.destination_stop_id, pax: p.party_size, bookings: 1 });
        } else {
          cur.pax += p.party_size;
          cur.bookings += 1;
        }
      }
      for (const [key, alt] of altAgg.entries()) {
        const color = isCommitted ? '#34d399' : '#10b981';
        builtEdges.push({
          id: `rec-${activePlan.status}-${key}`,
          source: alt.source,
          target: alt.target,
          animated: !isCommitted,
          label: `${isCommitted ? 'COMMITTED' : 'PROPOSED'} +${alt.pax} pax`,
          labelStyle: { fill: '#d1fae5', fontSize: 10, fontFamily: 'JetBrains Mono, monospace', fontWeight: 600 },
          labelBgStyle: { fill: '#064e3b', fillOpacity: 0.92 },
          labelBgPadding: [5, 2],
          labelBgBorderRadius: 4,
          style: {
            stroke: color,
            strokeWidth: isCommitted ? 3 : 2.4,
            strokeDasharray: isCommitted ? undefined : '7 4',
          },
          markerEnd: { type: MarkerType.ArrowClosed, color, width: 15, height: 15 },
        });
      }
    }

    const key = `${stops.length}:${snapshot.routes.length}:${builtEdges.length}:${activePlan?.plan_id ?? 'none'}:${activePlan?.status ?? 'none'}`;
    return { nodes: builtNodes, edges: builtEdges, layoutKey: key };
  }, [snapshot, activePlan]);

  if (snapshot.stops.length === 0) {
    return (
      <div
        style={{ height }}
        className="flex items-center justify-center text-sm text-slate-400 bg-navy-950/60 rounded-b-lg"
      >
        No transit network loaded yet. Seed a simulated scenario to inspect topology.
      </div>
    );
  }

  return (
    <div className="flex flex-col">
      <div style={{ height }} className="w-full bg-navy-950 overflow-hidden">
        <ReactFlow
          nodes={nodes}
          edges={edges}
          minZoom={0.22}
          maxZoom={1.6}
          fitView
          fitViewOptions={{ padding: 0.16, maxZoom: 1.15 }}
          proOptions={{ hideAttribution: true }}
        >
          <FitViewOnChange layoutKey={layoutKey} />
          <Background color="#1e293b" gap={26} />
          <Controls showInteractive={false} />
        </ReactFlow>
      </div>
      <div className="px-4 py-2 border-t border-slate-700/40 bg-navy-900/90 rounded-b-lg flex flex-wrap items-center gap-x-5 gap-y-1.5 text-[11px] font-mono text-slate-300">
        <LegendItem color="#38bdf8" label="Operational" />
        <LegendItem color="#f59e0b" label="Delayed" />
        <LegendItem color="#ef4444" label="Disrupted / Cancelled" />
        <LegendItem color="#10b981" dashed label="Proposed Recovery" />
        <LegendItem color="#34d399" bold label="Committed Recovery" />
      </div>
    </div>
  );
}

function LegendItem({
  color,
  label,
  dashed,
  bold,
}: {
  color: string;
  label: string;
  dashed?: boolean;
  bold?: boolean;
}) {
  return (
    <span className="inline-flex items-center gap-1.5">
      <svg width="22" height="8" className="shrink-0" aria-hidden="true">
        <line
          x1="0"
          y1="4"
          x2="22"
          y2="4"
          stroke={color}
          strokeWidth={bold ? 3 : 2}
          strokeDasharray={dashed ? '5 3' : undefined}
        />
      </svg>
      <span>{label}</span>
    </span>
  );
}

export function NetworkGraph(props: NetworkGraphProps) {
  return (
    <ReactFlowProvider>
      <InnerNetworkGraph {...props} />
    </ReactFlowProvider>
  );
}
