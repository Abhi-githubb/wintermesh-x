import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { ShieldCheck } from 'lucide-react';
import { api } from '../lib/api';
import { ErrorBanner, StatusPill } from '../components/StatusPill';

export function PassengerPortal() {
  const [selectedRef, setSelectedRef] = useState('');
  const q = useQuery({
    queryKey: ['demo-passengers'],
    queryFn: api.demoPassengers,
    refetchInterval: 5000,
  });

  const items = q.data?.items ?? [];
  const active =
    items.find((i) => i.booking.booking_id === selectedRef) ?? items[0] ?? null;

  return (
    <div className="space-y-5 max-w-3xl mx-auto">
      <div>
        <div className="flex items-center gap-2.5">
          <h1 className="text-xl font-semibold text-slate-50 tracking-tight">Passenger Portal</h1>
          <StatusPill status="SIMULATED" />
        </div>
        <p className="text-sm text-slate-400 mt-0.5">
          Displays synthetic <code className="font-mono">SIMULATED</code> demo identities only.
          Real <code className="font-mono">LIVE_REPORTED</code> passenger records are never exposed publicly.
        </p>
      </div>

      <div className="rounded-md bg-cyan-500/8 border border-cyan-500/25 px-3.5 py-2.5 text-xs text-cyan-200 flex items-center gap-2">
        <ShieldCheck className="w-4 h-4 shrink-0" />
        <span>
          Backend enforces <code className="font-mono">data_origin == SIMULATED</code> on{' '}
          <code className="font-mono">/v1/passenger/demo-bookings</code>.
        </span>
      </div>

      {q.isError && <ErrorBanner message={(q.error as Error).message} />}

      {items.length === 0 ? (
        <div className="panel p-6 text-center text-sm text-slate-400">
          No synthetic demo passenger bookings loaded. Seed the network in the Operations Center first.
        </div>
      ) : (
        <div className="panel p-5 space-y-4">
          <div>
            <label className="block text-xs text-slate-400 mb-1">Select Synthetic Demo Identity</label>
            <select
              value={active?.booking.booking_id ?? ''}
              onChange={(e) => setSelectedRef(e.target.value)}
              className="input-field font-mono"
            >
              {items.map((item) => (
                <option key={item.booking.booking_id} value={item.booking.booking_id}>
                  {item.booking.passenger_ref} ({item.booking.booking_id}) · {item.booking.allocation_status}
                </option>
              ))}
            </select>
          </div>

          {active && (
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 text-sm">
              <InfoBox label="Journey Corridor">
                <span className="font-mono text-slate-100">
                  {active.booking.origin_stop_id} → {active.booking.destination_stop_id}
                </span>
              </InfoBox>
              <InfoBox label="Journey Status">
                <StatusPill status={active.booking.allocation_status} />
              </InfoBox>
              <InfoBox label="Current Assigned Trip">
                <span className="font-mono text-cyan-300">
                  {active.booking.current_trip_id ?? 'WAITLISTED / UNASSIGNED'}
                </span>
              </InfoBox>
              <InfoBox label="Reassigned From">
                <span className="font-mono text-amber-300">
                  {active.reassigned_from_trip_id ?? '— (Original Trip)'}
                </span>
              </InfoBox>
              <InfoBox label="Estimated Departure">
                <span className="font-mono text-slate-100">
                  {active.effective_departure
                    ? new Date(active.effective_departure).toLocaleString()
                    : 'Awaiting alternative'}
                </span>
              </InfoBox>
              <InfoBox label="Estimated Delay">
                <span className="font-mono text-amber-300">
                  {active.estimated_delay_minutes.toFixed(1)} min
                </span>
              </InfoBox>
              <InfoBox label="Priority / Party / Wheelchair">
                <span className="font-mono text-slate-200">
                  {active.booking.priority_tier} · {active.booking.party_size} pax · {active.booking.wheelchair_count} WC
                </span>
              </InfoBox>
              <InfoBox label="Last Updated">
                <span className="font-mono text-slate-300">
                  {new Date(active.booking.updated_at).toLocaleTimeString()}
                </span>
              </InfoBox>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function InfoBox({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="bg-navy-950 border border-slate-700/50 rounded-md p-3">
      <div className="text-[11px] text-slate-400 mb-1">{label}</div>
      <div>{children}</div>
    </div>
  );
}
