import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Bar, BarChart, CartesianGrid, Legend, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts';
import { api } from '../lib/api';
import { ErrorBanner, StatusPill } from '../components/StatusPill';

export function BenchmarkLab() {
  const [selectedSeed, setSelectedSeed] = useState<number | 'ALL'>(2026);
  const q = useQuery({ queryKey: ['benchmarks'], queryFn: api.benchmarks });

  const report = q.data;
  const seeds = report?.seeds ?? [];
  const rows =
    selectedSeed === 'ALL'
      ? report?.results ?? []
      : (report?.results ?? []).filter((r) => r.seed === selectedSeed);

  const waitChartData = (report?.per_seed ?? []).map((entry) => {
    const opt = entry.results.find((r) => r.algorithm === 'wintermesh_optimizer');
    const fcfs = entry.results.find((r) => r.algorithm === 'fcfs_greedy_baseline');
    return {
      seed: `Seed ${entry.seed}`,
      'OPT Pax-Min Lost': opt?.total_passenger_minutes_lost ?? 0,
      'FCFS Pax-Min Lost': fcfs?.total_passenger_minutes_lost ?? 0,
    };
  });

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-end justify-between gap-4">
        <div>
          <div className="flex items-center gap-2.5">
            <h1 className="text-xl font-semibold text-slate-50 tracking-tight">Benchmark Lab</h1>
            <StatusPill status="SIMULATED" />
          </div>
          <p className="text-sm text-slate-400 mt-0.5">
            Real measured outputs from <code className="font-mono">backend/benchmarks/benchmark_multiseed.json</code>.
            Trade-offs and unfavorable wait-time results from accessible-capacity protection are shown unmodified.
          </p>
        </div>

        <select
          value={selectedSeed}
          onChange={(e) => setSelectedSeed(e.target.value === 'ALL' ? 'ALL' : Number(e.target.value))}
          className="input-field w-40 font-mono"
        >
          <option value="ALL">ALL SEEDS ({seeds.length})</option>
          {seeds.map((s) => (
            <option key={s} value={s}>
              Seed {s}
            </option>
          ))}
        </select>
      </div>

      {q.isError && <ErrorBanner message={(q.error as Error).message} />}

      {report?.disclaimer && (
        <div className="rounded-md bg-amber-500/8 border border-amber-500/25 px-4 py-2.5 text-xs text-amber-200">
          {report.disclaimer}
        </div>
      )}

      {waitChartData.length > 0 && (
        <div className="panel">
          <div className="panel-header">
            <h2 className="text-sm font-semibold text-slate-100">
              Total Passenger-Minutes Lost Across All Measured Seeds (Lower is Less Delay)
            </h2>
          </div>
          <div className="p-4 h-[280px]">
            <ResponsiveContainer width="100%" height="100%">
              <BarChart data={waitChartData}>
                <CartesianGrid stroke="rgba(148,163,184,0.12)" strokeDasharray="3 3" />
                <XAxis dataKey="seed" stroke="#94a3b8" fontSize={12} />
                <YAxis stroke="#94a3b8" fontSize={11} />
                <Tooltip
                  contentStyle={{
                    backgroundColor: '#091122',
                    border: '1px solid rgba(148,163,184,0.3)',
                    fontSize: 12,
                  }}
                />
                <Legend wrapperStyle={{ fontSize: 12 }} />
                <Bar dataKey="OPT Pax-Min Lost" fill="#22d3ee" radius={[3, 3, 0, 0]} />
                <Bar dataKey="FCFS Pax-Min Lost" fill="#64748b" radius={[3, 3, 0, 0]} />
              </BarChart>
            </ResponsiveContainer>
          </div>
        </div>
      )}

      <div className="panel overflow-x-auto">
        <table className="w-full text-xs text-left">
          <thead className="bg-navy-950 text-slate-400 font-mono uppercase text-[10px]">
            <tr>
              <th className="px-3 py-2.5">Seed</th>
              <th className="px-3 py-2.5">Algorithm</th>
              <th className="px-3 py-2.5">Pax Fulfilled</th>
              <th className="px-3 py-2.5">WC Fulfilled</th>
              <th className="px-3 py-2.5">Bk Avg Wait</th>
              <th className="px-3 py-2.5">Pax Avg Wait</th>
              <th className="px-3 py-2.5">Pax-Min Lost</th>
              <th className="px-3 py-2.5">Overbook</th>
              <th className="px-3 py-2.5">Access. Viol</th>
              <th className="px-3 py-2.5">Runtime</th>
              <th className="px-3 py-2.5">Optimality Scope</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-800">
            {rows.map((r) => (
              <tr key={`${r.seed}-${r.algorithm}`} className="hover:bg-navy-800/40">
                <td className="px-3 py-2.5 font-mono text-slate-300">{r.seed}</td>
                <td className="px-3 py-2.5 font-mono text-cyan-300">{r.algorithm}</td>
                <td className="px-3 py-2.5 font-mono text-slate-100">
                  {r.fulfilled_passengers} / {r.fulfilled_passengers + r.unfulfilled_passengers}
                </td>
                <td className="px-3 py-2.5 font-mono text-emerald-300">
                  {r.wheelchair_fulfilled} / {r.wheelchair_affected}
                </td>
                <td className="px-3 py-2.5 font-mono text-slate-200">
                  {r.booking_weighted_avg_wait_minutes.toFixed(2)}m
                </td>
                <td className="px-3 py-2.5 font-mono text-slate-200">
                  {r.passenger_weighted_avg_wait_minutes.toFixed(2)}m
                </td>
                <td className="px-3 py-2.5 font-mono text-amber-300">
                  {r.total_passenger_minutes_lost.toFixed(1)}
                </td>
                <td className="px-3 py-2.5 font-mono text-emerald-300">{r.overbooking_violations}</td>
                <td className="px-3 py-2.5 font-mono text-emerald-300">{r.accessibility_violations}</td>
                <td className="px-3 py-2.5 font-mono text-slate-300">
                  {r.planning_execution_time_ms.toFixed(1)}ms
                </td>
                <td className="px-3 py-2.5 font-mono text-[10px] text-slate-400">
                  {r.optimality_scope}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}
