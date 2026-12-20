export function StatusPill({ status }: { status: string }) {
  const s = status.toUpperCase();
  let cls = 'bg-slate-700/40 text-slate-300 border-slate-600/50';
  if (['SCHEDULED', 'COMMITTED', 'CONFIRMED', 'ACKED', 'APPLIED', 'ONLINE', 'OK'].includes(s)) {
    cls = 'bg-emerald-500/12 text-emerald-300 border-emerald-500/35';
  } else if (['DELAYED', 'PROPOSED', 'PENDING', 'PARTIALLY_COMMITTED', 'DEGRADED', 'DUPLICATE_IGNORED', 'IN_FLIGHT'].includes(s)) {
    cls = 'bg-amber-500/12 text-amber-300 border-amber-500/35';
  } else if (['CANCELLED', 'OUT_OF_SERVICE', 'REJECTED', 'REJECTED_TERMINAL', 'REJECTED_STALE', 'CONFLICT_REQUIRES_OPERATOR', 'UNASSIGNED', 'OFFLINE'].includes(s)) {
    cls = 'bg-red-500/12 text-red-300 border-red-500/35';
  } else if (['RESTORED', 'SIMULATED'].includes(s)) {
    cls = 'bg-cyan-500/12 text-cyan-300 border-cyan-500/35';
  } else if (['LIVE_REPORTED'].includes(s)) {
    cls = 'bg-sky-500/12 text-sky-300 border-sky-500/35';
  }
  return (
    <span className={`inline-flex items-center px-2 py-0.5 rounded border text-[11px] font-mono font-medium whitespace-nowrap ${cls}`}>
      {status}
    </span>
  );
}

export function ErrorBanner({ message, code, onDismiss }: { message: string; code?: string; onDismiss?: () => void }) {
  return (
    <div className="rounded-md bg-red-500/10 border border-red-500/35 px-4 py-3 text-sm text-red-200 flex items-start justify-between gap-3">
      <div>
        {code && <span className="font-mono text-xs text-red-300 mr-2">[{code}]</span>}
        <span>{message}</span>
      </div>
      {onDismiss && (
        <button onClick={onDismiss} className="text-xs text-red-300 hover:text-white shrink-0">
          Dismiss
        </button>
      )}
    </div>
  );
}
