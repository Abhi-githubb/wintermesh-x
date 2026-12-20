import { useMemo, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Search } from 'lucide-react';
import { api } from '../lib/api';
import { ErrorBanner, StatusPill } from '../components/StatusPill';

export function FleetManagement() {
  const [search, setSearch] = useState('');
  const [statusFilter, setStatusFilter] = useState('ALL');
  const [tab, setTab] = useState<'TRIPS' | 'VEHICLES'>('TRIPS');

  const snapshotQ = useQuery({ queryKey: ['snapshot'], queryFn: () => api.snapshot(), refetchInterval: 5000 });
  const q = search.trim().toLowerCase();

  const filteredTrips = useMemo(() => {
    const rows = snapshotQ.data?.trips ?? [];
    return rows.filter((t) => {
      if (statusFilter !== 'ALL' && t.status !== statusFilter) return false;
      if (!q) return true;
      return (
        t.trip_id.toLowerCase().includes(q) ||
        t.vehicle_id.toLowerCase().includes(q) ||
        t.route_id.toLowerCase().includes(q)
      );
    });
  }, [snapshotQ.data, statusFilter, q]);

  const filteredVehicles = useMemo(() => {
    const rows = snapshotQ.data?.vehicles ?? [];
    return rows.filter((v) => {
      if (!q) return true;
      return v.vehicle_id.toLowerCase().includes(q) || v.label.toLowerCase().includes(q);
    });
  }, [snapshotQ.data, q]);

  return (
    <div className="space-y-5">
      <div>
        <h1 className="text-xl font-semibold text-slate-50 tracking-tight">Fleet Management</h1>
        <p className="text-sm text-slate-400 mt-0.5">
          Searchable capacities, accessibility capabilities, operational states, and optimistic concurrency versions.
          Simulated corridor IDs are never displayed as live GPS locations.
        </p>
      </div>

      {snapshotQ.isError && <ErrorBanner message={(snapshotQ.error as Error).message} />}

      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="inline-flex rounded-md border border-slate-700/60 bg-navy-900 p-0.5">
          <button
            onClick={() => setTab('TRIPS')}
            className={`px-3 py-1.5 text-xs font-semibold rounded ${
              tab === 'TRIPS' ? 'bg-cyan-500/20 text-cyan-300' : 'text-slate-400'
            }`}
          >
            Trips ({filteredTrips.length})
          </button>
          <button
            onClick={() => setTab('VEHICLES')}
            className={`px-3 py-1.5 text-xs font-semibold rounded ${
              tab === 'VEHICLES' ? 'bg-cyan-500/20 text-cyan-300' : 'text-slate-400'
            }`}
          >
            Vehicles ({filteredVehicles.length})
          </button>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <div className="relative">
            <Search className="w-4 h-4 text-slate-500 absolute left-2.5 top-2.5" />
            <input
              type="text"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="Search ID, vehicle, route…"
              className="input-field pl-8 w-56"
            />
          </div>
          {tab === 'TRIPS' && (
            <select
              value={statusFilter}
              onChange={(e) => setStatusFilter(e.target.value)}
              className="input-field w-44 font-mono"
            >
              <option value="ALL">ALL STATUSES</option>
              <option value="SCHEDULED">SCHEDULED</option>
              <option value="DELAYED">DELAYED</option>
              <option value="RESTORED">RESTORED</option>
              <option value="CANCELLED">CANCELLED</option>
            </select>
          )}
        </div>
      </div>

      <div className="panel overflow-x-auto">
        {tab === 'TRIPS' ? (
          <table className="w-full text-xs text-left">
            <thead className="bg-navy-950 text-slate-400 font-mono uppercase text-[10px]">
              <tr>
                <th className="px-4 py-2.5">Trip</th>
                <th className="px-4 py-2.5">Route / Vehicle</th>
                <th className="px-4 py-2.5">Seats (Res/Eff/Max)</th>
                <th className="px-4 py-2.5">WC Bays</th>
                <th className="px-4 py-2.5">Features</th>
                <th className="px-4 py-2.5">Status</th>
                <th className="px-4 py-2.5">Delay</th>
                <th className="px-4 py-2.5">Ver</th>
                <th className="px-4 py-2.5">Origin</th>
                <th className="px-4 py-2.5">Updated</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-800">
              {filteredTrips.length === 0 ? (
                <tr>
                  <td colSpan={10} className="px-4 py-6 text-center text-slate-500">
                    No matching trips found.
                  </td>
                </tr>
              ) : (
                filteredTrips.map((t) => (
                  <tr key={t.trip_id} className="hover:bg-navy-800/40">
                    <td className="px-4 py-2.5 font-mono text-slate-100">{t.trip_id}</td>
                    <td className="px-4 py-2.5 font-mono text-slate-300">
                      {t.route_id} · {t.vehicle_id}
                    </td>
                    <td className="px-4 py-2.5 font-mono text-slate-100">
                      {t.reserved_seats} / {t.effective_seat_capacity} / {t.max_seat_capacity}
                    </td>
                    <td className="px-4 py-2.5 font-mono text-cyan-300">
                      {t.reserved_wheelchair}/{t.effective_wheelchair_capacity}
                    </td>
                    <td className="px-4 py-2.5 text-[10px] font-mono text-slate-400">
                      {t.vehicle_features.length > 0 ? t.vehicle_features.join(', ') : '—'}
                    </td>
                    <td className="px-4 py-2.5">
                      <StatusPill status={t.status} />
                    </td>
                    <td className="px-4 py-2.5 font-mono text-amber-300">
                      {Math.round(t.delay_seconds / 60)}m
                    </td>
                    <td className="px-4 py-2.5 font-mono text-slate-400">v{t.version}</td>
                    <td className="px-4 py-2.5">
                      <StatusPill status={t.data_origin} />
                    </td>
                    <td className="px-4 py-2.5 font-mono text-slate-400 whitespace-nowrap">
                      {new Date(t.updated_at).toLocaleTimeString()}
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        ) : (
          <table className="w-full text-xs text-left">
            <thead className="bg-navy-950 text-slate-400 font-mono uppercase text-[10px]">
              <tr>
                <th className="px-4 py-2.5">Vehicle ID</th>
                <th className="px-4 py-2.5">Label</th>
                <th className="px-4 py-2.5">Seats</th>
                <th className="px-4 py-2.5">WC Bays</th>
                <th className="px-4 py-2.5">Features</th>
                <th className="px-4 py-2.5">Connectivity</th>
                <th className="px-4 py-2.5">Ver</th>
                <th className="px-4 py-2.5">Origin</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-800">
              {filteredVehicles.map((v) => (
                <tr key={v.vehicle_id} className="hover:bg-navy-800/40">
                  <td className="px-4 py-2.5 font-mono text-slate-100">{v.vehicle_id}</td>
                  <td className="px-4 py-2.5 text-slate-300">{v.label}</td>
                  <td className="px-4 py-2.5 font-mono text-slate-100">{v.seat_capacity}</td>
                  <td className="px-4 py-2.5 font-mono text-cyan-300">{v.wheelchair_capacity}</td>
                  <td className="px-4 py-2.5 font-mono text-[10px] text-slate-400">
                    {v.features.length > 0 ? v.features.join(', ') : '—'}
                  </td>
                  <td className="px-4 py-2.5">
                    <StatusPill status={v.connectivity_state} />
                  </td>
                  <td className="px-4 py-2.5 font-mono text-slate-400">v{v.version}</td>
                  <td className="px-4 py-2.5">
                    <StatusPill status={v.data_origin} />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
    </div>
  );
}
