import { Lock, LogIn } from 'lucide-react';
import { beginCognitoLogin, isCognitoConfigured } from '../lib/auth';

export function AuthGate({ error }: { error?: string | null }) {
  const configured = isCognitoConfigured();

  return (
    <div className="min-h-screen bg-navy-950 flex items-center justify-center p-4">
      <div className="panel max-w-md w-full p-6 space-y-5">
        <div className="flex items-center gap-3">
          <div className="w-10 h-10 rounded bg-cyan-500/15 border border-cyan-400/40 flex items-center justify-center text-cyan-300">
            <Lock className="w-5 h-5" />
          </div>
          <div>
            <h1 className="text-lg font-semibold text-slate-50">WinterMesh X</h1>
            <p className="text-xs text-slate-400">Cloud Mode · Amazon Cognito Authentication</p>
          </div>
        </div>

        <p className="text-sm text-slate-300 leading-relaxed">
          Sign in with your assigned <strong>Operator</strong> or <strong>Driver</strong> account.
          Local development header authentication is disabled in cloud mode.
        </p>

        {error && (
          <div className="rounded bg-red-500/10 border border-red-500/35 px-3 py-2 text-xs text-red-200">
            {error}
          </div>
        )}

        {!configured ? (
          <div className="rounded bg-amber-500/10 border border-amber-500/35 px-3 py-2.5 text-xs text-amber-200">
            Missing <code className="font-mono">VITE_COGNITO_DOMAIN</code> or{' '}
            <code className="font-mono">VITE_COGNITO_CLIENT_ID</code>. Configure Amplify
            environment variables before using cloud mode.
          </div>
        ) : (
          <button
            className="btn-primary w-full"
            onClick={() => {
              beginCognitoLogin();
            }}
          >
            <LogIn className="w-4 h-4" />
            Sign in with Cognito SSO (PKCE)
          </button>
        )}
      </div>
    </div>
  );
}
