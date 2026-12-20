import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { AlertTriangle, ArrowRight, Database, Flame, RefreshCw } from 'lucide-react';
import { Link } from 'react-router-dom';
import { Bar, BarChart, Cell, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts';
import { api, ApiError } from '../lib/api';
import type { ActorRole } from '../lib/types';
import { NetworkGraph } from '../components/NetworkGraph';
import { ErrorBanner, StatusPill } from '../components/StatusPill';

interface Props {
  actorRole: ActorRole;
  onRefreshed: (ts: string) => void;
}

const STATUS_COLORS: Record<string, string> = {
  SCHEDULED: '#22d3ee',
  DELAYED: '#f59e0b',
  RESTORED: '#10b981',
  CANCELLED: '#ef4444',
  OUT_OF_SERVICE: '#ef4444',
  COMPLETED: '#64748b',
};

function formatRuntimeMs(ms: number | undefined | null): string {
  if (ms === undefined || ms === null) return '—';
  if (ms <= 0) return '< 0.01 ms';
  return ms < 1 ? `${ms.toFixed(2)} ms` : `${ms.toFixed(1)} ms`;
}

export function OperationsCenter({ actorRole, onRefreshed }: Props) {
  const qc = useQueryClient();

  const metricsQ = useQuery({
    queryKey: ['metrics'],
    queryFn: async () => {
      const m = await api.metrics();
      onRefreshed(m.computed_at);
      return m;
    },
    refetchInterval: 5000,
  });

  const snapshotQ = useQuery({
    queryKey: ['snapshot'],
    queryFn: () => api.snapshot(),
    refetchInterval: 5000,
  });

  const plansQ = useQuery({
    queryKey: ['plans'],
    queryFn: api.plans,
    refetchInterval: 5000,
  });

  const invalidateAll = () => {
    qc.invalidateQueries({ queryKey: ['metrics'] });
    qc.invalidateQueries({ queryKey: ['snapshot'] });
    qc.invalidateQueries({ queryKey: ['plans'] });
    qc.invalidateQueries({ queryKey: ['audit'] });
    qc.invalidateQueries({ queryKey: ['demo-passengers'] });
  };

  const seedMutation = useMutation({
    mutationFn: (preset: 'standard' | 'high_demand') =>
      api.seedScenario(
        { actorId: 'ops-console', role: actorRole },
        preset === 'high_demand'
          ? { seed: 2026, num_stops: 24, num_vehicles: 30, num_bookings: 240 }
          : { seed: 2026, num_stops: 12, num_vehicles: 14, num_bookings: 64 },
      ),
    onSuccess: invalidateAll,
  });

  const m = metricsQ.data;
  const snap = snapshotQ.data;
  const latestPlan = plansQ.data?.plans?.[0] ?? null;

  // Show PROPOSED, PARTIALLY_COMMITTED, or COMMITTED overlay clearly on the graph
  const graphPlan =
    latestPlan && ['PROPOSED', 'PARTIALLY_COMMITTED', 'COMMITTED'].includes(latestPlan.status)
      ? latestPlan
      : null;

  const activeTripsCount = snap
    ? snap.trips.filter((t) => ['SCHEDULED', 'DELAYED', 'RESTORED'].includes(t.status)).length
    : 0;
  const cancelledTripsCount = snap
    ? snap.trips.filter((t) => ['CANCELLED', 'OUT_OF_SERVICE'].includes(t.status)).length
    : 0;

  // Distinguish BOOKING counts vs PASSENGER (person/seat) counts accurately — no fabrication!
  const recoveredBookingsCount = latestPlan ? latestPlan.proposals.length : 0;
  const recoveredPassengersCount = latestPlan
    ? latestPlan.proposals.reduce((sum, p) => sum + p.party_size, 0)
    : 0;
  const affectedBookingsCount = latestPlan ? latestPlan.affected_passenger_count : 0;
  const unassignedPlanBookings = latestPlan ? latestPlan.unassigned.length : 0;
  const globalUnassignedBookings = m?.bookings_by_allocation_status?.UNASSIGNED ?? 0;

  const chartData = Object.entries(m?.trips_by_status ?? {}).map(([name, count]) => ({
    name,
    count,
  }));

  const isEmpty = snap && snap.trips.length === 0;
  const isSimulatedOnly =
    (m?.origin_counts.SIMULATED_TRIPS ?? 0) > 0 && (m?.origin_counts.LIVE_REPORTED_TRIPS ?? 0) === 0;

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-end justify-between gap-4">
        <div>
          <div className="flex items-center gap-2.5">
            <h1 className="text-xl font-semibold text-slate-50 tracking-tight">
              Operations Center
            </h1>
            {isSimulatedOnly && <StatusPill status="SIMULATED" />}
          </div>
          <p className="text-sm text-slate-400 mt-0.5">
            Live state derived directly from Amazon DynamoDB via WinterMesh X API. Booking records and passenger seats are tracked separately.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            className="btn-ghost"
            onClick={() => {
              metricsQ.refetch();
              snapshotQ.refetch();
              plansQ.refetch();
            }}
          >
            <RefreshCw className="w-4 h-4" />
            Refresh
          </button>
          <button
            className="btn-ghost"
            title="Synthetic demo preset: 12 stops, 14 vehicles, 64 bookings (SIMULATED)"
            onClick={() => seedMutation.mutate('standard')}
            disabled={seedMutation.isPending}
          >
            <Database className="w-4 h-4" />
            {seedMutation.isPending ? 'Seeding…' : 'Seed Standard (SIM)'}
          </button>
          <button
            className="btn-primary"
            title="High-demand synthetic winter preset: 24 stops, 30 vehicles, 240 bookings (SIMULATED)"
            onClick={() => seedMutation.mutate('high_demand')}
            disabled={seedMutation.isPending}
          >
            <Flame className="w-4 h-4" />
            {seedMutation.isPending ? 'Seeding…' : 'High-Demand Preset (SIM)'}
          </button>
        </div>
      </div>

      {(metricsQ.isError || snapshotQ.isError || seedMutation.isError) && (
        <ErrorBanner
          code={
            (seedMutation.error as ApiError | null)?.code ??
            (metricsQ.error as ApiError | null)?.code
          }
          message={
            (seedMutation.error as Error | null)?.message ??
            (metricsQ.error as Error | null)?.message ??
            (snapshotQ.error as Error | null)?.message ??
            'Failed to load operations data from backend API.'
          }
        />
      )}

      {/* Primary KPI Row (explicitly labeled Bookings vs Passengers/Seats) */}
      <div className="grid grid-cols-2 lg:grid-cols-4 xl:grid-cols-8 gap-3">
        <KpiCard label="Total Bookings" value={m?.bookings_total ?? '—'} />
        <KpiCard label="Seated Passengers" value={m?.reserved_seats ?? '—'} accent="emerald" />
        <KpiCard label="Vehicles" value={snap?.vehicles.length ?? '—'} accent="cyan" />
        <KpiCard label="Routes" value={snap?.routes.length ?? '—'} accent="cyan" />
        <KpiCard label="Active Trips" value={activeTripsCount} accent="emerald" />
        <KpiCard
          label="Cancelled Trips"
          value={cancelledTripsCount}
          accent={cancelledTripsCount > 0 ? 'red' : undefined}
        />
        <KpiCard
          label="Unassigned Bk."
          value={m ? globalUnassignedBookings : '—'}
          accent={globalUnassignedBookings > 0 ? 'red' : undefined}
        />
        <KpiCard
          label="Capacity Util."
          value={m ? `${(m.capacity_utilization * 100).toFixed(1)}%` : '—'}
        />
      </div>

      {/* Main Grid: Graph + Recovery Summary & Status */}
      <div className="grid grid-cols-1 xl:grid-cols-3 gap-4">
        <div className="panel xl:col-span-2 flex flex-col">
          <div className="panel-header">
            <div>
              <h2 className="text-sm font-semibold text-slate-100">
                Network Topology (Aggregated Synthetic Corridors)
              </h2>
              <p className="text-[11px] text-slate-400">
                Hub-and-spoke layout with shared directed segments merged. Auto-fits on load and plan updates.
              </p>
            </div>
            {latestPlan && (
              <div className="flex items-center gap-2">
                <StatusPill status={latestPlan.status} />
                <span className="text-[11px] font-mono text-slate-300">
                  {formatRuntimeMs(latestPlan.execution_time_ms)}
                </span>
              </div>
            )}
          </div>
          {snapshotQ.isLoading ? (
            <div className="h-[440px] flex items-center justify-center text-sm text-slate-400">
              Loading network topology…
            </div>
          ) : snap ? (
            <NetworkGraph snapshot={snap} activePlan={graphPlan} height={440} />
          ) : null}
        </div>

        <div className="space-y-4">
          {/* Dedicated Recovery Summary */}
          <div className="panel">
            <div className="panel-header">
              <h2 className="text-sm font-semibold text-slate-100">Recovery Summary (Latest Plan)</h2>
              <Link
                to="/recovery"
                className="text-xs text-cyan-300 hover:text-cyan-200 inline-flex items-center gap-1"
              >
                Open <ArrowRight className="w-3.5 h-3.5" />
              </Link>
            </div>
            <div className="p-4 space-y-3">
              {!latestPlan ? (
                <div className="text-xs text-slate-500">
                  No recovery plan yet. Trigger a disruption in the Recovery Center.
                </div>
              ) : (
                <>
                  <div className="grid grid-cols-3 gap-2 text-center">
                    <div className="bg-navy-950 border border-slate-700/50 rounded p-2">
                      <div className="text-[10px] text-slate-400">Affected Bk.</div>
                      <div className="font-mono text-lg text-amber-300">{affectedBookingsCount}</div>
                    </div>
                    <div className="bg-navy-950 border border-slate-700/50 rounded p-2">
                      <div className="text-[10px] text-slate-400">Recovered Pax</div>
                      <div className="font-mono text-lg text-emerald-300">{recoveredPassengersCount}</div>
                      <div className="text-[9px] font-mono text-slate-500">{recoveredBookingsCount} bk.</div>
                    </div>
                    <div className="bg-navy-950 border border-slate-700/50 rounded p-2">
                      <div className="text-[10px] text-slate-400">Unassigned Bk.</div>
                      <div className={`font-mono text-lg ${unassignedPlanBookings > 0 ? 'text-red-300' : 'text-slate-200'}`}>
                        {unassignedPlanBookings}
                      </div>
                    </div>
                  </div>
                  <div className="space-y-2 text-xs pt-1 border-t border-slate-800">
                    <Row label="Plan Status" value={latestPlan.status} />
                    <Row label="Planning Runtime" value={formatRuntimeMs(latestPlan.execution_time_ms)} />
                    <Row label="Total Proposal Wait" value={`${latestPlan.total_delay_minutes.toFixed(1)} min`} />
                    <Row
                      label="Accessible Bays Rem."
                      value={`${m?.accessible_capacity_remaining ?? 0}`}
                    />
                    <Row
                      label="Solver Method"
                      value={latestPlan.optimization_method.replace(/_/g, ' ')}
                    />
                  </div>
                </>
              )}
            </div>
          </div>

          <div className="panel">
            <div className="panel-header">
              <h2 className="text-sm font-semibold text-slate-100">Trip Operational Status</h2>
              <span className="text-xs font-mono text-slate-400">{m?.trips_total ?? 0} total</span>
            </div>
            <div className="p-4 h-[195px]">
              {chartData.length === 0 ? (
                <div className="h-full flex items-center justify-center text-xs text-slate-500">
                  No trips registered.
                </div>
              ) : (
                <ResponsiveContainer width="100%" height="100%">
                  <BarChart data={chartData} layout="vertical" margin={{ left: 16, right: 16 }}>
                    <XAxis type="number" stroke="#64748b" fontSize={11} allowDecimals={false} />
                    <YAxis
                      type="category"
                      dataKey="name"
                      stroke="#94a3b8"
                      fontSize={10}
                      width={96}
                    />
                    <Tooltip
                      contentStyle={{
                        backgroundColor: '#091122',
                        border: '1px solid rgba(148,163,184,0.3)',
                        fontSize: 12,
                      }}
                    />
                    <Bar dataKey="count" radius={[0, 3, 3, 0]}>
                      {chartData.map((d) => (
                        <Cell key={d.name} fill={STATUS_COLORS[d.name] ?? '#38bdf8'} />
                      ))}
                    </Bar>
                  </BarChart>
                </ResponsiveContainer>
              )}
            </div>
          </div>
        </div>
      </div>

      {isEmpty && (
        <div className="panel p-4 flex items-center gap-3 text-sm text-amber-200 bg-amber-500/5 border-amber-500/30">
          <AlertTriangle className="w-5 h-5 text-amber-400 shrink-0" />
          <span>
            Amazon DynamoDB is currently empty. Choose <strong>Seed Standard (SIM)</strong> or{' '}
            <strong>High-Demand Preset (SIM)</strong> to load synthetic winter corridor data.
          </span>
        </div>
      )}
    </div>
  );
}

function KpiCard({
  label,
  value,
  accent,
}: {
  label: string;
  value: string | number;
  accent?: 'cyan' | 'emerald' | 'amber' | 'red';
}) {
  const color =
    accent === 'cyan'
      ? 'text-cyan-300'
      : accent === 'emerald'
        ? 'text-emerald-300'
        : accent === 'amber'
          ? 'text-amber-300'
          : accent === 'red'
            ? 'text-red-300'
            : 'text-slate-50';
  return (
    <div className="panel px-3.5 py-3">
      <div className="text-[11px] text-slate-400 truncate">{label}</div>
      <div className={`text-xl font-semibold font-mono tabular-nums mt-1 ${color}`}>{value}</div>
    </div>
  );
}

function Row({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex items-center justify-between gap-3">
      <span className="text-slate-400">{label}</span>
      <span className="font-mono text-slate-100 text-right truncate max-w-[185px]" title={value}>
        {value}
      </span>
    </div>
  );
}
