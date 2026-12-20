import { useCallback, useEffect, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { CloudOff, RefreshCw, Send, Trash2, Wifi } from 'lucide-react';
import { api } from '../lib/api';
import {
  applyServerAck,
  clearAckedOutbox,
  enqueueOfflineEvent,
  listOutboxEvents,
  markOutboxInFlight,
  revertOutboxToPending,
  type OutboxEvent,
} from '../lib/outbox';
import type { ActorRole, DisruptionType } from '../lib/types';
import { ErrorBanner, StatusPill } from '../components/StatusPill';

interface Props {
  actorRole: ActorRole;
}

const DEVICE_STORAGE_KEY = 'wintermesh_driver_device_id';
function getProducerId(): string {
  let id = localStorage.getItem(DEVICE_STORAGE_KEY);
  if (!id) {
    id = `driver-web-${Math.random().toString(16).slice(2, 8)}`;
    localStorage.setItem(DEVICE_STORAGE_KEY, id);
  }
  return id;
}

export function DriverConsole({ actorRole }: Props) {
  const qc = useQueryClient();
  const [producerId] = useState<string>(getProducerId);
  const [simulateOffline, setSimulateOffline] = useState(false);
  const [selectedTripId, setSelectedTripId] = useState('');
  const [eventType, setEventType] = useState<DisruptionType>('VEHICLE_DELAYED');
  const [delayMinutes, setDelayMinutes] = useState(15);
  const [newCapacity, setNewCapacity] = useState(12);
  const [reason, setReason] = useState('Heavy snow accumulation on bridge');
  const [outbox, setOutbox] = useState<OutboxEvent[]>([]);
  const [syncing, setSyncing] = useState(false);
  const [syncMessage, setSyncMessage] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const snapshotQ = useQuery({ queryKey: ['snapshot'], queryFn: () => api.snapshot(), refetchInterval: 8000 });
  const trips = snapshotQ.data?.trips ?? [];
  const activeTrip = trips.find((t) => t.trip_id === selectedTripId) ?? trips[0] ?? null;

  const refreshOutbox = useCallback(async () => {
    const rows = await listOutboxEvents();
    setOutbox(rows);
  }, []);

  useEffect(() => {
    refreshOutbox();
  }, [refreshOutbox]);

  const syncNow = useCallback(async () => {
    if (simulateOffline) {
      setSyncMessage('Offline simulation enabled — queued updates stay PENDING in IndexedDB.');
      return;
    }
    const rows = await listOutboxEvents();
    const pending = rows
      .filter((e) => e.sync_status === 'PENDING')
      .sort((a, b) => a.source_sequence - b.source_sequence);
    if (pending.length === 0) {
      setSyncMessage('No PENDING events to synchronize.');
      return;
    }

    setSyncing(true);
    setErrorMsg(null);
    const ids = pending.map((e) => e.event_id);
    await markOutboxInFlight(ids);
    await refreshOutbox();

    try {
      const res = await api.driverSyncBatch(
        { actorId: producerId, role: actorRole === 'OPERATOR' ? 'OPERATOR' : 'DRIVER' },
        producerId,
        pending.map((e) => ({
          event_id: e.event_id,
          idempotency_key: e.idempotency_key,
          producer_id: e.producer_id,
          vehicle_id: e.vehicle_id,
          trip_id: e.trip_id,
          source_sequence: e.source_sequence,
          event_type: e.event_type,
          occurred_at: e.occurred_at,
          delay_seconds: e.delay_seconds,
          new_seat_capacity: e.new_seat_capacity,
          new_wheelchair_capacity: e.new_wheelchair_capacity,
          reason: e.reason,
          is_offline_replay: true,
          data_origin: e.data_origin,
        })),
      );

      for (const item of res.results) {
        await applyServerAck(item.event_id, item.status, item.should_dequeue, item.reason_code);
      }
      setSyncMessage(`Synced ${res.results.length} event(s) with explicit server acknowledgements.`);
      qc.invalidateQueries({ queryKey: ['snapshot'] });
      qc.invalidateQueries({ queryKey: ['metrics'] });
      qc.invalidateQueries({ queryKey: ['audit'] });
    } catch (err) {
      const msg = (err as Error).message || 'Network failure during sync.';
      await revertOutboxToPending(ids, msg);
      setErrorMsg(`Sync failed — events kept PENDING in IndexedDB: ${msg}`);
    } finally {
      setSyncing(false);
      await refreshOutbox();
    }
  }, [actorRole, producerId, qc, refreshOutbox, simulateOffline]);

  // Auto-sync when browser reconnects or offline toggle turns off
  useEffect(() => {
    const onOnline = () => {
      if (!simulateOffline) syncNow();
    };
    window.addEventListener('online', onOnline);
    return () => window.removeEventListener('online', onOnline);
  }, [simulateOffline, syncNow]);

  const handleSubmit = async () => {
    if (!activeTrip) return;
    setErrorMsg(null);
    await enqueueOfflineEvent({
      producer_id: producerId,
      vehicle_id: activeTrip.vehicle_id,
      trip_id: activeTrip.trip_id,
      event_type: eventType,
      delay_seconds: eventType === 'VEHICLE_DELAYED' ? delayMinutes * 60 : 0,
      new_seat_capacity:
        eventType === 'CAPACITY_REDUCED' || eventType === 'VEHICLE_RESTORED' ? newCapacity : null,
      reason,
      data_origin: 'LIVE_REPORTED',
    });
    await refreshOutbox();
    if (!simulateOffline && navigator.onLine) {
      await syncNow();
    } else {
      setSyncMessage('Saved persistently in IndexedDB as PENDING until server acknowledges.');
    }
  };

  const pendingCount = outbox.filter((e) => e.sync_status === 'PENDING' || e.sync_status === 'IN_FLIGHT').length;
  const rejectedCount = outbox.filter((e) => e.sync_status === 'REJECTED_TERMINAL').length;

  return (
    <div className="max-w-xl mx-auto space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold text-slate-50 tracking-tight">Driver Console</h1>
          <p className="text-xs font-mono text-slate-400 mt-0.5">Producer ID: {producerId}</p>
        </div>

        <button
          onClick={() => setSimulateOffline((v) => !v)}
          className={`inline-flex items-center gap-2 px-3 py-2 rounded-md border text-xs font-semibold transition ${
            simulateOffline
              ? 'bg-red-500/15 border-red-500/45 text-red-300'
              : 'bg-emerald-500/12 border-emerald-500/35 text-emerald-300'
          }`}
        >
          {simulateOffline ? <CloudOff className="w-4 h-4" /> : <Wifi className="w-4 h-4" />}
          {simulateOffline ? 'SIMULATED OFFLINE' : 'ONLINE'}
        </button>
      </div>

      {errorMsg && <ErrorBanner message={errorMsg} onDismiss={() => setErrorMsg(null)} />}
      {syncMessage && (
        <div className="rounded-md bg-cyan-500/10 border border-cyan-500/30 px-3.5 py-2.5 text-xs text-cyan-200">
          {syncMessage}
        </div>
      )}

      {/* Assigned Trip Card */}
      <div className="panel p-4 space-y-3">
        <div className="flex items-center justify-between">
          <span className="text-xs uppercase tracking-wider text-slate-400 font-semibold">
            Assigned Trip Update
          </span>
          {activeTrip && <StatusPill status={activeTrip.status} />}
        </div>

        <select
          value={activeTrip?.trip_id ?? ''}
          onChange={(e) => setSelectedTripId(e.target.value)}
          className="input-field font-mono"
        >
          {trips.length === 0 && <option value="">No trips loaded</option>}
          {trips.map((t) => (
            <option key={t.trip_id} value={t.trip_id}>
              {t.trip_id} ({t.vehicle_id}) · {t.reserved_seats}/{t.effective_seat_capacity} seats
            </option>
          ))}
        </select>

        <div className="grid grid-cols-2 gap-2">
          {(['VEHICLE_DELAYED', 'CAPACITY_REDUCED', 'VEHICLE_CANCELLED', 'VEHICLE_RESTORED'] as DisruptionType[]).map(
            (type) => (
              <button
                key={type}
                onClick={() => setEventType(type)}
                className={`px-2.5 py-2 rounded text-[11px] font-mono border transition ${
                  eventType === type
                    ? 'bg-cyan-500/15 border-cyan-400/50 text-cyan-200'
                    : 'bg-navy-950 border-slate-700/60 text-slate-400'
                }`}
              >
                {type.replace('VEHICLE_', '')}
              </button>
            ),
          )}
        </div>

        {eventType === 'VEHICLE_DELAYED' && (
          <div>
            <label className="block text-xs text-slate-400 mb-1">Delay (minutes)</label>
            <input
              type="number"
              min={1}
              max={180}
              value={delayMinutes}
              onChange={(e) => setDelayMinutes(Number(e.target.value))}
              className="input-field font-mono"
            />
          </div>
        )}

        {(eventType === 'CAPACITY_REDUCED' || eventType === 'VEHICLE_RESTORED') && (
          <div>
            <label className="block text-xs text-slate-400 mb-1">Updated Seat Capacity</label>
            <input
              type="number"
              min={0}
              max={activeTrip?.max_seat_capacity ?? 60}
              value={newCapacity}
              onChange={(e) => setNewCapacity(Number(e.target.value))}
              className="input-field font-mono"
            />
          </div>
        )}

        <input
          type="text"
          value={reason}
          onChange={(e) => setReason(e.target.value)}
          placeholder="Field status reason…"
          className="input-field"
        />

        <button className="btn-primary w-full" disabled={!activeTrip} onClick={handleSubmit}>
          <Send className="w-4 h-4" />
          {simulateOffline ? 'Queue Offline Update (IndexedDB)' : 'Submit Live Update'}
        </button>
      </div>

      {/* Persistent IndexedDB Outbox */}
      <div className="panel">
        <div className="panel-header">
          <div>
            <h2 className="text-sm font-semibold text-slate-100">Persistent Offline Outbox</h2>
            <p className="text-[11px] text-slate-400">
              {pendingCount} pending · {rejectedCount} rejected for review
            </p>
          </div>
          <div className="flex items-center gap-1.5">
            <button className="btn-ghost text-xs py-1.5 px-2.5" disabled={syncing} onClick={syncNow}>
              <RefreshCw className={`w-3.5 h-3.5 ${syncing ? 'animate-spin' : ''}`} />
              Sync
            </button>
            <button
              className="btn-ghost text-xs py-1.5 px-2"
              title="Clear acknowledged events"
              onClick={async () => {
                await clearAckedOutbox();
                await refreshOutbox();
              }}
            >
              <Trash2 className="w-3.5 h-3.5" />
            </button>
          </div>
        </div>

        <div className="divide-y divide-slate-800 max-h-[380px] overflow-y-auto">
          {outbox.length === 0 ? (
            <div className="p-4 text-center text-xs text-slate-500">
              Outbox empty. Toggle <strong>SIMULATED OFFLINE</strong> to test persistent queueing across page reloads.
            </div>
          ) : (
            outbox.map((ev) => (
              <div key={ev.event_id} className="p-3.5 text-xs space-y-1">
                <div className="flex items-center justify-between gap-2">
                  <span className="font-mono text-slate-100">
                    #{ev.source_sequence} · {ev.trip_id} · {ev.event_type}
                  </span>
                  <StatusPill status={ev.sync_status} />
                </div>
                <div className="text-slate-400 flex flex-wrap justify-between gap-2">
                  <span className="font-mono text-[10px]">{ev.idempotency_key}</span>
                  <span>{ev.server_status ? `server: ${ev.server_status}` : `attempts: ${ev.attempt_count}`}</span>
                </div>
                {ev.reason_code && (
                  <div className="text-amber-300 font-mono text-[10px]">
                    reason: {ev.reason_code}
                  </div>
                )}
              </div>
            ))
          )}
        </div>
      </div>
    </div>
  );
}
