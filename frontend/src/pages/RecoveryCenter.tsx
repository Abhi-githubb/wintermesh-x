import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { CheckCircle2, GitPullRequest, Play, XCircle } from 'lucide-react';
import { api, ApiError } from '../lib/api';
import type { ActorRole, DataOrigin, DisruptionType, PlanCommitSummary, RecoveryPlan } from '../lib/types';
import { ErrorBanner, StatusPill } from '../components/StatusPill';

interface Props {
  actorRole: ActorRole;
}

export function RecoveryCenter({ actorRole }: Props) {
  const qc = useQueryClient();
  const [selectedTripId, setSelectedTripId] = useState('');
  const [eventType, setEventType] = useState<DisruptionType>('VEHICLE_CANCELLED');
  const [delayMinutes, setDelayMinutes] = useState(30);
  const [newSeats, setNewSeats] = useState(8);
  const [reason, setReason] = useState('Severe winter icing on corridor');
  const [dataOrigin, setDataOrigin] = useState<DataOrigin>('SIMULATED');
  const [selectedPlanId, setSelectedPlanId] = useState<string | null>(null);
  const [operatorNote, setOperatorNote] = useState('Reviewed seat capacities and accessibility constraints.');
  const [lastCommitResult, setLastCommitResult] = useState<PlanCommitSummary | null>(null);
  const [uiError, setUiError] = useState<{ code?: string; message: string } | null>(null);

  const auth = { actorId: 'ops-recovery-ui', role: actorRole };

  const snapshotQ = useQuery({ queryKey: ['snapshot'], queryFn: () => api.snapshot(), refetchInterval: 5000 });
  const plansQ = useQuery({ queryKey: ['plans'], queryFn: api.plans, refetchInterval: 5000 });

  const trips = snapshotQ.data?.trips ?? [];
  const activeTrip = trips.find((t) => t.trip_id === selectedTripId) ?? trips[0] ?? null;
  const plans = plansQ.data?.plans ?? [];
  const activePlan: RecoveryPlan | null =
    plans.find((p) => p.plan_id === selectedPlanId) ?? plans[0] ?? null;

  const invalidateAll = () => {
    qc.invalidateQueries({ queryKey: ['snapshot'] });
    qc.invalidateQueries({ queryKey: ['plans'] });
    qc.invalidateQueries({ queryKey: ['metrics'] });
    qc.invalidateQueries({ queryKey: ['audit'] });
  };

  const disruptMut = useMutation({
    mutationFn: () => {
      if (!activeTrip) throw new Error('Select a trip first.');
      const nextSeq = (activeTrip.last_event_sequence || 0) + 1;
      return api.reportDisruption(auth, {
        event_type: eventType,
        trip_id: activeTrip.trip_id,
        vehicle_id: activeTrip.vehicle_id,
        source_sequence: nextSeq,
        delay_seconds: eventType === 'VEHICLE_DELAYED' ? delayMinutes * 60 : 0,
        new_seat_capacity:
          eventType === 'CAPACITY_REDUCED' || eventType === 'VEHICLE_RESTORED' ? newSeats : null,
        reason,
        data_origin: dataOrigin,
        auto_replan: true,
      });
    },
    onSuccess: (res) => {
      setUiError(null);
      setLastCommitResult(null);
      if (res.recovery_plan) setSelectedPlanId(res.recovery_plan.plan_id);
      invalidateAll();
    },
    onError: (err: Error) => {
      const ae = err as ApiError;
      setUiError({ code: ae.code, message: ae.message });
    },
  });

  const replanMut = useMutation({
    mutationFn: () => {
      if (!activeTrip) throw new Error('Select a trip first.');
      return api.triggerReplan(auth, activeTrip.trip_id);
    },
    onSuccess: (plan) => {
      setUiError(null);
      setSelectedPlanId(plan.plan_id);
      invalidateAll();
    },
    onError: (err: Error) => {
      const ae = err as ApiError;
      setUiError({ code: ae.code, message: ae.message });
    },
  });

  const commitMut = useMutation({
    mutationFn: (planId: string) => api.commitPlan(auth, planId, operatorNote),
    onSuccess: (summary) => {
      setLastCommitResult(summary);
      setUiError(
        summary.error_message
          ? { code: summary.error_code ?? summary.status, message: summary.error_message }
          : null,
      );
      invalidateAll();
    },
    onError: (err: Error) => {
      const ae = err as ApiError;
      setUiError({ code: ae.code, message: ae.message });
    },
  });

  const rejectMut = useMutation({
    mutationFn: (planId: string) =>
      api.rejectPlan(auth, planId, operatorNote || 'Rejected by operator during review.'),
    onSuccess: () => {
      setUiError(null);
      invalidateAll();
    },
    onError: (err: Error) => {
      const ae = err as ApiError;
      setUiError({ code: ae.code, message: ae.message });
    },
  });

  return (
    <div className="space-y-5">
      <div>
        <h1 className="text-xl font-semibold text-slate-50 tracking-tight">Recovery Center</h1>
        <p className="text-sm text-slate-400 mt-0.5">
          Report disruptions, inspect proposed reassignment recommendations, and explicitly approve atomic commits.
        </p>
      </div>

      {uiError && (
        <ErrorBanner
          code={uiError.code}
          message={uiError.message}
          onDismiss={() => setUiError(null)}
        />
      )}

      {lastCommitResult && (
        <div
          className={`rounded-md border px-4 py-3 text-sm flex flex-wrap items-center justify-between gap-2 ${
            lastCommitResult.status === 'COMMITTED'
              ? 'bg-emerald-500/10 border-emerald-500/35 text-emerald-200'
              : 'bg-amber-500/10 border-amber-500/35 text-amber-200'
          }`}
        >
          <div>
            <strong>{lastCommitResult.status}</strong> — {lastCommitResult.committed_booking_ids.length} committed,{' '}
            {lastCommitResult.pending_booking_ids.length} pending across {lastCommitResult.total_chunks} chunk(s)
            {!lastCommitResult.is_globally_atomic && ' (multi-chunk commit is NOT claimed globally atomic)'}.
          </div>
          <StatusPill status={lastCommitResult.status} />
        </div>
      )}

      <div className="grid grid-cols-1 xl:grid-cols-3 gap-4">
        {/* Disruption Form */}
        <div className="panel">
          <div className="panel-header">
            <h2 className="text-sm font-semibold text-slate-100">Report Disruption / Event</h2>
            <StatusPill status={dataOrigin} />
          </div>
          <div className="p-4 space-y-3">
            <div>
              <label className="block text-xs text-slate-400 mb-1">Target Trip</label>
              <select
                value={activeTrip?.trip_id ?? ''}
                onChange={(e) => setSelectedTripId(e.target.value)}
                className="input-field font-mono"
              >
                {trips.length === 0 && <option value="">No trips loaded</option>}
                {trips.map((t) => (
                  <option key={t.trip_id} value={t.trip_id}>
                    {t.trip_id} · {t.vehicle_id} · {t.status} ({t.reserved_seats}/{t.effective_seat_capacity})
                  </option>
                ))}
              </select>
            </div>

            <div>
              <label className="block text-xs text-slate-400 mb-1">Disruption Type</label>
              <select
                value={eventType}
                onChange={(e) => setEventType(e.target.value as DisruptionType)}
                className="input-field"
              >
                <option value="VEHICLE_CANCELLED">VEHICLE_CANCELLED (cancel trip)</option>
                <option value="VEHICLE_DELAYED">VEHICLE_DELAYED (add delay)</option>
                <option value="CAPACITY_REDUCED">CAPACITY_REDUCED (lower seats)</option>
                <option value="VEHICLE_RESTORED">VEHICLE_RESTORED (restore trip)</option>
              </select>
            </div>

            {eventType === 'VEHICLE_DELAYED' && (
              <div>
                <label className="block text-xs text-slate-400 mb-1">Delay (minutes)</label>
                <input
                  type="number"
                  min={1}
                  max={240}
                  value={delayMinutes}
                  onChange={(e) => setDelayMinutes(Number(e.target.value))}
                  className="input-field font-mono"
                />
              </div>
            )}

            {(eventType === 'CAPACITY_REDUCED' || eventType === 'VEHICLE_RESTORED') && (
              <div>
                <label className="block text-xs text-slate-400 mb-1">New Seat Capacity</label>
                <input
                  type="number"
                  min={0}
                  max={activeTrip?.max_seat_capacity ?? 60}
                  value={newSeats}
                  onChange={(e) => setNewSeats(Number(e.target.value))}
                  className="input-field font-mono"
                />
              </div>
            )}

            <div>
              <label className="block text-xs text-slate-400 mb-1">Data Origin</label>
              <select
                value={dataOrigin}
                onChange={(e) => setDataOrigin(e.target.value as DataOrigin)}
                className="input-field font-mono"
              >
                <option value="SIMULATED">SIMULATED (demo test)</option>
                <option value="LIVE_REPORTED">LIVE_REPORTED (field event)</option>
              </select>
            </div>

            <div>
              <label className="block text-xs text-slate-400 mb-1">Reason / Operator Note</label>
              <input
                type="text"
                value={reason}
                onChange={(e) => setReason(e.target.value)}
                className="input-field"
              />
            </div>

            <div className="flex flex-col sm:flex-row gap-2 pt-1">
              <button
                className="btn-danger flex-1"
                disabled={!activeTrip || disruptMut.isPending}
                onClick={() => disruptMut.mutate()}
              >
                <Play className="w-4 h-4" />
                {disruptMut.isPending ? 'Processing…' : 'Trigger & Auto-Plan'}
              </button>
              <button
                className="btn-ghost"
                disabled={!activeTrip || replanMut.isPending}
                onClick={() => replanMut.mutate()}
              >
                <GitPullRequest className="w-4 h-4" />
                Replan
              </button>
            </div>
          </div>
        </div>

        {/* Recovery Plans List & Preview */}
        <div className="panel xl:col-span-2 flex flex-col">
          <div className="panel-header">
            <h2 className="text-sm font-semibold text-slate-100">
              Recovery Plan Preview vs. Committed Reservations
            </h2>
            <span className="text-xs font-mono text-slate-400">{plans.length} plan(s)</span>
          </div>

          <div className="p-4 space-y-4">
            {/* Plan Selector Strip */}
            <div className="flex gap-2 overflow-x-auto pb-1">
              {plans.length === 0 && (
                <div className="text-sm text-slate-400">
                  No recovery plans generated yet. Trigger a disruption to create a <code className="font-mono">PROPOSED</code> plan.
                </div>
              )}
              {plans.map((p) => (
                <button
                  key={p.plan_id}
                  onClick={() => setSelectedPlanId(p.plan_id)}
                  className={`shrink-0 text-left rounded-md border px-3 py-2 text-xs transition ${
                    activePlan?.plan_id === p.plan_id
                      ? 'bg-cyan-500/12 border-cyan-400/50 text-slate-100'
                      : 'bg-navy-950 border-slate-700/60 text-slate-400 hover:border-slate-500'
                  }`}
                >
                  <div className="font-mono font-medium">{p.plan_id}</div>
                  <div className="mt-1 flex items-center gap-2">
                    <StatusPill status={p.status} />
                    <span className="font-mono">{p.proposals.length} moved</span>
                  </div>
                </button>
              ))}
            </div>

            {activePlan && (
              <>
                <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 text-xs">
                  <div className="bg-navy-950 rounded border border-slate-700/50 p-2.5">
                    <div className="text-slate-400">Status</div>
                    <div className="mt-1">
                      <StatusPill status={activePlan.status} />
                    </div>
                  </div>
                  <div className="bg-navy-950 rounded border border-slate-700/50 p-2.5">
                    <div className="text-slate-400">Affected / Recovered</div>
                    <div className="mt-1 font-mono text-slate-100">
                      {activePlan.affected_passenger_count} bk. /{' '}
                      <span className="text-emerald-300">
                        {activePlan.proposals.reduce((s, p) => s + p.party_size, 0)} pax
                      </span>{' '}
                      <span className="text-slate-500">({activePlan.proposals.length} bk.)</span>
                    </div>
                  </div>
                  <div className="bg-navy-950 rounded border border-slate-700/50 p-2.5">
                    <div className="text-slate-400">Unassigned / Delay</div>
                    <div className="mt-1 font-mono text-slate-100">
                      {activePlan.unassigned.length} bk. / {activePlan.total_delay_minutes.toFixed(1)}m
                    </div>
                  </div>
                  <div className="bg-navy-950 rounded border border-slate-700/50 p-2.5">
                    <div className="text-slate-400">Solver Runtime</div>
                    <div className="mt-1 font-mono text-cyan-300 truncate" title={activePlan.optimization_method}>
                      {activePlan.execution_time_ms <= 0
                        ? '< 0.01 ms'
                        : activePlan.execution_time_ms < 1
                          ? `${activePlan.execution_time_ms.toFixed(2)} ms`
                          : `${activePlan.execution_time_ms.toFixed(1)} ms`}{' '}
                      · {activePlan.is_globally_optimal ? 'EXACT' : 'TIER/HEUR'}
                    </div>
                  </div>
                </div>

                {/* Operator Approval Controls */}
                <div className="bg-navy-950 border border-slate-700/50 rounded-md p-3 flex flex-col sm:flex-row gap-2 items-stretch sm:items-center">
                  <input
                    type="text"
                    value={operatorNote}
                    onChange={(e) => setOperatorNote(e.target.value)}
                    placeholder="Operator review note…"
                    className="input-field flex-1"
                  />
                  <button
                    className="btn-emerald"
                    disabled={
                      commitMut.isPending ||
                      !['PROPOSED', 'PARTIALLY_COMMITTED', 'CONFLICT_REQUIRES_OPERATOR'].includes(activePlan.status)
                    }
                    onClick={() => commitMut.mutate(activePlan.plan_id)}
                  >
                    <CheckCircle2 className="w-4 h-4" />
                    {activePlan.status === 'PARTIALLY_COMMITTED'
                      ? 'Resume Commit'
                      : activePlan.status === 'COMMITTED'
                        ? 'Committed'
                        : 'Approve & Commit'}
                  </button>
                  <button
                    className="btn-ghost"
                    disabled={
                      rejectMut.isPending ||
                      ['COMMITTED', 'PARTIALLY_COMMITTED', 'REJECTED'].includes(activePlan.status)
                    }
                    onClick={() => rejectMut.mutate(activePlan.plan_id)}
                  >
                    <XCircle className="w-4 h-4" />
                    Reject
                  </button>
                </div>

                {/* Proposed Assignments Table */}
                <div className="overflow-x-auto border border-slate-700/40 rounded-md">
                  <table className="w-full text-xs text-left">
                    <thead className="bg-navy-950 text-slate-400 font-mono uppercase text-[10px]">
                      <tr>
                        <th className="px-3 py-2">Booking</th>
                        <th className="px-3 py-2">From → To Trip</th>
                        <th className="px-3 py-2">OD Span</th>
                        <th className="px-3 py-2">Party / WC</th>
                        <th className="px-3 py-2">Wait</th>
                        <th className="px-3 py-2">Reason</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-800">
                      {activePlan.proposals.length === 0 ? (
                        <tr>
                          <td colSpan={6} className="px-3 py-4 text-center text-slate-500">
                            No reassignment proposals in this plan.
                          </td>
                        </tr>
                      ) : (
                        activePlan.proposals.map((p) => (
                          <tr key={p.booking_id} className="hover:bg-navy-800/40">
                            <td className="px-3 py-2 font-mono text-slate-100">{p.booking_id}</td>
                            <td className="px-3 py-2 font-mono">
                              <span className="text-red-300">{p.from_trip_id ?? 'UNASSIGNED'}</span>
                              <span className="text-slate-500 mx-1">→</span>
                              <span className="text-emerald-300">{p.to_trip_id}</span>
                            </td>
                            <td className="px-3 py-2 font-mono text-slate-300">
                              {p.origin_stop_id} → {p.destination_stop_id}
                            </td>
                            <td className="px-3 py-2 font-mono text-slate-300">
                              {p.party_size} / {p.wheelchair_count}
                            </td>
                            <td className="px-3 py-2 font-mono text-amber-300">
                              {p.wait_minutes.toFixed(1)}m
                            </td>
                            <td className="px-3 py-2 font-mono text-[11px] text-slate-300">
                              {p.reason_code}
                            </td>
                          </tr>
                        ))
                      )}
                    </tbody>
                  </table>
                </div>

                {/* Unassigned Escalations */}
                {activePlan.unassigned.length > 0 && (
                  <div className="border border-red-500/30 bg-red-500/5 rounded-md p-3">
                    <div className="text-xs font-semibold text-red-300 mb-2">
                      Unassigned Passengers Requiring Operator Escalation ({activePlan.unassigned.length})
                    </div>
                    <div className="space-y-1.5 text-xs">
                      {activePlan.unassigned.map((u) => (
                        <div key={u.booking_id} className="flex flex-wrap items-center justify-between gap-2">
                          <span className="font-mono text-slate-100">{u.booking_id}</span>
                          <span className="font-mono text-red-300">{u.reason_code}</span>
                          <span className="text-slate-400">{u.detail}</span>
                        </div>
                      ))}
                    </div>
                  </div>
                )}
              </>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
