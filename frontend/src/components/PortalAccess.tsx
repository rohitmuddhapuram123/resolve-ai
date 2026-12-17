import { useContext, useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react'
import { observeAuth, type Auth, type AuthState } from '../api/auth'
import { ApiSession, AuthProvider } from '../api/usePolling'
import type { Session } from '../api/types'
import { StateNotice } from './StateNotice'
import './portalAccess.css'

type Provider = Auth & {
  signInWithPassword(credentials: { email: string; password: string }): Promise<{ error: unknown }>
}

function SignIn({ auth }: { auth: Provider }) {
  const [busy, setBusy] = useState(false)
  const [failed, setFailed] = useState(false)
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy) return
    const form = event.currentTarget
    const fields = new FormData(form)
    setBusy(true)
    setFailed(false)
    try {
      const { error } = await auth.signInWithPassword({
        email: String(fields.get('email')).trim(), password: String(fields.get('password')),
      })
      if (error) throw error
    } catch {
      setFailed(true)
    } finally {
      form.reset()
      setBusy(false)
    }
  }
  return (
    <form className="portal-login" onSubmit={submit}>
      <h1>Sign in to ResolveAI</h1>
      <label>Email<input name="email" type="email" autoComplete="username" required /></label>
      <label>Password<input name="password" type="password" autoComplete="current-password" required /></label>
      {failed && <p role="alert">Sign-in failed. Check your details or try again later.</p>}
      <button className="state-notice-action" disabled={busy}>{busy ? 'Signing in…' : 'Sign in'}</button>
    </form>
  )
}

const messages = {
  checking: 'Checking your account…',
  expired: 'Your session has expired. Sign out and sign in again.',
  forbidden: 'Your account does not have access.',
  unavailable: 'Account verification is unavailable. Please try again.',
  'signing-out': 'Signing out…',
  'logout-error': 'Sign-out could not be confirmed. Please retry before leaving this device.',
}

export function PortalAccess({ role, children }: { role: Session['role']; children: ReactNode }) {
  const auth = useContext(AuthProvider)
  if (!auth || !import.meta.env.VITE_API_URL || !import.meta.env.VITE_SUPABASE_URL ||
      !import.meta.env.VITE_SUPABASE_PUBLISHABLE_KEY) return children
  return <VerifiedAccess auth={auth} role={role}>{children}</VerifiedAccess>
}

function VerifiedAccess({ auth, role, children }: {
  auth: Provider; role: Session['role']; children: ReactNode
}) {
  const [state, setState] = useState<AuthState>({ kind: 'checking' })
  const observer = useRef<ReturnType<typeof observeAuth> | null>(null)
  useEffect(() => {
    const connection = observeAuth(auth, import.meta.env.VITE_API_URL, setState)
    observer.current = connection
    return () => connection.dispose()
  }, [auth])
  if (state.kind === 'signed-out') return <SignIn auth={auth} />
  if (state.kind === 'checking' || state.kind === 'signing-out') {
    return <StateNotice title={messages[state.kind]} announcement="polite" />
  }
  return (
    <>
      <div className="portal-logout">
        <button className="state-notice-action" onClick={() => void observer.current?.logout()}>
          {state.kind === 'logout-error' ? 'Retry sign-out' : 'Sign out'}
        </button>
      </div>
      {state.kind === 'ready' && state.session.role === role
        ? <ApiSession.Provider value={state.session}>{children}</ApiSession.Provider>
        : <StateNotice announcement="polite"
            title={messages[state.kind === 'ready' ? 'forbidden' : state.kind]}
            action={state.kind === 'unavailable' ? { label: 'Retry', onClick: () => location.reload() } : undefined} />}
    </>
  )
}
