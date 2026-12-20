import { useEffect, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { api } from '../lib/api';
import { listOutboxEvents } from '../lib/outbox';
import { ErrorBanner, StatusPill } from '../components/StatusPill';

export function AuditAndHealth() {
  const [originFilter, setOriginFilter] = useState<'ALL' | 'SIMULATED' | 'LIVE_REPORTED'>('ALL');
  const [pendingOutbox, setPendingOutbox] = useState(0);
  const [rejectedOutbox, setRejectedOutbox] = useState(0);

  const healthQ = useQuery({ queryKey: ['health'], queryFn: api.health, refetchInterval: 5000 });
  const auditQ = useQuery({
    queryKey: ['audit', originFilter],
    queryFn: () => api.audit(100, originFilter === 'ALL' ? undefined : originFilter),
    refetchInterval: 5000,
  });

  useEffect(() => {
    listOutboxEvents()
      .then((rows) => {
        setPendingOutbox(rows.filter((r) => r.sync_status === 'PENDING' || r.sync_status === 'IN_FLIGHT').length);
        setRejectedOutbox(rows.filter((r) => r.sync_status === 'REJECTED_TERMINAL').length);
      })
      .catch(() => {});
  }, []);

  const records = auditQ.data?.records ?? [];

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-end justify-between gap-4">
        <div>
          <h1 className="text-xl font-semibold text-slate-50 tracking-tight">Audit & System Health</h1>
          <p className="text-sm text-slate-400 mt-0.5">
            Immutable append-only history of disruptions, recovery plans, transaction outcomes, stale rejections, and conflicts.
          </p>
        </div>

        <select
          value={originFilter}
          onChange={(e) => setOriginFilter(e.target.value as 'ALL' | 'SIMULATED' | 'LIVE_REPORTED')}
          className="input-field w-44 font-mono"
        >
          <option value="ALL">ALL ORIGINS</option>
          <option value="SIMULATED">SIMULATED</option>
          <option value="LIVE_REPORTED">LIVE_REPORTED</option>
        </select>
      </div>

      {(healthQ.isError || auditQ.isError) && (
        <ErrorBanner
          message={
            (healthQ.error as Error | null)?.message ??
            (auditQ.error as Error | null)?.message ??
            'Backend health check failed.'
          }
        />
      )}

      <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
        <div className="panel p-3.5">
          <div className="text-[11px] text-slate-400">Backend Connectivity</div>
          <div className="mt-1">
            <StatusPill status={healthQ.isSuccess ? 'OK' : 'OFFLINE'} />
          </div>
        </div>
        <div className="panel p-3.5">
          <div className="text-[11px] text-slate-400">Environment / Version</div>
          <div className="mt-1 font-mono text-sm text-slate-100">
            {healthQ.data ? `${healthQ.data.environment} · v${healthQ.data.version}` : '—'}
          </div>
        </div>
        <div className="panel p-3.5">
          <div className="text-[11px] text-slate-400">Local Driver Outbox Pending</div>
          <div className="mt-1 font-mono text-lg text-amber-300">{pendingOutbox}</div>
        </div>
        <div className="panel p-3.5">
          <div className="text-[11px] text-slate-400">Local Rejected For Review</div>
          <div className="mt-1 font-mono text-lg text-red-300">{rejectedOutbox}</div>
        </div>
      </div>

      <div className="panel overflow-x-auto">
        <div className="panel-header">
          <h2 className="text-sm font-semibold text-slate-100">Append-Only Event Timeline</h2>
          <span className="text-xs font-mono text-slate-400">{records.length} event(s)</span>
        </div>
        <table className="w-full text-xs text-left">
          <thead className="bg-navy-950 text-slate-400 font-mono uppercase text-[10px]">
            <tr>
              <th className="px-4 py-2.5">Timestamp</th>
              <th className="px-4 py-2.5">Action</th>
              <th className="px-4 py-2.5">Entity</th>
              <th className="px-4 py-2.5">Summary</th>
              <th className="px-4 py-2.5">Actor</th>
              <th className="px-4 py-2.5">Origin</th>
              <th className="px-4 py-2.5">Event ID</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-800">
            {records.length === 0 ? (
              <tr>
                <td colSpan={7} className="px-4 py-6 text-center text-slate-500">
                  No audit events recorded yet.
                </td>
              </tr>
            ) : (
              records.map((r) => (
                <tr key={r.audit_id} className="hover:bg-navy-800/40">
                  <td className="px-4 py-2.5 font-mono text-slate-400 whitespace-nowrap">
                    {new Date(r.recorded_at).toLocaleTimeString()}
                  </td>
                  <td className="px-4 py-2.5 font-mono text-cyan-300 whitespace-nowrap">
                    {r.action}
                  </td>
                  <td className="px-4 py-2.5 font-mono text-slate-300 whitespace-nowrap">
                    {r.entity_type}:{r.entity_id}
                  </td>
                  <td className="px-4 py-2.5 text-slate-200 max-w-md">{r.summary}</td>
                  <td className="px-4 py-2.5 font-mono text-slate-400 whitespace-nowrap">
                    {r.actor_id} ({r.actor_role})
                  </td>
                  <td className="px-4 py-2.5">
                    <StatusPill status={r.data_origin} />
                  </td>
                  <td className="px-4 py-2.5 font-mono text-[10px] text-slate-500 whitespace-nowrap">
                    {r.audit_id}
                  </td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
}
