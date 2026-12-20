import { lazy, Suspense, useEffect, useState } from 'react';
import { BrowserRouter, Route, Routes } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { Layout } from './components/Layout';
import { AuthGate } from './components/AuthGate';
import { ENABLE_LOCAL_DEV_AUTH } from './lib/api';
import {
  getStoredSession,
  handleCognitoCallbackIfPresent,
  type CognitoSession,
} from './lib/auth';
import type { ActorRole } from './lib/types';

// Route-level code splitting keeps initial bundle compact for Amplify Hosting
const OperationsCenter = lazy(() =>
  import('./pages/OperationsCenter').then((m) => ({ default: m.OperationsCenter })),
);
const RecoveryCenter = lazy(() =>
  import('./pages/RecoveryCenter').then((m) => ({ default: m.RecoveryCenter })),
);
const FleetManagement = lazy(() =>
  import('./pages/FleetManagement').then((m) => ({ default: m.FleetManagement })),
);
const DriverConsole = lazy(() =>
  import('./pages/DriverConsole').then((m) => ({ default: m.DriverConsole })),
);
const PassengerPortal = lazy(() =>
  import('./pages/PassengerPortal').then((m) => ({ default: m.PassengerPortal })),
);
const BenchmarkLab = lazy(() =>
  import('./pages/BenchmarkLab').then((m) => ({ default: m.BenchmarkLab })),
);
const AuditAndHealth = lazy(() =>
  import('./pages/AuditAndHealth').then((m) => ({ default: m.AuditAndHealth })),
);

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 2000,
      retry: 1,
      refetchOnWindowFocus: true,
    },
  },
});

function PageLoader() {
  return (
    <div className="h-64 flex items-center justify-center text-sm font-mono text-slate-400">
      Loading module…
    </div>
  );
}

export function App() {
  const [actorRole, setActorRole] = useState<ActorRole>('OPERATOR');
  const [lastRefresh, setLastRefresh] = useState<string | null>(null);
  const [session, setSession] = useState<CognitoSession | null>(() =>
    ENABLE_LOCAL_DEV_AUTH ? null : getStoredSession(),
  );
  const [authChecking, setAuthChecking] = useState(!ENABLE_LOCAL_DEV_AUTH);
  const [authError, setAuthError] = useState<string | null>(null);

  useEffect(() => {
    if (ENABLE_LOCAL_DEV_AUTH) return;
    handleCognitoCallbackIfPresent()
      .then((newSession) => {
        if (newSession) {
          setSession(newSession);
          setActorRole(newSession.role);
        }
      })
      .catch((err: Error) => {
        setAuthError(err.message);
      })
      .finally(() => setAuthChecking(false));
  }, []);

  // Cloud mode fails closed until Cognito PKCE session is active
  if (!ENABLE_LOCAL_DEV_AUTH) {
    if (authChecking) return <PageLoader />;
    if (!session) return <AuthGate error={authError} />;
  }

  return (
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <Layout
          actorRole={session?.role ?? actorRole}
          onChangeRole={setActorRole}
          lastRefresh={lastRefresh}
          sessionEmail={session?.email}
        >
          <Suspense fallback={<PageLoader />}>
            <Routes>
              <Route
                path="/"
                element={<OperationsCenter actorRole={session?.role ?? actorRole} onRefreshed={setLastRefresh} />}
              />
              <Route path="/recovery" element={<RecoveryCenter actorRole={session?.role ?? actorRole} />} />
              <Route path="/fleet" element={<FleetManagement />} />
              <Route path="/driver" element={<DriverConsole actorRole={session?.role ?? actorRole} />} />
              <Route path="/passenger" element={<PassengerPortal />} />
              <Route path="/benchmarks" element={<BenchmarkLab />} />
              <Route path="/audit" element={<AuditAndHealth />} />
            </Routes>
          </Suspense>
        </Layout>
      </BrowserRouter>
    </QueryClientProvider>
  );
}
export default App;
