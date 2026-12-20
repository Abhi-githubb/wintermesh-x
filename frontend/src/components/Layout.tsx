import type { ReactNode } from 'react';
import { NavLink } from 'react-router-dom';
import {
  Activity,
  BarChart3,
  Bus,
  FileClock,
  GitPullRequest,
  LogOut,
  Menu,
  ShieldAlert,
  Smartphone,
  Users,
  X,
} from 'lucide-react';
import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { api, ENABLE_LOCAL_DEV_AUTH } from '../lib/api';
import { signOutCognito } from '../lib/auth';
import type { ActorRole } from '../lib/types';

interface LayoutProps {
  children: ReactNode;
  actorRole: ActorRole;
  onChangeRole: (role: ActorRole) => void;
  lastRefresh?: string | null;
  sessionEmail?: string;
}

const NAV_ITEMS = [
  { to: '/', label: 'Operations Center', icon: Activity },
  { to: '/recovery', label: 'Recovery Center', icon: GitPullRequest },
  { to: '/fleet', label: 'Fleet Management', icon: Bus },
  { to: '/driver', label: 'Driver Console', icon: Smartphone },
  { to: '/passenger', label: 'Passenger Portal', icon: Users },
  { to: '/benchmarks', label: 'Benchmark Lab', icon: BarChart3 },
  { to: '/audit', label: 'Audit & Health', icon: FileClock },
];

export function Layout({ children, actorRole, onChangeRole, lastRefresh, sessionEmail }: LayoutProps) {
  const [mobileOpen, setMobileOpen] = useState(false);
  const healthQuery = useQuery({
    queryKey: ['health'],
    queryFn: api.health,
    refetchInterval: 10000,
    retry: 1,
  });

  const isOnline = healthQuery.isSuccess;

  return (
    <div className="min-h-screen flex bg-navy-950 text-slate-100">
      {/* Mobile overlay */}
      {mobileOpen && (
        <div
          className="fixed inset-0 z-40 bg-black/60 lg:hidden"
          onClick={() => setMobileOpen(false)}
        />
      )}

      {/* Sidebar */}
      <aside
        className={`fixed lg:static inset-y-0 left-0 z-50 w-64 shrink-0 bg-navy-900 border-r border-slate-700/40 flex flex-col transition-transform ${
          mobileOpen ? 'translate-x-0' : '-translate-x-full lg:translate-x-0'
        }`}
      >
        <div className="h-16 px-4 flex items-center justify-between border-b border-slate-700/40">
          <div className="flex items-center gap-2.5">
            <div className="w-8 h-8 rounded bg-cyan-500/15 border border-cyan-400/40 flex items-center justify-center text-cyan-300 font-mono font-bold text-sm">
              W
            </div>
            <div>
              <div className="text-sm font-semibold tracking-tight text-slate-50 leading-tight">
                WinterMesh X
              </div>
              <div className="text-[11px] text-slate-400 leading-tight">Team Forsaken · 2026</div>
            </div>
          </div>
          <button
            className="lg:hidden text-slate-400 hover:text-slate-100"
            onClick={() => setMobileOpen(false)}
            aria-label="Close navigation"
          >
            <X className="w-5 h-5" />
          </button>
        </div>

        <nav className="flex-1 p-3 space-y-1 overflow-y-auto">
          {NAV_ITEMS.map(({ to, label, icon: Icon }) => (
            <NavLink
              key={to}
              to={to}
              end={to === '/'}
              onClick={() => setMobileOpen(false)}
              className={({ isActive }) =>
                `flex items-center gap-2.5 px-3 py-2.5 rounded-md text-sm font-medium transition ${
                  isActive
                    ? 'bg-cyan-500/12 text-cyan-300 border border-cyan-400/30'
                    : 'text-slate-400 hover:text-slate-100 hover:bg-navy-800 border border-transparent'
                }`
              }
            >
              <Icon className="w-4 h-4 shrink-0" />
              <span>{label}</span>
            </NavLink>
          ))}
        </nav>

        <div className="p-3 border-t border-slate-700/40 space-y-2 text-xs">
          <div className="flex items-center gap-2 text-amber-300/90 bg-amber-500/10 border border-amber-500/25 rounded px-2.5 py-2">
            <ShieldAlert className="w-4 h-4 shrink-0" />
            <span className="leading-snug">
              Planning recommendations only. Operator approval required.
            </span>
          </div>
          {ENABLE_LOCAL_DEV_AUTH ? (
            <div className="pt-1">
              <label className="block text-[10px] uppercase tracking-wider text-slate-500 mb-1">
                Local Dev Role
              </label>
              <select
                value={actorRole}
                onChange={(e) => onChangeRole(e.target.value as ActorRole)}
                className="w-full rounded bg-navy-950 border border-slate-700/70 px-2 py-1.5 text-xs text-slate-200 font-mono"
              >
                <option value="OPERATOR">OPERATOR</option>
                <option value="DRIVER">DRIVER</option>
                <option value="ADMIN">ADMIN</option>
              </select>
            </div>
          ) : (
            <div className="pt-1 space-y-1.5">
              <div className="text-[11px] font-mono text-slate-300 truncate">
                {sessionEmail ?? actorRole}
              </div>
              <button
                onClick={signOutCognito}
                className="btn-ghost w-full text-xs py-1.5"
              >
                <LogOut className="w-3.5 h-3.5" />
                Sign out
              </button>
            </div>
          )}
        </div>
      </aside>

      {/* Main Content */}
      <div className="flex-1 flex flex-col min-w-0">
        <header className="h-14 px-4 lg:px-6 bg-navy-900/90 backdrop-blur border-b border-slate-700/40 flex items-center justify-between gap-4 sticky top-0 z-30">
          <div className="flex items-center gap-3">
            <button
              className="lg:hidden text-slate-300 hover:text-white"
              onClick={() => setMobileOpen(true)}
              aria-label="Open navigation"
            >
              <Menu className="w-5 h-5" />
            </button>
            <div className="flex items-center gap-2">
              <span
                className={`w-2 h-2 rounded-full ${
                  isOnline ? 'bg-emerald-400' : 'bg-red-500'
                }`}
              />
              <span className="text-xs font-mono text-slate-300">
                {isOnline
                  ? `API ONLINE (${healthQuery.data?.environment.toUpperCase()})`
                  : 'API UNREACHABLE'}
              </span>
            </div>
          </div>

          <div className="flex items-center gap-3 text-xs font-mono text-slate-400">
            <span className="hidden sm:inline px-2 py-0.5 rounded bg-navy-800 border border-slate-700/60 text-cyan-300">
              {ENABLE_LOCAL_DEV_AUTH ? 'LOCAL DEV AUTH' : `COGNITO JWT · ${actorRole}`}
            </span>
            {lastRefresh && (
              <span className="hidden md:inline">
                SYNCED {new Date(lastRefresh).toLocaleTimeString()}
              </span>
            )}
          </div>
        </header>

        <main className="flex-1 p-4 lg:p-6 max-w-[1600px] w-full mx-auto">{children}</main>
      </div>
    </div>
  );
}
